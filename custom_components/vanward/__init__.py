"""万和热水器 Home Assistant 自定义集成.

运行时的通道组合（由第 2 屏选择的控制方式决定）：

* **本地控制**（``vanward_local.py``）：直接走局域网 UDP 7799，
  收设备每秒广播的状态帧，控制用 0x01 写入帧（短数组）连发 3 次；
  不依赖万和云，响应约 0.5 秒。需要热水器已绑定原厂浴控器。
* **云端控制**（``vanward_ws.py``）：手机号 + 密码登录后走 websocket，
  负责状态推送与开关 / 调温，可远程使用。
* **MQTT**（``mqtt_client.py``）：第 4 屏填写服务器后启用，负责状态发布与
  Home Assistant 自动发现；服务器地址留空则不启用。

非热水器设备（油烟机、灶具、净水器 …）只建一个云端状态实体，
把云端 Status 数组原样放进属性里展示。
"""
from __future__ import annotations

import json
import logging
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

from .const import (  # noqa: F401 - 常量集中定义，统一在这里导出给各平台使用
    CONF_ALIAS,
    CONF_COMMANDS,
    CONF_CONTROL_MODE,
    CONF_DEVICE_ID,
    CONF_DEVICE_IP,
    CONF_DEVICE_TYPE,
    CONF_FID,
    CONF_IS_WATER_HEATER,
    CONF_MODEL,
    CONF_MOBILE,
    CONF_NAMESPACE,
    CONF_POWER_INDEX,
    CONF_POWER_OFF_VALUE,
    CONF_POWER_ON_VALUE,
    CONF_SW_VERSION,
    CONF_USER_ID,
    CONTROL_MODE_CLOUD,
    CONTROL_MODE_LOCAL,
    DEFAULT_POWER_INDEX,
    DEFAULT_POWER_OFF_VALUE,
    DEFAULT_POWER_ON_VALUE,
    DOMAIN,
    SERVICE_SET_STATUS,
    TOPIC_MODE_CMD,
    TOPIC_SWITCH_38,
    TOPIC_SWITCH_42,
    TOPIC_TEMP_CMD,
    UDP_PORT,
    mqtt_tail,
    mqtt_topics,
)

_LOGGER = logging.getLogger(__name__)

WATER_HEATER_PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BUTTON,
    Platform.SELECT,
    Platform.SWITCH,
]
OTHER_PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.SWITCH, Platform.SELECT]

CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)

