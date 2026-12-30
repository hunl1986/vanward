"""万和热水器 Home Assistant 自定义集成.

运行时的通道组合（由第 2 屏选择的控制方式决定）：

* **本地控制**（``vanward_local.py``）：直接走局域网 UDP 7799，
  收设备每秒广播的状态帧，控制用 0x01 写入帧（短数组）连发 3 次；
  不依赖万和云，响应约 0.5 秒。需要热水器已绑定原厂浴控器。
* **云端控制**（``vanward_ws.py``）：手机号 + 密码登录后走 websocket，
  负责状态推送与开关 / 调温，可远程使用。
* **MQTT**（``mqtt_client.py``）：第 4 屏填写服务器后启用，负责状态发布与
  Home Assistant 自动发现；服务器地址留空则不启用。

非热水器设备（油烟机、灶具、净水器 …）默认只建一个云端状态实体，
把云端 Status 数组原样放进属性里展示。

1.4.0 起增加「设备档案」：`profiles/*.json` 用数据描述某品类的写数组
（`write_map`）与每个字段的下标，命中档案的设备会额外得到电源 / 模式 /
温度 / 数值 / 按钮等实体，控制优先走 App 同款 HTTP 整包接口，失败回退 ws。

1.4.1 起一个配置条目对应一个万和账号：条目名称为
``万和智能（手机号）``，``data["devices"]`` 保存该账号下的设备列表，
每台设备仍各自注册 Home Assistant 设备与实体。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
from functools import partial
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.typing import ConfigType
import homeassistant.helpers.config_validation as cv

from .const import (
    CONF_ACCOUNT_PASSWORD,
    CONF_ALIAS,
    CONF_CONTROL_MODE,
    CONF_DEVICE_ID,
    CONF_DEVICE_IP,
    CONF_DEVICE_TYPE,
    CONF_DEVICES,
    CONF_FID,
    CONF_IS_WATER_HEATER,
    CONF_MODEL,
    CONF_MOBILE,
    CONF_MQTT_TLS,
    CONF_SERIES,
    CONF_SW_VERSION,
    CONF_TOKEN,
    CONF_UUID,
    CONF_WS_DOMAIN,
    CONTROL_MODE_CLOUD,
    CONTROL_MODE_LOCAL,
    DOMAIN,
    SERVICE_SET_STATUS,
    TOPIC_MODE_CMD,
    TOPIC_SWITCH_38,
    TOPIC_SWITCH_42,
    TOPIC_TEMP_CMD,
    UDP_PORT,
    mask_mobile,
    mqtt_tail,
    mqtt_topics,
    water_heater_controls_enabled,
)

_LOGGER = logging.getLogger(__name__)


def _mask_title(title: str) -> str:
    """日志用：条目标题里的手机号打码，避免完整账号落到日志."""
    return re.sub(
        r"(?<!\d)1[3-9]\d{9}(?!\d)",
        lambda match: mask_mobile(match.group(0)),
        str(title or ""),
    )


def _is_lan_ip(value: str) -> bool:
    """判断地址是否像局域网 IP（云端模式只对 LAN 地址补本地通道）."""
    if not value:
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return address.version == 4 and address.is_private and not address.is_loopback

WATER_HEATER_PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.SWITCH,
]
OTHER_PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
]

CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)

# 通用云端写状态服务：非热水器没有公开字段表，直接按下标改
# 管理员服务：写数组下标是设备底层协议，只给管理员用，且必须指明 device_id
SERVICE_SET_STATUS_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): str,
        vol.Required(CONF_DEVICE_ID): str,
        vol.Optional("index"): vol.Coerce(int),
        vol.Optional("value"): vol.Coerce(int),
        vol.Optional("status"): [vol.Coerce(int)],
    }
)


async def async_handle_set_status(hass: HomeAssistant, call) -> None:
    """服务处理：按设备把状态写回云端.

    * 传 ``index`` + ``value``：在原 Status 数组上改一项后整包下发；
    * 传 ``status``：直接整包下发给定数组（长度需与设备一致）。
    """
    data = call.data or {}
    entry_id = data.get("entry_id")
    device_id = data.get(CONF_DEVICE_ID)
    index = data.get("index")
    value = data.get("value")
    status = data.get("status")

    entries = hass.data.get(DOMAIN) or {}
    if not entries:
        raise HomeAssistantError("还没有加载的万和设备，请先添加集成")

    targets: list[tuple[str, dict[str, Any]]] = []
    for key, info in entries.items():
        if not isinstance(info, dict) or info.get("is_account_meta"):
            continue
        entry_data = info.get("entry_data") or {}
        if not entry_data:
            continue
        if entry_id and entry_id not in (key, info.get("account_entry_id")):
            continue
        if device_id and str(entry_data.get(CONF_DEVICE_ID) or "") != str(device_id):
            continue
        targets.append((key, info))
    if not targets:
        raise HomeAssistantError("没有匹配的设备，请检查 entry_id / device_id")

    # 这个服务只写非热水器：热水器的读数组（47 项）和写数组（19 项）
    # 下标含义不同，按读下标改完再整包下发会写坏设备。
    non_heaters = [
        item
        for item in targets
        if not bool((item[1].get("entry_data") or {}).get(CONF_IS_WATER_HEATER, True))
    ]
    if not non_heaters:
        if entry_id or device_id:
            raise HomeAssistantError(
                "热水器不支持 vanward.set_status，请用 climate 实体控制；"
                "该服务只用于非热水器设备"
            )
        raise HomeAssistantError(
            "没填 entry_id / device_id，且没有非热水器设备可下发；"
            "热水器请直接用 climate 实体控制"
        )
    targets = non_heaters

    # 先整体校验，避免多台设备时写到一半才因为后面某台不合法而报错。
    if not (isinstance(status, list) and status) and (index is None or value is None):
        raise HomeAssistantError("请同时传 index 和 value，或直接传 status 数组")
    for _key, info in targets:
        ws_client = info.get("ws_client")
        if ws_client is None:
            raise HomeAssistantError(
                "这台设备当前不是云端控制（或云端还没启动），无法下发状态"
            )
        read_status = getattr(ws_client, "_read_status", None)
        if not isinstance(read_status, list) or not read_status:
            raise HomeAssistantError(
                "还没收到这台设备的状态，等一次状态推送后再下发"
            )
        if isinstance(status, list) and status and len(status) != len(read_status):
            raise HomeAssistantError(
                f"status 长度 {len(status)} 与设备状态长度 {len(read_status)} 不一致；"
                "整包下发必须保持相同长度"
            )
        if not (isinstance(status, list) and status):
            if index is None or index < 0 or index >= len(read_status):
                raise HomeAssistantError(
                    f"状态下标 {index} 超出设备状态范围 0~{len(read_status) - 1}"
                )

    for key, info in targets:
        ws_client = info.get("ws_client")
        update_cache = True
        if isinstance(status, list) and status:
            ok = await ws_client.async_write_status(status, update_cache=update_cache)
        else:
            ok = await ws_client.async_set_status_index(
                index, value, update_cache=update_cache
            )
        if not ok:
            raise HomeAssistantError(
                "下发失败：云端未连接，或还没收到设备状态（等几秒再试）"
            )
        if isinstance(status, list) and status:
            _LOGGER.info("服务下发成功：%s 整包 %s 项", key, len(status))
        else:
            _LOGGER.info("服务下发成功：%s 下标 %s = %s", key, index, value)


def device_display_name(entry_data: dict[str, Any]) -> str:
    """设备显示名：别名（型号），没有别名时退回设备类型."""
    device_type = str(entry_data.get(CONF_DEVICE_TYPE) or "").strip()
    model = str(entry_data.get(CONF_MODEL) or "").strip()
    alias = str(entry_data.get(CONF_ALIAS) or "").strip()
    is_water_heater = bool(entry_data.get(CONF_IS_WATER_HEATER, True))
    name = alias or device_type or ("万和热水器" if is_water_heater else "万和设备")
    if model and model not in name:
        name = f"{name}（{model}）"
    return name


def build_device_info(entry_data: dict[str, Any]) -> dict[str, Any]:
    """按选中的设备生成 DeviceInfo，让 HA 里显示「名称（型号）」."""
    device_id = str(entry_data.get(CONF_DEVICE_ID) or "wanghe101")
    device_type = str(entry_data.get(CONF_DEVICE_TYPE) or "").strip()
    model = str(entry_data.get(CONF_MODEL) or "").strip()
    info: dict[str, Any] = {
        # 只占用本集成的 domain。MQTT 自动发现的设备由 MQTT 集成单独管理，
        # 不能把 ("mqtt", device_id) 塞进来抢它的设备命名空间。
        "identifiers": {(DOMAIN, device_id)},
        "name": device_display_name(entry_data),
        "manufacturer": "Vanward 万和",
        # 型号一栏带上设备类型，HA 里能直接看出是热水器还是抽油烟机
        "model": " ".join(part for part in (device_type, model) if part)
        or (
            "万和热水器"
            if bool(entry_data.get(CONF_IS_WATER_HEATER, True))
            else "万和设备"
        ),
    }
    if entry_data.get(CONF_SW_VERSION):
        info["sw_version"] = entry_data[CONF_SW_VERSION]
    return info


def entity_unique_id(entry_data: dict[str, Any], suffix: str) -> str:
    """实体 unique_id：同一台设备用 DeviceId 前缀，可同时添加多台设备."""
    device_id = str(entry_data.get(CONF_DEVICE_ID) or "")
    prefix = device_id[-12:] if device_id else "wanghe"
    return f"{prefix}_{suffix}"


def mqtt_state_publisher(mqtt_client, topics: dict[str, str]):
    """把任意来源（本地 UDP / 云端 ws）的状态统一发到本设备的 MQTT 主题."""

    def _publish(state: dict[str, Any]) -> None:
        if not topics:
            return
        if state.get("online") is False and not state.get("switch"):
            # 纯离线通知：保留 MQTT 上最后一次有效读数，不要写成 off / 空值，
            # 否则云端一断线，MQTT 温控面板就会误报“已关机”。
            return

        def text(value: Any) -> str:
            return "" if value is None else str(value)

        values = {
            "kgzt": state.get("switch", ""),
            "sdwd": state.get("set_temp", ""),
            "jswd": state.get("inlet_temp", ""),
            "dqsw": state.get("current_temp", ""),
            "xhzt": state.get("cruise_mode", ""),
            "sscs": state.get("real_time_water", ""),
            "zhsl": state.get("total_water", ""),
            "sshq": state.get("real_time_gas") or 0,
            "zhql": state.get("total_gas", ""),
        }
        for key, value in values.items():
            topic = topics.get(f"sensor_{key}")
            if topic:
                mqtt_client.publish(topic, text(value), retain=True)
        mode_topic = topics.get("mode_state")
        temp_topic = topics.get("temp_state")
        if mode_topic:
            mqtt_client.publish(
                mode_topic, "heat" if state.get("power") else "off", retain=True
            )
        if temp_topic:
            mqtt_client.publish(temp_topic, text(state.get("set_temp")), retain=True)

    return _publish


def platforms_for(entry_data: dict[str, Any]) -> list[Platform]:
    """热水器建全套实体，其它设备建云端状态 + 档案实体."""
    if entry_data.get(CONF_IS_WATER_HEATER, True):
        return WATER_HEATER_PLATFORMS
    return OTHER_PLATFORMS


ACCOUNT_KEYS: tuple[str, ...] = (
    CONF_MOBILE,
    CONF_ACCOUNT_PASSWORD,
    CONF_UUID,
    CONF_TOKEN,
    CONF_WS_DOMAIN,
)
ACCOUNT_META_SUFFIX = "__account__"


def _account_meta_key(entry_id: str) -> str:
    """账号条目自己的元数据 key，不与第一台设备的运行时 key 冲突."""
    return f"{entry_id}:{ACCOUNT_META_SUFFIX}"


def entry_devices(entry_data: dict[str, Any]) -> list[dict[str, Any]]:
    """取出账号条目下的设备列表；旧单设备条目自动包装成 1 台."""
    devices = entry_data.get(CONF_DEVICES)
    if isinstance(devices, list) and devices:
        return [dict(item) for item in devices if isinstance(item, dict)]
    # 兼容 1.4.0 及更早的「一条配置 = 一台设备」
    legacy = {
        key: value
        for key, value in entry_data.items()
        if key not in ACCOUNT_KEYS and key != CONF_DEVICES
    }
    # 只有账号字段、没有设备号的空条目不算一台设备，避免界面 / setup
    # 把空条目当成一台坏设备反复重试。
    return [legacy] if legacy.get(CONF_DEVICE_ID) else []


def account_data(entry_data: dict[str, Any]) -> dict[str, Any]:
    """只取账号级字段，合并进每台设备给 websocket 用."""
    return {key: entry_data.get(key) for key in ACCOUNT_KEYS if key in entry_data}


def device_runtime_key(entry_id: str, device: dict[str, Any], index: int) -> str:
    """第一台设备继续用 entry_id，保持旧实体 / 测试 / 服务兼容."""
    if index == 0:
        return entry_id
    tail = str(device.get(CONF_DEVICE_ID) or index)
    return f"{entry_id}:{tail}"


def iter_entry_devices(hass: HomeAssistant, entry: ConfigEntry):
    """按账号条目遍历设备运行时数据（平台 setup 共用）."""
    bucket = hass.data.get(DOMAIN, {})
    meta = bucket.get(_account_meta_key(entry.entry_id)) or {}
    keys = meta.get("device_keys")
    if not isinstance(keys, list) or not keys:
        keys = [entry.entry_id]
    for key in keys:
        data = bucket.get(key)
        if isinstance(data, dict) and not data.get("is_account_meta"):
            yield key, data


def platforms_for_account(entry_data: dict[str, Any]) -> list[Platform]:
    """账号条目下所有设备平台的并集，顺序稳定."""
    result: list[Platform] = []
    for device in entry_devices(entry_data):
        for platform in platforms_for(device):
            if platform not in result:
                result.append(platform)
    return result or OTHER_PLATFORMS



async def _async_load_device_profiles(hass: HomeAssistant) -> list:
    """加载设备档案（内置 + 生成 + 用户覆盖），整个集成进程只读一次.

    档案放在 ``hass.data["vanward_profiles"]``，不能塞进 ``hass.data[DOMAIN]``：
    那里按 entry_id 存条目信息，``set_status`` 服务会遍历它。
    """
    cached = hass.data.get(f"{DOMAIN}_profiles")
    if cached is not None:
        return cached

    from .device_profile import load_profiles

    custom_dir = hass.config.path("vanward_profiles")
    profiles = await hass.async_add_executor_job(load_profiles, custom_dir)
    hass.data[f"{DOMAIN}_profiles"] = profiles
    _LOGGER.info(
        "已加载 %s 个设备档案：%s",
        len(profiles),
        "、".join(f"{item.id}({item.name})" for item in profiles) or "无",
    )
    return profiles


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Vanward Water Heater component."""
    hass.data.setdefault(DOMAIN, {})

    # 档案只是本地 JSON，读失败也不该挡住整个集成
    try:
        await _async_load_device_profiles(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("加载设备档案失败，本次只启用通用云端状态实体")

    if not hass.services.has_service(DOMAIN, SERVICE_SET_STATUS):
        # 管理员服务：普通用户不能直接改设备底层状态数组。
        # 注意 API 是 helpers.service 里的模块级函数，不是
        # ServiceRegistry 的方法（后者没有 async_register_admin_service）。
        from homeassistant.helpers.service import async_register_admin_service

        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_SET_STATUS,
            partial(async_handle_set_status, hass),
            schema=SERVICE_SET_STATUS_SCHEMA,
        )
    return True


async def _async_setup_device_entry(hass: HomeAssistant, entry) -> bool:
    """为一台设备装配运行时资源；平台由账号级 setup 统一 forward."""
    from .mqtt_client import (
        MQTTClient,
        signal_command_received,
        signal_state_update,
    )
    from .state_store import VanwardStateStore
    from .vanward_cloud import VanwardCloudClient
    from .vanward_local import VanwardLocalClient
    from .vanward_payload import VanwardCommandSet
    from .vanward_ws import VanwardWSClient

    hass.data.setdefault(DOMAIN, {})

    is_water_heater = bool(entry.data.get(CONF_IS_WATER_HEATER, True))
    water_heater_control = water_heater_controls_enabled(entry.data)
    control_mode = str(entry.data.get(CONF_CONTROL_MODE) or CONTROL_MODE_CLOUD)
    if not is_water_heater:
        control_mode = CONTROL_MODE_CLOUD

    # 非热水器先匹配档案：命中后各平台按档案字段建实体
    profile = None
    if not is_water_heater:
        try:
            profiles = await _async_load_device_profiles(hass)
        except Exception:  # noqa: BLE001 - 档案坏了也要能加载集成
            _LOGGER.exception("加载设备档案失败，按「仅云端状态」处理")
            profiles = []
        from .device_profile import match_profile

        profile = match_profile(entry.data, profiles)
        if profile is None:
            _LOGGER.info(
                "设备 %s（%s %s %s）没有匹配的档案，只建云端状态传感器（只读）",
                entry.data.get(CONF_DEVICE_ID),
                entry.data.get(CONF_DEVICE_TYPE),
                entry.data.get(CONF_SERIES),
                entry.data.get(CONF_MODEL),
            )
        else:
            _LOGGER.info(
                "设备 %s 命中档案 %s（%s），写数组 %s 项",
                entry.data.get(CONF_DEVICE_ID),
                profile.id,
                profile.name,
                profile.write_length,
            )

    # 本设备专用的 MQTT 主题（带设备号尾号，多台热水器互不覆盖）。
    # 只有已实机验证的热水器才开放命令主题；只读热水器连状态发布也不启用，
    # 避免 MQTT 自动发现里还留着能写设备的开关 / 温度主题。
    entry_topics = mqtt_topics(entry.data) if water_heater_control else {}

    # 先把运行时字典挂到 hass.data：MQTT / UDP / ws 任何一个启动到一半失败，
    # 外层 _async_release_entry_resources 都能按这个 key 找到并回收已启动的资源。
    runtime: dict[str, Any] = {
        "mqtt_client": None,
        "local_client": None,
        "cloud_client": None,
        "ws_client": None,
        "state_store": None,
    }
    hass.data[DOMAIN][entry.entry_id] = runtime

    # MQTT 服务器（第 4 屏填写过才启用）
    mqtt_client = None
    mqtt_host = str(entry.data.get(CONF_HOST) or "").strip()
    if water_heater_control and mqtt_host:
        try:
            mqtt_port = int(entry.data.get(CONF_PORT) or 1883)
        except (TypeError, ValueError):
            mqtt_port = 1883
        if not 1 <= mqtt_port <= 65535:
            _LOGGER.warning("MQTT 端口 %s 不合法，回退 1883", mqtt_port)
            mqtt_port = 1883
        mqtt_client = MQTTClient(
            hass,
            mqtt_host,
            mqtt_port,
            str(entry.data.get(CONF_USERNAME, "") or "").strip(),
            entry.data.get(CONF_PASSWORD, ""),
            entry_id=entry.entry_id,
            topics=entry_topics,
            tls=bool(entry.data.get(CONF_MQTT_TLS)),
        )
        try:
            await hass.async_add_executor_job(mqtt_client.connect)
        except Exception:  # noqa: BLE001 - MQTT 不可用不应拖垮整个集成
            _LOGGER.exception("MQTT 启动失败，本次先不启用 MQTT；本地 / 云端控制继续")
            try:
                await hass.async_add_executor_job(mqtt_client.disconnect)
            except Exception:  # noqa: BLE001
                pass
            mqtt_client = None
        runtime["mqtt_client"] = mqtt_client
        if mqtt_client is not None and water_heater_control:
            try:
                await hass.async_add_executor_job(
                    _send_discovery_configs, mqtt_client, entry.data
                )
            except Exception:  # noqa: BLE001 - 自动发现失败不影响状态 / 控制
                _LOGGER.exception("发送 MQTT 自动发现配置失败，状态发布继续")
        if mqtt_client is not None:
            _LOGGER.info(
                "MQTT 已启用：%s:%s",
                mqtt_host,
                entry.data.get(CONF_PORT, 1883),
            )
        else:
            _LOGGER.warning("MQTT 本次未启用，检查 broker 地址与账号")
    else:
        _LOGGER.info("未配置 MQTT 服务器，状态只走%s", "本地 UDP" if control_mode == CONTROL_MODE_LOCAL else "云端 websocket")

    # 本地 UDP 通道：只有热水器才需要（本地控制负责收发，云端控制只做状态补充）。
    # 非热水器一律不绑 7799，否则会认领到隔壁热水器的广播、把别人的状态写进自己的实体。
    # 云端模式又没有 IP / fId 时也跳过：UDP 报文不带 DeviceId，无法安全判断是哪一台，
    # 宁可只用云端状态，也不能让多台热水器互相串状态。
    local_client = None
    if is_water_heater:
        has_local_identity = bool(
            str(entry.data.get(CONF_FID) or "").strip()
            or _is_lan_ip(str(entry.data.get(CONF_DEVICE_IP) or "").strip())
        )
        if control_mode == CONTROL_MODE_LOCAL or has_local_identity:
            local_client = VanwardLocalClient(
                hass,
                device_ip=str(entry.data.get(CONF_DEVICE_IP) or ""),
                fid=str(entry.data.get(CONF_FID) or ""),
                port=UDP_PORT,
                entry_id=entry.entry_id,
            )
            runtime["local_client"] = local_client
            try:
                await hass.async_add_executor_job(local_client.start)
            except Exception:  # noqa: BLE001 - 本地通道失败不应拖垮云端 / MQTT
                _LOGGER.exception("启动本地 UDP 通道失败，本次只保留云端 / MQTT")
            if local_client is not None and not local_client.available:
                _LOGGER.warning(
                    "本地 UDP 通道没有启动成功（7799 与临时端口都不可用），"
                    "实体将显示不可用；检查端口占用后重载集成"
                )
        else:
            _LOGGER.info(
                "云端控制且没有热水器 IP / fId，跳过 UDP 通道；"
                "如需局域网实时水温，可在集成「配置」里切到本地并填写 IP"
            )

    # 云端 websocket：只有「云端控制」或「非热水器」才连
    ws_client: VanwardWSClient | None = None
    if control_mode == CONTROL_MODE_CLOUD:
        if entry.data.get(CONF_MOBILE) and entry.data.get(CONF_DEVICE_ID):
            ws_client = VanwardWSClient(hass, entry.data, entry_id=entry.entry_id)
            runtime["ws_client"] = ws_client
        else:
            _LOGGER.warning(
                "配置条目里没有手机号 / 设备号，云端通道未启动；请删除集成后重新添加"
            )

    # 旧版 voiceControl 指令集（只在老配置里存在，作为兜底）
    command_set = VanwardCommandSet.from_entry_data(entry.data)
    cloud_client = VanwardCloudClient(hass, command_set)
    runtime["cloud_client"] = cloud_client

    # 共享的开关状态记录：温度快捷按钮据此判断要不要下发调温指令
    state_store = VanwardStateStore()
    runtime["state_store"] = state_store
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, signal_state_update(entry.entry_id), state_store.handle_state_update
        )
    )
    entry.async_on_unload(
        async_dispatcher_connect(
            hass, signal_command_received(entry.entry_id), state_store.handle_command
        )
    )

    # MQTT 状态发布统一挂在本条目的状态信号上：本地 UDP 与云端 ws 都能发，
    # 不会出现「云端控制时 MQTT 永远没有状态」的问题。
    if mqtt_client is not None and water_heater_control:
        entry.async_on_unload(
            async_dispatcher_connect(
                hass,
                signal_state_update(entry.entry_id),
                mqtt_state_publisher(mqtt_client, entry_topics),
            )
        )

    runtime.update({
        "mqtt_client": mqtt_client,
        "local_client": local_client,
        "cloud_client": cloud_client,
        "ws_client": ws_client,
        "state_store": state_store,
        "device_info": build_device_info(entry.data),
        "entry_data": dict(entry.data),
        "mqtt_topics": entry_topics,
        "is_water_heater": is_water_heater,
        "water_heater_control": water_heater_control,
        "control_mode": control_mode,
        "profile": profile,
        "account_entry_id": getattr(entry, "account_entry_id", entry.entry_id),
    })

    _LOGGER.info(
        "万和设备已启动：%s（%s）｜%s｜%s",
        entry.data.get(CONF_ALIAS) or entry.data.get(CONF_DEVICE_ID) or _mask_title(entry.title),
        entry.data.get(CONF_DEVICE_ID) or "无设备号",
        "本地控制（UDP 7799）" if control_mode == CONTROL_MODE_LOCAL else "云端控制",
        "热水器"
        if is_water_heater
        else (
            f"其它设备（档案 {profile.id}）"
            if profile is not None
            else "其它设备（仅云端状态展示）"
        ),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """账号级条目：装配该手机号下的全部设备，平台统一 forward 一次."""
    hass.data.setdefault(DOMAIN, {})
    devices = entry_devices(entry.data)
    invalid = [item for item in devices if not item.get(CONF_DEVICE_ID)]
    if invalid:
        # 设备列表里混进缺 device_id 的坏数据时，跳过它而不是让整个账号
        # （同账号其他正常设备）一起 setup 失败。
        _LOGGER.warning(
            "账号条目 %s 里有 %s 台设备缺少 device_id，已跳过",
            _mask_title(entry.title),
            len(invalid),
        )
        devices = [item for item in devices if item.get(CONF_DEVICE_ID)]
    # 同一条目里设备号重复时只装配第一台：否则第二台会用同一个运行时 key
    # 覆盖第一台，留下没人回收的 ws / UDP / MQTT 连接。
    deduped: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in devices:
        device_id = str(item.get(CONF_DEVICE_ID) or "")
        if device_id in seen_ids:
            _LOGGER.warning("账号条目 %s 里设备 %s 重复，已跳过重复项", _mask_title(entry.title), device_id)
            continue
        seen_ids.add(device_id)
        deduped.append(item)
    devices = deduped
    if not devices:
        _LOGGER.error("配置条目里没有设备，无法启动：%s", _mask_title(entry.title))
        return False

    account = account_data(entry.data)
    device_keys: list[str] = []
    for index, device in enumerate(devices):
        key = device_runtime_key(entry.entry_id, device, index)
        proxy = _DeviceEntryProxy(entry, key, {**account, **device})
        try:
            await _async_setup_device_entry(hass, proxy)
        except Exception:
            _LOGGER.exception("设备装配失败：%s", device.get(CONF_DEVICE_ID))
            # 当前设备可能已经启动了 MQTT / 本地 UDP，只是还没写进
            # device_keys；把它一起回收，避免失败重试时留下重复连接。
            await _async_release_entry_resources(
                hass,
                entry.entry_id,
                device_keys=list(dict.fromkeys([*device_keys, key])),
            )
            raise
        device_keys.append(key)

    # 账号元数据单独存，避免和第一台设备的运行时 key 冲突
    hass.data[DOMAIN][_account_meta_key(entry.entry_id)] = {
        "is_account_meta": True,
        "device_keys": list(device_keys),
        "account_entry_id": entry.entry_id,
        "mobile": entry.data.get(CONF_MOBILE),
    }

    platforms = platforms_for_account(entry.data)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
    except Exception:
        _LOGGER.exception("万和集成平台装载失败，正在回收已启动的资源")
        await _async_release_entry_resources(hass, entry.entry_id)
        try:
            await hass.config_entries.async_unload_platforms(entry, platforms)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("回收已装载平台失败")
        raise

    for key in device_keys:
        data = hass.data.get(DOMAIN, {}).get(key) or {}
        ws_client = data.get("ws_client")
        if ws_client is None:
            continue
        try:
            await ws_client.async_start()
        except Exception:
            _LOGGER.exception("云端 websocket 启动失败，正在回收已启动的资源")
            await _async_release_entry_resources(hass, entry.entry_id)
            try:
                await hass.config_entries.async_unload_platforms(entry, platforms)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("回收已装载平台失败")
            raise

    _LOGGER.info(
        "万和账号条目已启动：%s｜%s 台设备",
        _mask_title(entry.title),
        len(device_keys),
    )
    return True


class _DeviceEntryProxy:
    """把账号条目包装成「一台设备条目」，复用单设备装配函数."""

    def __init__(self, real_entry: ConfigEntry, device_key: str, data: dict[str, Any]):
        self._real_entry = real_entry
        self.entry_id = device_key
        self.account_entry_id = real_entry.entry_id
        self.data = data
        self.title = real_entry.title

    def async_on_unload(self, callback) -> None:
        self._real_entry.async_on_unload(callback)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """把旧配置升级到 v5：一台设备包装成账号下的设备列表."""
    if entry.version >= 5:
        return True

    data = dict(entry.data)
    if entry.version < 4:
        data.setdefault(CONF_CONTROL_MODE, CONTROL_MODE_CLOUD)
        data.setdefault(CONF_IS_WATER_HEATER, True)
        data.setdefault(CONF_DEVICE_IP, "")
        data.setdefault(CONF_FID, "")
    if not isinstance(data.get(CONF_DEVICES), list) or not data.get(CONF_DEVICES):
        data[CONF_DEVICES] = entry_devices(data)

    mobile = str(data.get(CONF_MOBILE) or "").strip()
    title = f"万和智能（{mobile}）" if mobile else entry.title
    hass.config_entries.async_update_entry(entry, data=data, title=title, version=5)
    if not mobile:
        _LOGGER.warning(
            "旧配置已升级到 v5，但里面没有手机号 / 密码，云端通道不会启动；"
            "请删除该集成后重新添加"
        )
    return True


async def _async_release_entry_resources(
    hass: HomeAssistant, entry_id: str, device_keys: list[str] | None = None
) -> None:
    """停止账号条目下所有设备的云端 / 本地 / MQTT 资源."""
    bucket = hass.data.get(DOMAIN, {})
    if device_keys is None:
        meta = bucket.pop(_account_meta_key(entry_id), None) or {}
        keys = meta.get("device_keys")
        device_keys = keys if isinstance(keys, list) and keys else [entry_id]
    else:
        bucket.pop(_account_meta_key(entry_id), None)

    for key in device_keys:
        data = bucket.pop(key, None) or {}
        ws_client = data.get("ws_client")
        if ws_client is not None:
            try:
                await ws_client.async_stop()
            except Exception:  # noqa: BLE001 - 卸载不应被单个资源拖垮
                _LOGGER.exception("停止云端 websocket 失败")
        local_client = data.get("local_client")
        if local_client is not None:
            try:
                await hass.async_add_executor_job(local_client.stop)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("停止本地 UDP 监听失败")
        mqtt_client = data.get("mqtt_client")
        if mqtt_client is not None:
            # paho 的 loop_stop() 会 join 线程，必须放到 executor，否则卡事件循环
            try:
                await hass.async_add_executor_job(mqtt_client.disconnect)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("断开 MQTT 失败")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, platforms_for_account(entry.data)
    )

    if unload_ok:
        await _async_release_entry_resources(hass, entry.entry_id)
        # 条目重载 / 移除时丢掉档案缓存，用户改完 vanward_profiles/*.json
        # 后「重载集成」就能生效，不必重启整个 Home Assistant。
        hass.data.pop(f"{DOMAIN}_profiles", None)
    else:
        # 平台没卸干净时保留连接，避免实体还挂着一半但 ws 已被关掉；
        # HA 会把这次卸载判为失败，不会把条目从已加载列表里移除。
        _LOGGER.warning("万和条目平台卸载失败，本次保留云端 / 本地 / MQTT 资源：%s", _mask_title(entry.title))

    return unload_ok