# 通用云端写状态服务：非热水器没有公开字段表，直接按下标改
SERVICE_SET_STATUS_SCHEMA = vol.Schema(
    {
        vol.Optional("entry_id"): str,
        vol.Optional(CONF_DEVICE_ID): str,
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
        entry_data = info.get("entry_data") or {}
        if entry_id and key != entry_id:
            continue
        if device_id and str(entry_data.get(CONF_DEVICE_ID) or "") != str(device_id):
            continue
        targets.append((key, info))
    if not targets:
        raise HomeAssistantError("没有匹配的设备，请检查 entry_id / device_id")

    # 没指定目标时只对非热水器生效：热水器有专用实体，避免把别的设备的
    # 状态下标误写进热水器数组（下标含义完全不同）。
    if not entry_id and not device_id:
        targets = [
            item
            for item in targets
            if not bool((item[1].get("entry_data") or {}).get(CONF_IS_WATER_HEATER, True))
        ]
        if not targets:
            raise HomeAssistantError(
                "没填 entry_id / device_id，且没有非热水器设备可下发；"
                "热水器请直接用 climate 实体控制"
            )

    for key, info in targets:
        ws_client = info.get("ws_client")
        if ws_client is None:
            raise HomeAssistantError(
                "这台设备当前不是云端控制（或云端还没启动），无法下发状态"
            )
        if isinstance(status, list) and status:
            ok = await ws_client.async_write_status(status)
        elif index is not None and value is not None:
            ok = await ws_client.async_set_status_index(index, value)
        else:
            raise HomeAssistantError("请同时传 index 和 value，或直接传 status 数组")
        if not ok:
            raise HomeAssistantError(
                "下发失败：云端未连接，或还没收到设备状态（等几秒再试）"
            )
        _LOGGER.info("服务下发成功：%s 下标 %s = %s", key, index, value)


def build_device_info(entry_data: dict[str, Any]) -> dict[str, Any]:
    """按选中的设备生成 DeviceInfo，让 HA 里显示真实别名与型号."""
    device_id = str(entry_data.get(CONF_DEVICE_ID) or "wanghe101")
    device_type = str(entry_data.get(CONF_DEVICE_TYPE) or "").strip()
    model = str(entry_data.get(CONF_MODEL) or "").strip()
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, device_id)},
        "name": entry_data.get(CONF_ALIAS) or device_type or "万和热水器",
        "manufacturer": "Vanward 万和",
        # 型号一栏带上设备类型，HA 里能直接看出是热水器还是抽油烟机
        "model": " ".join(part for part in (device_type, model) if part)
        or "燃气热水器",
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
    """热水器建全套实体，其它设备只建云端状态实体."""
    if entry_data.get(CONF_IS_WATER_HEATER, True):
        return WATER_HEATER_PLATFORMS
    return OTHER_PLATFORMS


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Vanward Water Heater component."""
    hass.data.setdefault(DOMAIN, {})

    if not hass.services.has_service(DOMAIN, SERVICE_SET_STATUS):
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_STATUS,
            partial(async_handle_set_status, hass),
            schema=SERVICE_SET_STATUS_SCHEMA,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Vanward Water Heater from a config entry."""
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
    control_mode = str(entry.data.get(CONF_CONTROL_MODE) or CONTROL_MODE_CLOUD)
    if not is_water_heater:
        control_mode = CONTROL_MODE_CLOUD

    # 本设备专用的 MQTT 主题（带设备号尾号，多台热水器互不覆盖）
    entry_topics = mqtt_topics(entry.data) if is_water_heater else {}

    # MQTT 服务器（第 4 屏填写过才启用）
    mqtt_client = None
    if entry.data.get(CONF_HOST):
        mqtt_client = MQTTClient(
            hass,
            entry.data[CONF_HOST],
            entry.data[CONF_PORT],
            entry.data.get(CONF_USERNAME, ""),
            entry.data.get(CONF_PASSWORD, ""),
            entry_id=entry.entry_id,
            topics=entry_topics,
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
        if mqtt_client is not None and is_water_heater:
            await hass.async_add_executor_job(
                _send_discovery_configs, mqtt_client, entry.data
            )
        if mqtt_client is not None:
            _LOGGER.info(
                "MQTT 已启用：%s:%s",
                entry.data[CONF_HOST],
                entry.data[CONF_PORT],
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
            str(entry.data.get(CONF_DEVICE_IP) or "").strip()
            or str(entry.data.get(CONF_FID) or "").strip()
        )
        if control_mode == CONTROL_MODE_LOCAL or has_local_identity:
            local_client = VanwardLocalClient(
                hass,
                device_ip=str(entry.data.get(CONF_DEVICE_IP) or ""),
                fid=str(entry.data.get(CONF_FID) or ""),
                port=UDP_PORT,
                mqtt_client=mqtt_client,
                entry_id=entry.entry_id,
                topics=entry_topics,
            )
            await hass.async_add_executor_job(local_client.start)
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
        else:
            _LOGGER.warning(
                "配置条目里没有手机号 / 设备号，云端通道未启动；请删除集成后重新添加"
            )

    # 旧版 voiceControl 指令集（只在老配置里存在，作为兜底）
    command_set = VanwardCommandSet.from_entry_data(entry.data)
    cloud_client = VanwardCloudClient(hass, command_set)

    # 共享的开关状态记录：温度快捷按钮据此判断要不要下发调温指令
    state_store = VanwardStateStore()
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
    if mqtt_client is not None and is_water_heater:
        entry.async_on_unload(
            async_dispatcher_connect(
                hass,
                signal_state_update(entry.entry_id),
                mqtt_state_publisher(mqtt_client, entry_topics),
            )
        )

    hass.data[DOMAIN][entry.entry_id] = {
        "mqtt_client": mqtt_client,
        "local_client": local_client,
        "cloud_client": cloud_client,
        "ws_client": ws_client,
        "state_store": state_store,
        "device_info": build_device_info(entry.data),
        "entry_data": dict(entry.data),
        "mqtt_topics": entry_topics,
        "is_water_heater": is_water_heater,
        "control_mode": control_mode,
    }

    try:
        await hass.config_entries.async_forward_entry_setups(
            entry, platforms_for(entry.data)
        )
    except Exception:
        # 平台装载失败时把已启动的 MQTT / UDP / WS 线程收掉，避免配置条目
        # 处于 SETUP_ERROR 却还在后台跑、占着 7799 或 MQTT 连接。
        _LOGGER.exception("万和集成平台装载失败，正在回收已启动的资源")
        await _async_release_entry_resources(hass, entry.entry_id)
        raise

    if ws_client is not None:
        try:
            await ws_client.async_start()
        except Exception:
            _LOGGER.exception("云端 websocket 启动失败，正在回收已启动的资源")
            await _async_release_entry_resources(hass, entry.entry_id)
            raise

    _LOGGER.info(
        "万和集成已启动：%s｜%s｜%s",
        entry.title,
        "本地控制（UDP 7799）" if control_mode == CONTROL_MODE_LOCAL else "云端控制",
        "热水器" if is_water_heater else "其它设备（仅云端状态展示）",
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """把旧配置升级到 v4：补上控制方式与设备品类字段."""
    if entry.version < 4:
        data = dict(entry.data)
        data.setdefault(CONF_CONTROL_MODE, CONTROL_MODE_CLOUD)
        data.setdefault(CONF_IS_WATER_HEATER, True)
        data.setdefault(CONF_DEVICE_IP, "")
        data.setdefault(CONF_FID, "")
        hass.config_entries.async_update_entry(entry, data=data, version=4)
        if not entry.data.get(CONF_MOBILE):
            _LOGGER.warning(
                "旧配置已升级到 v4，但里面没有手机号 / 密码，云端通道不会启动；"
                "请删除该集成后重新添加"
            )
    return True


async def _async_release_entry_resources(hass: HomeAssistant, entry_id: str) -> None:
    """停止某条配置条目的云端 / 本地 / MQTT 资源（卸载与启动失败共用）."""
    data = hass.data.get(DOMAIN, {}).pop(entry_id, None) or {}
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
        entry, platforms_for(entry.data)
    )

    if unload_ok:
        await _async_release_entry_resources(hass, entry.entry_id)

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
        "name": entry_data.get(CONF_ALIAS) or "万和热水器",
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
        "name": "万和热水器",
        "modes": ["off", "heat"],
        "temperature_command_topic": topics["temp_cmd"],
        "temperature_state_topic": topics["temp_state"],
        "mode_command_topic": topics["mode_cmd"],
        "mode_state_topic": topics["mode_state"],
        "unique_id": f"wh100_{tail}",
        "device": device_info,
        "state_off": "OFF",
        "payload_off": "OFF",
        "min_temp": 30,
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
        ("sscs", "实时产水", "L", "water"),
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