def _send_discovery_configs(mqtt_client, entry_data: dict[str, Any] | None = None) -> None:
    """发送MQTT发现配置（第 4 屏填了 MQTT 服务器才调用）."""
    entry_data = entry_data or {}

    # 等 broker 真正连上再发，避免固定 sleep 在慢网络下丢掉全部发现配置
    wait = getattr(mqtt_client, "wait_connected", None)
    if wait is not None and not wait(5):
        _LOGGER.warning("MQTT 5 秒内未连上，自动发现配置已缓存，连接成功后自动补发")

    device_info = {
        "identifiers": [str(entry_data.get(CONF_DEVICE_ID) or "wanghe101")],
        "name": device_display_name(entry_data),
        "manufacturer": "Vanward 万和",
        "model": " ".join(
            part
            for part in (
                str(entry_data.get(CONF_DEVICE_TYPE) or "").strip(),
                str(entry_data.get(CONF_MODEL) or "").strip(),
            )
            if part
        )
        or "燃气热水器",
    }

    # 多台设备各自发现：unique_id、发现配置主题和状态/命令主题都带设备号尾号，
    # 这样多台热水器同时开 MQTT 也不会写到同一组主题互相覆盖
    tail = mqtt_tail(entry_data)
    topics = mqtt_topics(entry_data)

    climate_config = {
        # 第 4 屏填写的名称最终落到 MQTT 温控实体上；留空才用默认名。
        "name": str(entry_data.get(CONF_NAME) or "万和热水器"),
        "modes": ["off", "heat"],
        "temperature_command_topic": topics["temp_cmd"],
        "temperature_state_topic": topics["temp_state"],
        "mode_command_topic": topics["mode_cmd"],
        "mode_state_topic": topics["mode_state"],
        "unique_id": f"wh100_{tail}",
        "device": device_info,
        # 状态发布器发的是小写 heat / off，这里必须与 payload 完全一致；
        # 之前写成 "OFF" 会让 MQTT 温控面板的模式回读变成未知。
        "payload_off": "off",
        "payload_on": "heat",
        "min_temp": 35
        if str(entry_data.get(CONF_CONTROL_MODE) or "") == CONTROL_MODE_LOCAL
        else 30,
        "max_temp": 48,
        "step": 1,
        "initial": 42,
    }
    mqtt_client.publish(
        f"homeassistant/climate/wanghe_{tail}/config",
        json.dumps(climate_config),
        retain=True,
    )

    # 旧版固定主题的发现配置：清空 retain，避免升级后残留重复实体
    # （旧版多台设备共用同一组主题，这里删除不影响新主题）
    for legacy_topic in (
        "homeassistant/climate/wanghe/config",
        "homeassistant/switch/wanghe_switch_38/config",
        "homeassistant/switch/wanghe_switch_42/config",
        TOPIC_TEMP_CMD,
        TOPIC_MODE_CMD,
        TOPIC_SWITCH_38,
        TOPIC_SWITCH_42,
    ):
        mqtt_client.publish(legacy_topic, "", retain=True)

    sensors = [
        ("kgzt", "开关状态", None, None),
        ("sdwd", "设定温度", "°C", "temperature"),
        ("jswd", "进水温度", "°C", "temperature"),
        ("dqsw", "当前水温", "°C", "temperature"),
        ("xhzt", "巡航状态", None, None),
        ("sscs", "实时水流量", "L/min", "volume_flow_rate"),
        ("zhsl", "总耗水量", "m³", "water"),
        ("sshq", "实时耗气", "m³", "gas"),
        ("zhql", "总耗气量", "m³", "gas"),
    ]

    unique_ids = [f"wh{number}_{tail}" for number in range(103, 112)]

    for idx, (key, name, unit, device_class) in enumerate(sensors):
        sensor_id = f"wanghe_sensor_{key}"
        config = {
            "name": name,
            "state_topic": topics[f"sensor_{key}"],
            "unique_id": unique_ids[idx],
            "device": device_info,
        }
        if unit:
            config["unit_of_measurement"] = unit
        if device_class:
            config["device_class"] = device_class
        mqtt_client.publish(
            f"homeassistant/sensor/{sensor_id}_{tail}/config",
            json.dumps(config),
            retain=True,
        )
        # 旧版固定发现配置与旧状态主题一起清理
        mqtt_client.publish(
            f"homeassistant/sensor/{sensor_id}/config", "", retain=True
        )
        mqtt_client.publish(
            f"homeassistant/sensor/{sensor_id}/state", "", retain=True
        )

    # 不再向命令主题写入初始值：命令主题只由用户写入，避免重连时被
    # retained 命令误触发一次开关 / 调温。状态等设备首帧广播后自然发布。
