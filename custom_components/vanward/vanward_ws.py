"""万和云端 websocket 客户端（登录 / 设备列表 / 状态 / 控制）.

协议来自 flows.json 与社区逆向结果：

* HTTP 登录：``POST /api/user/login``（``mobile`` + 明文 ``password``），
  返回 ``User.Uuid``（用户 id）、``User.Token``（token）、``Domain[]``（ws 域名）；
* 连 ``wss://{domain}:2301/ws``，每帧 5 字节头（1 字节操作码 + 大端 int32 负载长度）+ JSON；
* ``0x00`` 登录（``{"Id": uuid, "Token": token}``），响应里带 ``Devices[]``
  （``DeviceId`` / ``Product.Model`` / ``Product.Series`` / ``Status[36]`` / ``isOnline``）；
* ``0x22`` 设备主动推送状态；``0x04`` 写设备状态；``0x0A`` 心跳（空负载）。

整条链路不需要任何签名，登录后设备信息与状态都是自动拿到的。
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    AUTO_LOGIN_URL,
    BATH_MODES,
    CONF_ACCOUNT_PASSWORD,
    CONF_ALIAS,
    CONF_DEVICE_ID,
    CONF_DEVICE_IP,
    CONF_DEVICE_TYPE,
    CONF_MODEL,
    CONF_MOBILE,
    CONF_PRODUCT_ID,
    CONF_SERIES,
    CONF_SW_VERSION,
    CONF_TOKEN,
    CONF_UUID,
    CONF_WS_DOMAIN,
    DOMAIN,
    HEARTBEAT_INTERVAL,
    LOGIN_URL,
    OP_DEVICE_HEARTBEAT,
    OP_HEARTBEAT,
    OP_LOGIN,
    OP_STATUS_REPORT,
    OP_UPDATE,
    SEND_CMD_URL,
    WS_DEFAULT_DOMAIN,
    WS_PATH,
    WS_PORT,
    mask_mobile,
)
from .mqtt_client import signal_connection_update, signal_state_update

_LOGGER = logging.getLogger(__name__)

# 账号登录（密码）连续失败多少次后停止重试，提示用户重新配置
AUTH_MAX_RETRIES = 3

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)
# 控制请求要尽快失败好回退 websocket，别让实体动作卡 20 秒
_CTRL_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=8)
_LOGIN_TIMEOUT = 20
# 短暂断线不立刻把设备判离线：云端偶发踢连接时，UI 不会「在线/离线」反复跳
OFFLINE_GRACE_SECONDS = 120
# 一个万和账号只保持一条 ws：账号级会话表挂在 hass.data 下（不混进条目表）
ACCOUNT_SESSIONS_KEY = "vanward_account_sessions"
_HEADER = struct.Struct(">Bi")


def _as_bool(value: Any, default: bool = False) -> bool:
    """把服务端可能返回的 true / "false" / 0 统一成 bool."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "否")
    return bool(value)


def _code_ok(code: Any) -> bool:
    """云端 Code 成功值兼容 0 / "0" / 200 / "200"."""
    return code is None or str(code).strip() in ("0", "200")


def _normalize_domain(value: Any) -> str:
    """从登录响应的 Domain 字段提取纯主机名.

    官方偶发返回 ``{"Domain": "..."}`` 或带协议 / 端口 / 路径的地址，
    直接 str() 会拼出非法的 ws URL；这里统一清洗，空值回退默认域名。
    """
    text = ""
    if isinstance(value, dict):
        for key in ("Domain", "domain", "Url", "url", "Host", "host"):
            item = value.get(key)
            if item is None or isinstance(item, (dict, list)):
                continue
            text = str(item).strip()
            if text:
                break
    elif value is not None and not isinstance(value, (list, tuple)):
        text = str(value).strip()
    for prefix in ("wss://", "ws://", "https://", "http://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
            break
    # 去掉端口与路径，只保留主机名；IPv6 字面量不在官方返回值范围内
    text = text.split("/", 1)[0].split(":", 1)[0].strip()
    return text or WS_DEFAULT_DOMAIN


# 读状态下标（服务器返回的 Status[36]），来自社区逆向与官方 APK 对照
_READ_POWER = 1
_READ_MODE = 2
_READ_UNKNOWN_4 = 4
_READ_SET_TEMP = 6
# 燃气热水器当前出水温度 / 进水温度 / 风机转速
_READ_OUTLET_TEMP = 7
_READ_FLAGS = 8
_READ_HOT_LABOR = 11
_READ_INLET_TEMP = 12
_READ_FAN_RPM = 13
_READ_TOTAL_WATER = 14
_READ_TOTAL_GAS = 15
_READ_REAL_GAS = 17
_READ_CRUISE = 18
_READ_CRUISE_TEMP = 19
_READ_UNKNOWN_20 = 20
_READ_UNKNOWN_21 = 21
# 预约开关（写数组第 9 位镜像此位）
_READ_APPOINT = 23
# 水流量；旧代码误把 11 当成实时产水，11 实际是热负荷
_READ_WATER_FLOW = 25
_READ_RESERVE = 33
_READ_UNKNOWN_34 = 34
# 官方 App 19 项写数组的后 7 位（不同系列可能为 0，保留原值避免误清）
_READ_UNKNOWN_30 = 30
_READ_UNKNOWN_31 = 31
_READ_UNKNOWN_32 = 32
_READ_UNKNOWN_38 = 38
_READ_UNKNOWN_39 = 39
_READ_UNKNOWN_40 = 40
_READ_UNKNOWN_47 = 47

# 写状态下标（官方 App 发出去的 Status[19]，前 12 位与旧版一致）
_WRITE_POWER = 0
_WRITE_TEMP = 2
_WRITE_CRUISE = 5
_WRITE_CRUISE_TEMP = 6
_WRITE_RESERVE = 11

# 写 -> 读 的下标镜像，用于本地先更新状态、界面即时响应
_MIRROR = {
    _WRITE_POWER: _READ_POWER,
    1: _READ_MODE,
    _WRITE_TEMP: _READ_SET_TEMP,
    3: _READ_WATER_FLOW,
    4: _READ_UNKNOWN_4,
    _WRITE_CRUISE: _READ_CRUISE,
    _WRITE_CRUISE_TEMP: _READ_CRUISE_TEMP,
    7: _READ_UNKNOWN_20,
    8: _READ_UNKNOWN_21,
    9: _READ_APPOINT,
    10: _READ_UNKNOWN_34,
    _WRITE_RESERVE: _READ_RESERVE,
    12: _READ_UNKNOWN_30,
    13: _READ_UNKNOWN_31,
    14: _READ_UNKNOWN_32,
    15: _READ_UNKNOWN_38,
    16: _READ_UNKNOWN_39,
    17: _READ_UNKNOWN_40,
    18: _READ_UNKNOWN_47,
}

_CRUISE_NAMES = {0: "关闭", 1: "全天候", 2: "点动", 3: "预约", 4: "预约"}

# 云端零冷水字节：写数组 Status[5]，回读 Status[18]，与官方 App 的
# Q_Model.ZeroCold 一致：bit7 单巡航 / bit6 点动 / bit5 水增压 / bit4 E享，
# 低 4 位才是 zeroModel 模式码（0 关闭 / 1 全天候 / 2 点动 / 3~4 预约）。
_CLOUD_FLAG_SINGLE_CRUISE = 0x80
_CLOUD_FLAG_BOOST = 0x20
_CLOUD_FLAG_ECO = 0x10
_CLOUD_MODE_MASK = 0x0F


def _set_cloud_cruise_flag(current: int, mask: int, on: bool) -> int:
    """按 App 的 clickCruise/clickPressure 改零冷水标志位，保留模式低 4 位.

    App 在切换单巡航 / 水增压时会顺带把 E享 bit4 清 0，这里保持一致，避免
    把 App 不会同时下发的组合写回设备。旧版曾把单巡航误写成低 4 位 7，
    App 没有这个模式，写回前先归一化掉，避免设备停在非法模式。
    """
    base = int(current) & 0xFF
    if (base & _CLOUD_MODE_MASK) == 7:
        base &= 0xF0
    base &= ~_CLOUD_FLAG_ECO
    value = (base | mask) if on else (base & (0xFF ^ mask))
    return value & 0xFF


# ---------------------------------------------------------------- 异常

class VanwardError(Exception):
    """万和云相关的基类异常."""


class VanwardAuthError(VanwardError):
    """手机号或密码错误."""


class VanwardConnectionError(VanwardError):
    """网络 / websocket 连接失败."""


class VanwardNoDeviceError(VanwardError):
    """账号下没有任何设备."""


# ---------------------------------------------------------------- 帧工具

def pack_frame(opcode: int, payload: Any = None) -> bytes:
    """按 5 字节头 + JSON 负载打包一帧."""
    body = b"" if payload is None else json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return _HEADER.pack(opcode, len(body)) + body


def unpack_frame(raw: bytes) -> tuple[int, dict[str, Any], str]:
    """解析一帧，返回 (操作码, 负载字典, 原始文本).

    服务端在 token 无效等情况下回的是纯文本（实测为 ``Error 1102``），
    所以原始文本要一起带出去，方便日志和错误提示。
    """
    if len(raw) < 5:
        return -1, {}, ""
    opcode, length = _HEADER.unpack(raw[:5])
    body = raw[5:5 + length] if length > 0 else b""
    if not body:
        return opcode, {}, ""
    text = body.decode("utf-8", errors="ignore")
    try:
        data = json.loads(text)
    except ValueError:
        _LOGGER.debug("无法解析帧负载：%s", text[:200])
        return opcode, {}, text
    return opcode, data if isinstance(data, dict) else {}, text


def frame_bytes(message: Any) -> bytes | None:
    """把 websocket 消息统一成内部二进制帧；纯文本错误返回 None.

    部分服务端版本会用 TEXT 帧发登录响应或 ``Error 1102``。JSON 文本
    按内容还原成登录 / 状态帧；纯文本错误交给调用方断开重连。
    """
    msg_type = getattr(message, "type", None)
    if msg_type == aiohttp.WSMsgType.BINARY:
        data = getattr(message, "data", None)
        return data if isinstance(data, (bytes, bytearray)) else None
    if msg_type != aiohttp.WSMsgType.TEXT:
        return None
    text = getattr(message, "data", "")
    if not isinstance(text, str):
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if "Status" in payload and "Devices" not in payload:
        # 状态推送也可能带 Code / Msg 字段，不能一律当登录响应，
        # 否则会把状态帧送进登录分支、丢掉一次状态。
        opcode = OP_STATUS_REPORT
    else:
        opcode = OP_LOGIN
    return pack_frame(opcode, payload)


# ---------------------------------------------------------------- HTTP 登录

async def async_login(hass: HomeAssistant, mobile: str, password: str) -> dict[str, Any]:
    """手机号 + 密码登录，返回 uuid / token / ws 域名."""
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            LOGIN_URL,
            data={"code": "", "mobile": mobile, "password": password},
            headers={"Accept": "application/json, text/plain, */*"},
            timeout=_HTTP_TIMEOUT,
        ) as response:
            text = await response.text()
            status = response.status
    except aiohttp.ClientError as err:
        raise VanwardConnectionError(str(err)) from err
    except asyncio.TimeoutError as err:
        raise VanwardConnectionError("登录请求超时") from err

    try:
        data = json.loads(text)
    except ValueError:
        raise VanwardConnectionError(f"登录返回异常（HTTP {status}）：{text[:120]}") from None

    user = data.get("User") if isinstance(data, dict) else None
    if status != 200 or not isinstance(user, dict) or not user.get("Token"):
        message = ""
        if isinstance(data, dict):
            message = str(data.get("Message") or data.get("message") or "")
        if not message:
            message = text[:100]
        if status == 401 or "密码" in message or "账号" in message:
            raise VanwardAuthError(message or "账号或密码错误")
        raise VanwardConnectionError(message or f"登录失败（HTTP {status}）")

    domains = data.get("Domain") or []
    if isinstance(domains, (list, tuple)) and domains:
        domain = _normalize_domain(domains[0])
    elif domains:
        domain = _normalize_domain(domains)
    else:
        domain = WS_DEFAULT_DOMAIN
    return {
        CONF_UUID: str(user.get("Uuid") or ""),
        CONF_TOKEN: str(user.get("Token") or ""),
        CONF_WS_DOMAIN: domain,
        "mobile": str(user.get("Mobile") or mobile),
    }


async def async_auto_login(hass: HomeAssistant, uuid: str, token: str) -> dict[str, Any]:
    """用旧 token 换新 token（ws 连上后旧 token 会失效，重连前必须走这里）."""
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            AUTO_LOGIN_URL,
            data={"uuid": uuid, "token": token},
            headers={"Accept": "application/json, text/plain, */*"},
            timeout=_HTTP_TIMEOUT,
        ) as response:
            text = await response.text()
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
        # 续期失败不是致命错误：调用方会退回手机号 + 密码登录。
        _LOGGER.debug("自动续期请求失败：%s", err)
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    user = data.get("User") if isinstance(data, dict) else None
    if not isinstance(user, dict) or not user.get("Token"):
        return {}
    domains = data.get("Domain") or []
    result = {
        CONF_UUID: str(user.get("Uuid") or uuid),
        CONF_TOKEN: str(user.get("Token") or token),
    }
    if isinstance(domains, (list, tuple)) and domains:
        result[CONF_WS_DOMAIN] = _normalize_domain(domains[0])
    elif domains:
        result[CONF_WS_DOMAIN] = _normalize_domain(domains)
    return result


# ---------------------------------------------------------------- websocket 连接

async def _async_ws_connect(
    hass: HomeAssistant, domain: str
) -> aiohttp.ClientWebSocketResponse:
    """连接万和云 ws：始终校验证书，任何情况下都不降级跳过校验.

    这条连接携带账号 token 与设备状态，退化成 ssl=False 会让链路上任何人
    都能读取或篡改。证书有问题时直接报错，由用户修好系统证书链。
    """
    session = async_get_clientsession(hass)
    domain = _normalize_domain(domain) if domain else WS_DEFAULT_DOMAIN
    url = f"wss://{domain}:{WS_PORT}{WS_PATH}"
    try:
        return await session.ws_connect(
            url,
            heartbeat=None,
            timeout=_LOGIN_TIMEOUT,
            max_msg_size=0,
        )
    except (aiohttp.ClientSSLError, aiohttp.ClientConnectorCertificateError) as err:
        raise VanwardConnectionError(
            f"连接 {url} 的证书校验失败：{err}。请检查 Home Assistant 主机的根证书"
        ) from err
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
        raise VanwardConnectionError(f"连接 {url} 失败：{err}") from err


# 登录响应里设备列表可能挂在这些字段上，也兼容再包一层 data
_LIST_KEYS = (
    "Devices",
    "DevicesList",
    "DeviceList",
    "deviceList",
    "List",
    "list",
    "Items",
    "items",
    "Data",
    "data",
)
# 设备号字段的不同写法
_ID_KEYS = ("DeviceId", "DeviceID", "deviceId", "device_id", "DevId", "Id", "id")
# 状态 / 心跳帧顶层设备号的写法
_PAYLOAD_ID_KEYS = ("Id", "DeviceId", "DeviceID", "deviceId", "device_id", "id")
# 别名字段的不同写法
_ALIAS_KEYS = (
    "Alias",
    "alias",
    "DeviceName",
    "deviceName",
    "NickName",
    "nickName",
    "Remark",
    "Name",
)
# 设备类型字段的不同写法（"燃气热水器" / "吸油烟机" 这类展示名）
_TYPE_KEYS = (
    "Type",
    "type",
    "CatagoryName",
    "catagoryName",
    "CategoryName",
    "categoryName",
    "ProductType",
    "productType",
    "DeviceType",
    "deviceType",
    "Name",
    "name",
)


def _status_int(value: Any) -> int | None:
    """回读值转整数；云端偶尔给 "1.0" 这类浮点串，转不了返回 None."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _first_str(source: Any, keys: tuple[str, ...]) -> str:
    """按给定优先级从字典里取第一个非空字符串值."""
    if not isinstance(source, dict):
        return ""
    for key in keys:
        value = source.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _extract_device_items(payload: Any, depth: int = 0) -> list[dict[str, Any]]:
    """从一帧负载里捞设备条目，兼容 Devices / DeviceList / data.Devices 等包裹."""
    if not isinstance(payload, dict) or depth > 2:
        return []
    items: list[dict[str, Any]] = []
    for key in _LIST_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            items.extend(item for item in value if isinstance(item, dict))
        elif isinstance(value, dict):
            # 例如 {"data": {"Devices": [...]}}，往下钻一层
            items.extend(_extract_device_items(value, depth + 1))
    return items


def _device_items(payload: Any) -> list[dict[str, Any]]:
    """从响应里取设备列表；payload 本身就是单台设备时也要认出来."""
    if not isinstance(payload, dict):
        return []
    items = _extract_device_items(payload)
    if items:
        return items
    # 登录 / 设备列表接口有时直接返回设备对象（可能再包一层 Data），
    # 不再给 Devices 数组。
    if any(key in payload for key in _ID_KEYS):
        return [payload]
    for key in ("Data", "data"):
        value = payload.get(key)
        if isinstance(value, dict) and any(item in value for item in _ID_KEYS):
            return [value]
    return []


def _status_list(value: Any) -> list[int]:
    """把 Status 统一成整数数组（兼容 list / JSON 串 / 逗号串）."""
    if isinstance(value, (list, tuple)):
        items = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            items = parsed
        else:
            items = [
                part
                for part in text.replace(";", ",").replace(" ", ",").split(",")
                if part.strip()
            ]
    else:
        return []
    result: list[int] = []
    for item in items:
        try:
            # 有些固件把状态写成 "1.0" / 2.9 这种浮点串；直接 int() 会失败，
            # 这里先转 float 再取整，避免整个状态数组被 0 带偏。
            result.append(int(float(item)))
        except (TypeError, ValueError, OverflowError):
            # 保留位置，避免 status_N 整体错位
            result.append(0)
    return result


def normalize_device(device: dict[str, Any]) -> dict[str, Any]:
    """把 ws 登录响应里的设备整理成统一结构（字段名尽量兼容）."""
    product = device.get("Product") if isinstance(device.get("Product"), dict) else {}
    device_id = _first_str(device, _ID_KEYS)
    alias = _first_str(device, _ALIAS_KEYS)
    model = _first_str(product, ("Model", "model", "ProductModel")) or _first_str(
        device, ("Model", "model")
    )
    # 设备类型：燃气热水器 / 电热水器 / 吸油烟机 / 壁挂炉 ……
    device_type = _first_str(product, _TYPE_KEYS) or _first_str(device, _TYPE_KEYS)
    series = _first_str(product, ("Series", "series")) or _first_str(
        device, ("Series", "series")
    )
    online = device.get("isOnline")
    if online is None:
        online = device.get("IsOnline", device.get("online"))
    status = device.get("Status")
    if status is None:
        status = device.get("status")
    # 少数机型会在设备信息里带上局域网地址，能拿到就直接作为「本地控制」的默认 IP
    device_ip = _first_str(
        device,
        (
            "Ip",
            "IP",
            "ip",
            "LocalIp",
            "localIp",
            "LanIp",
            "lanIp",
            "WifiIp",
            "wifiIp",
            "DeviceIp",
            "deviceIp",
        ),
    ) or _first_str(
        product,
        ("Ip", "IP", "ip", "LocalIp", "localIp", "LanIp", "WifiIp"),
    )
    pid = _first_str(product, ("ProductId", "ProductID", "productId", "PId", "Id"))
    return {
        CONF_DEVICE_ID: device_id,
        CONF_ALIAS: alias,
        CONF_MODEL: model,
        CONF_SERIES: series,
        CONF_PRODUCT_ID: pid,
        CONF_SW_VERSION: _first_str(device, ("Version", "version", "SWVersion")),
        CONF_DEVICE_TYPE: device_type,
        CONF_DEVICE_IP: device_ip,
        "online": _as_bool(online, False),
        "status": _status_list(status),
    }


def _dedupe_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按设备号去重，保留第一次出现的顺序."""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for device in devices:
        device_id = device.get(CONF_DEVICE_ID) or ""
        if not device_id:
            # 没有设备号的条目无法建立唯一配置，也不能安全下发命令
            continue
        if device_id in seen:
            continue
        seen.add(device_id)
        result.append(device)
    return result


async def async_fetch_devices(
    hass: HomeAssistant, uuid: str, token: str, domain: str
) -> list[dict[str, Any]]:
    """连一次 ws，只做登录，收齐账号下全部设备后断开.

    服务端可能把不同品类的设备分批下发（多帧 0x00），所以拿到第一帧后
    还要再等 8 秒静默期，把后续帧一起合并。
    """
    ws = await _async_ws_connect(hass, domain or WS_DEFAULT_DOMAIN)
    devices: list[dict[str, Any]] = []
    raw_items: list[dict[str, Any]] = []
    dumped = False
    try:
        await ws.send_bytes(pack_frame(OP_LOGIN, {"Id": uuid, "Token": token}))
        # 首帧最多 20 秒，首帧后再守 8 秒静默；外层必须比这两段更长，
        # 否则首帧来晚时会把已经收到的设备一起丢掉。
        async with asyncio.timeout(_LOGIN_TIMEOUT + 10):
            collect_until: float | None = None
            loop = asyncio.get_running_loop()
            while True:
                # 第一帧最多等 20 秒；之后每次最多等 2 秒静默，
                # 首帧之后再守 8 秒就收手（服务端可能把不同品类分批下发）
                if collect_until is None:
                    wait = _LOGIN_TIMEOUT
                else:
                    remain = collect_until - loop.time()
                    if remain <= 0:
                        break
                    wait = min(2.0, remain)
                try:
                    message = await asyncio.wait_for(ws.receive(), wait)
                except asyncio.TimeoutError:
                    break
                if message.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.ERROR,
                ):
                    if devices:
                        break
                    raise VanwardConnectionError("登录还没返回，连接就被关闭了")
                raw = frame_bytes(message)
                if raw is None:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        text = str(getattr(message, "data", ""))[:200]
                        if devices:
                            break
                        raise VanwardConnectionError(f"登录被拒绝：{text}")
                    continue
                opcode, payload, text = unpack_frame(raw)
                if opcode != OP_LOGIN:
                    continue
                if not payload:
                    if devices:
                        break
                    raise VanwardConnectionError(
                        f"登录被拒绝：{text or '服务端返回空内容'}"
                    )
                if not _code_ok(payload.get("Code")):
                    raise VanwardConnectionError(
                        f"登录被拒绝：{payload.get('Msg') or payload.get('Code')}"
                    )
                items = _device_items(payload)
                if items and not dumped:
                    dumped = True
                    # 只打一次：万一还有设备没列出来，这两行日志能定位字段名
                    _LOGGER.info(
                        "ws 登录响应字段：%s；设备条目字段：%s",
                        sorted(payload.keys()),
                        sorted(items[0].keys()),
                    )
                raw_items.extend(items)
                devices = _dedupe_devices(
                    [normalize_device(item) for item in raw_items]
                )
                if devices and collect_until is None:
                    # 收到设备后最多再等 8 秒，把后续批次也收进来
                    collect_until = loop.time() + 8
    except asyncio.TimeoutError as err:
        if not raw_items:
            raise VanwardConnectionError("等待设备列表超时") from err
        _LOGGER.warning("等待设备列表超时，但已收到 %s 台，先返回已有设备", len(raw_items))
    finally:
        # 关闭失败不能盖掉已经收到的设备列表
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("关闭临时设备列表 ws 失败", exc_info=True)

    if not raw_items:
        raise VanwardNoDeviceError("账号下没有找到设备")

    usable = _dedupe_devices([normalize_device(item) for item in raw_items])
    missing = sum(
        1
        for item in raw_items
        if not normalize_device(item).get(CONF_DEVICE_ID)
    )
    if missing:
        _LOGGER.warning(
            "有 %s 台设备缺少设备号，已跳过；原始字段：%s",
            missing,
            sorted(raw_items[0].keys()) if raw_items else [],
        )
    if not usable:
        raise VanwardNoDeviceError(
            "账号下的设备都缺少设备号，请把日志里「设备条目字段」那行发给我"
        )

    _LOGGER.info(
        "从云端拿到 %s 台设备：%s",
        len(usable),
        "、".join(
            f"{d.get(CONF_ALIAS) or d.get(CONF_MODEL) or d[CONF_DEVICE_ID]}"
            f"({d.get(CONF_DEVICE_TYPE) or '未知类型'})"
            for d in usable
        ),
    )
    return usable


# ---------------------------------------------------------------- 常驻客户端

class VanwardWSClient:
    """常驻的云端 websocket 客户端：登录、心跳、状态推送、写状态."""

    def __init__(
        self, hass: HomeAssistant, data: dict[str, Any], entry_id: str = ""
    ) -> None:
        """Initialize the client."""
        self.hass = hass
        self._entry_id = str(entry_id or "")
        self._mobile = str(data.get(CONF_MOBILE) or "")
        self._password = str(data.get(CONF_ACCOUNT_PASSWORD) or "")
        self._uuid = str(data.get(CONF_UUID) or "")
        self._token = str(data.get(CONF_TOKEN) or "")
        self._domain = _normalize_domain(data.get(CONF_WS_DOMAIN))
        self._device_id = str(data.get(CONF_DEVICE_ID) or "")
        self._model = str(data.get(CONF_MODEL) or "")
        self._series = str(data.get(CONF_SERIES) or "")

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task | None = None
        self._send_lock = asyncio.Lock()
        self._read_status: list[int] | None = None
        self._write_status: list[int] | None = None
        self._retry_delay = 10
        self._stop = False
        self._online = False
        self._last_state: dict[str, Any] | None = None
        # 登录成功才重置退避；连上 TCP 但被踢时不重置，避免每 10 秒闪一次
        self._login_ok = False
        self._last_ok = 0.0
        self._fail_count = 0
        self._offline_task: asyncio.Task | None = None
        # 账号级共享连接：由 VanwardAccountSession 持有，本对象只负责一台设备
        self._session: VanwardAccountSession | None = None

    # -------------------------------------------------------------- 生命周期

    @property
    def _signal(self) -> str:
        """本条目专属的状态信号（没有 entry_id 时退回设备号，保证不串台）."""
        return signal_state_update(self._entry_id or self._device_id or "default")

    @property
    def _connection_signal(self) -> str:
        """本条目专属的连接状态信号."""
        return signal_connection_update(self._entry_id or self._device_id or "default")

    def _notify_connection(self) -> None:
        """通知实体重算 available（连上 / 断开时调用）."""
        async_dispatcher_send(self.hass, self._connection_signal)

    @property
    def connected(self) -> bool:
        """ws 是否已连上（共用账号会话时看会话）."""
        session = getattr(self, "_session", None)
        if session is not None:
            return session.connected
        return self._ws is not None and not self._ws.closed

    @property
    def available(self) -> bool:
        """实体可用性：连接正常，或刚断线仍在宽限期内.

        云端偶尔会主动踢连接（尤其同一账号多条连接同时刷新 token），
        立刻把实体标不可用会让界面每隔十几秒闪一次；登录成功过的连接
        在 ``OFFLINE_GRACE_SECONDS`` 内仍视为可用，真正离线再由宽限任务
        统一置为不可用。
        """
        session = getattr(self, "_session", None)
        if session is not None:
            return session.available
        if self.connected and getattr(self, "_login_ok", False):
            return True
        if not getattr(self, "_last_ok", 0.0):
            return False
        return time.monotonic() - self._last_ok < OFFLINE_GRACE_SECONDS

    def _cancel_offline_task(self) -> None:
        """连上了就取消待执行的离线判定."""
        task, self._offline_task = self._offline_task, None
        if task is not None and not task.done():
            task.cancel()

    def _mark_login_ok(self) -> None:
        """登录成功：清退避、清失败计数、撤销待执行的离线判定."""
        self._login_ok = True
        self._last_ok = time.monotonic()
        self._retry_delay = 10
        self._fail_count = 0
        self._cancel_offline_task()
        # 实体可能是在“TCP 已连、尚未登录”时创建的，当时 available=False。
        # 登录成功后必须再通知一次，否则单巡航/水增压这类初始为 off 的开关
        # 不会主动写状态，界面会一直灰着显示不可用。
        self._notify_connection()

    def _mark_alive(self) -> None:
        """收到设备状态/心跳，记一次存活时间."""
        self._last_ok = time.monotonic()

    def _schedule_offline(self) -> None:
        """断线后延迟判定离线，期间重连成功就不判."""
        if self._stop or not self._login_ok:
            return
        if self._offline_task is not None and not self._offline_task.done():
            return
        creator = getattr(self.hass, "async_create_task", None)
        if creator is None:
            # 极老的 HA 或测试桩：没有任务接口就直接按离线处理
            self._online = False
            self._dispatch_state()
            return
        self._offline_task = creator(self._async_mark_offline_after_grace())

    async def _async_mark_offline_after_grace(self) -> None:
        """宽限期到了还没连上，才把设备标离线."""
        try:
            await asyncio.sleep(OFFLINE_GRACE_SECONDS)
        except asyncio.CancelledError:
            raise
        if self.connected and self._login_ok:
            return
        if time.monotonic() - self._last_ok < OFFLINE_GRACE_SECONDS:
            return
        self._online = False
        self._dispatch_state()
        self._notify_connection()
        _LOGGER.info("万和云断线超过 %s 秒，设备标记为离线", OFFLINE_GRACE_SECONDS)

    def _force_offline(self) -> None:
        """立即置为离线（账号密码连续失败停连时用），不等宽限期."""
        self._login_ok = False
        self._online = False
        self._cancel_offline_task()
        if self._read_status is None:
            self._dispatch_offline_only()
        else:
            self._dispatch_state()
        self._notify_connection()

    @property
    def online(self) -> bool:
        """设备是否在线（最近一次登录响应里的 isOnline）."""
        return self._online

    async def async_start(self) -> None:
        """加入账号级共享连接（同一账号只登录一次）."""
        if getattr(self, "_session", None) is not None:
            return
        # 条目卸载后重新加载时，_stop 可能还停在 True；不清掉会导致断线后
        # 不再安排「宽限期到点标记离线」，实体一直停在最后一次在线状态。
        self._stop = False
        self._login_ok = False
        self._last_ok = 0.0
        session = async_get_account_session(self.hass, self._account_data())
        session.register(self)
        await session.async_start()

    async def async_stop(self) -> None:
        """退出共享连接；最后一条条目退出时才真正断开 ws."""
        session, self._session = getattr(self, "_session", None), None
        if session is not None:
            self._cancel_offline_task()
            session.unregister(self)
            await session.async_stop_if_empty()
            return
        self._stop = True
        self._cancel_offline_task()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._async_close()

    def _account_data(self) -> dict[str, Any]:
        """账号级会话需要的凭据."""
        return {
            CONF_MOBILE: self._mobile,
            CONF_ACCOUNT_PASSWORD: self._password,
            CONF_UUID: self._uuid,
            CONF_TOKEN: self._token,
            CONF_WS_DOMAIN: self._domain,
        }

    async def _async_close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - 关闭失败无影响
                pass

    async def _async_run(self) -> None:
        """自动重连主循环."""
        while not self._stop:
            try:
                await self._async_session()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - 任何异常都只影响本次连接
                self._fail_count += 1
                if self._fail_count >= 3:
                    _LOGGER.warning("万和云连接中断（连续第 %s 次）：%s", self._fail_count, err)
                else:
                    _LOGGER.debug("万和云连接中断：%s", err)
            if self._stop:
                break
            _LOGGER.info("%s 秒后重连万和云", self._retry_delay)
            await asyncio.sleep(self._retry_delay)
            self._retry_delay = min(self._retry_delay * 2, 300)

    async def _async_refresh_token(self) -> None:
        """重连前刷新 token（旧 token 在 ws 建立后即失效）."""
        if self._uuid and self._token:
            try:
                refreshed = await async_auto_login(self.hass, self._uuid, self._token)
            except VanwardError as err:
                # 自动刷新失败（token 过期 / 服务端拒绝 / 网络异常）时，
                # 下面还有账号密码兜底，不能直接拿旧 token 反复重连。
                _LOGGER.debug("自动刷新 token 失败，尝试账号密码：%s", err)
            else:
                if refreshed.get(CONF_TOKEN):
                    self._token = refreshed[CONF_TOKEN]
                    self._uuid = refreshed.get(CONF_UUID, self._uuid)
                    self._domain = _normalize_domain(
                        refreshed.get(CONF_WS_DOMAIN, self._domain)
                    )
                    return
        if self._mobile and self._password:
            login = await async_login(self.hass, self._mobile, self._password)
            self._uuid = login[CONF_UUID]
            self._token = login[CONF_TOKEN]
            self._domain = _normalize_domain(
                login.get(CONF_WS_DOMAIN, self._domain)
            )

    async def _async_session(self) -> None:
        """完成一次「刷新 token + 连接 + 登录 + 持续收包」."""
        try:
            await self._async_refresh_token()
        except VanwardError as err:
            _LOGGER.debug("刷新 token 失败，直接用现有 token 连接：%s", err)

        ws = await _async_ws_connect(self.hass, self._domain)
        self._ws = ws
        # TCP 连上不等于登录成功；登录响应回来才重新置 True
        self._login_ok = False
        self._notify_connection()
        heartbeat: asyncio.Task | None = None
        try:
            await ws.send_bytes(pack_frame(OP_LOGIN, {"Id": self._uuid, "Token": self._token}))
            heartbeat = self.hass.async_create_task(self._async_heartbeat(ws))
            async for message in ws:
                raw = frame_bytes(message)
                if raw is not None:
                    self._handle_frame(raw)
                elif message.type == aiohttp.WSMsgType.TEXT:
                    _LOGGER.error(
                        "万和云返回文本错误：%s（断开后刷新 token 重连）",
                        str(getattr(message, "data", ""))[:200],
                    )
                    await self._async_close()
                    break
                elif message.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
            await self._async_close()
            # 不立刻置离线：先给宽限期，避免频繁重连时在线/离线来回跳
            self._schedule_offline()
            self._notify_connection()

    async def _async_heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """定时发心跳，断了自己退出让主循环重连."""
        try:
            while not ws.closed:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                if ws.closed:
                    return
                async with self._send_lock:
                    await ws.send_bytes(pack_frame(OP_HEARTBEAT))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - 心跳失败即触发重连
            _LOGGER.debug("心跳发送失败：%s", err)
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- 收包

    def _handle_frame(self, raw: bytes) -> None:
        """处理收到的一帧."""
        opcode, payload, text = unpack_frame(raw)
        if opcode == OP_LOGIN:
            if isinstance(payload, dict) and not _code_ok(payload.get("Code")):
                # 有些服务端版本把 token 失效放在 JSON 的 Code 里，而不是纯文本
                message = str(payload.get("Message") or payload.get("message") or payload.get("Code"))
                _LOGGER.error("万和云登录被拒绝：%s（刷新 token 后重连）", message)
                if getattr(self, "_session", None) is None:
                    self.hass.async_create_task(self._async_close())
                return
            if text and not payload:
                # token 失效等：主动断开，让主循环刷新 token 后重连
                _LOGGER.error("万和云登录被拒绝：%s（刷新 token 后重连）", text)
                if getattr(self, "_session", None) is None:
                    self.hass.async_create_task(self._async_close())
                return
            if not isinstance(payload, dict) or not payload:
                # 空二进制登录帧（没有 Code、没有 Devices）绝不能当成登录成功：
                # 以前这里会直接 _mark_login_ok()，实体显示「云端可用」但永远
                # 收不到设备状态，控制全部假成功。
                _LOGGER.error("万和云登录响应为空二进制帧，不视为登录成功（断开重连）")
                if getattr(self, "_session", None) is None:
                    self.hass.async_create_task(self._async_close())
                return
            # 登录成功（哪怕这次响应里没带本设备）就重置退避并撤销离线判定
            self._mark_login_ok()
            for item in _device_items(payload):
                device = normalize_device(item)
                if device[CONF_DEVICE_ID] != self._device_id:
                    continue
                self._online = device["online"]
                self._model = device[CONF_MODEL] or self._model
                self._series = device[CONF_SERIES] or self._series
                if device["status"]:
                    self._apply_read_status(device["status"])
                elif self._read_status is not None:
                    # 登录响应说设备离线、但没带状态：用旧数组补发一次 online=False，
                    # 让「云端状态」等实体不要一直停在在线。
                    self._dispatch_state()
                else:
                    self._dispatch_offline_only()
                _LOGGER.info(
                    "万和云已登录：%s（%s %s）%s",
                    device[CONF_ALIAS] or device[CONF_DEVICE_TYPE] or self._device_id,
                    device[CONF_DEVICE_TYPE],
                    self._model,
                    "在线" if self._online else "离线",
                )
                return
            _LOGGER.debug("登录响应里没有找到设备 %s（服务端可能分批下发）", self._device_id)
        elif opcode == OP_STATUS_REPORT:
            if _first_str(payload, _PAYLOAD_ID_KEYS) != self._device_id:
                return
            raw_status = payload.get("Status")
            if raw_status in (None, ""):
                raw_status = payload.get("status")
            status = _status_list(raw_status)
            if status:
                self._online = True
                self._mark_alive()
                self._apply_read_status(status)
        elif opcode == OP_DEVICE_HEARTBEAT:
            if _first_str(payload, _PAYLOAD_ID_KEYS) != self._device_id:
                return
            self._online = True
            self._mark_alive()
            # 设备定时心跳：顺手补发一次缓存状态，
            # 避免实体比首包登录响应晚创建时一直显示旧值
            if self._last_state is not None:
                # 设备心跳说明它活着，补发的缓存状态也要把 online 改回 True
                self._last_state["online"] = True
                async_dispatcher_send(self.hass, self._signal, self._last_state)

    def _apply_read_status(self, status: list[int]) -> None:
        """保存读状态 -> 换算写状态 -> 推给实体."""
        # 复用 _status_list：单个浮点 / 空值只把该位补 0，不再整帧丢弃。
        read = _status_list(status)
        if not read:
            _LOGGER.warning("设备状态为空或无法解析，整帧已忽略：%s", str(status)[:120])
            return
        self._read_status = read
        self._write_status = self._build_write_status(self._read_status)
        self._dispatch_state()

    def _build_write_status(self, read: list[int]) -> list[int] | None:
        """读状态按官方 App 反序列化成写状态（19 项）.

        回读数组比写数组短时，优先沿用上一次写数组里同一位置的旧值，
        避免每帧都把缺失项写成 0。关键控制位（电源 / 模式 / 温度 / 零冷水
        / 预约 / 水流量）如果从来没读到过，直接返回 None，拒绝下发，等设备
        上报完整状态后再控制；只有尾部几个未知保留位允许退回 0。
        """
        critical = {
            _READ_POWER,
            _READ_MODE,
            _READ_SET_TEMP,
            _READ_WATER_FLOW,
            _READ_UNKNOWN_4,
            _READ_CRUISE,
            _READ_CRUISE_TEMP,
            _READ_UNKNOWN_20,
            _READ_UNKNOWN_21,
            _READ_APPOINT,
            _READ_UNKNOWN_34,
            _READ_RESERVE,
        }
        indexes = [
            _READ_POWER,
            _READ_MODE,
            _READ_SET_TEMP,
            _READ_WATER_FLOW,
            _READ_UNKNOWN_4,
            _READ_CRUISE,
            _READ_CRUISE_TEMP,
            _READ_UNKNOWN_20,
            _READ_UNKNOWN_21,
            _READ_APPOINT,
            _READ_UNKNOWN_34,
            _READ_RESERVE,
            # 官方 App 19 项写数组的后 7 位；前 12 位与旧版完全一致
            _READ_UNKNOWN_30,
            _READ_UNKNOWN_31,
            _READ_UNKNOWN_32,
            _READ_UNKNOWN_38,
            _READ_UNKNOWN_39,
            _READ_UNKNOWN_40,
            _READ_UNKNOWN_47,
        ]
        previous_status = getattr(self, "_write_status", None)
        previous = (
            list(previous_status)
            if isinstance(previous_status, list)
            and len(previous_status) == len(indexes)
            else None
        )
        result: list[int] = []
        missing: list[int] = []
        for position, index in enumerate(indexes):
            if index < len(read):
                number = _status_int(read[index])
                if number is not None:
                    result.append(number)
                    continue
            if previous is not None:
                result.append(previous[position])
                continue
            if index in critical:
                missing.append(index)
            result.append(0)
        if missing:
            if not getattr(self, "_write_missing_warned", False):
                self._write_missing_warned = True
                _LOGGER.warning(
                    "设备状态缺少关键下标 %s，已暂停写控制；等设备上报完整状态后自动恢复",
                    missing,
                )
            return None
        return result

    def _dispatch_state(self) -> None:
        """把状态换算成实体用的字典，通过 dispatcher 发给各平台."""
        if self._read_status is None:
            return
        state = self.parse_state(self._read_status, online=self._online)
        self._last_state = state
        async_dispatcher_send(self.hass, self._signal, state)

    def _dispatch_offline_only(self) -> None:
        """还没收到过状态、但登录响应已明确离线：只推在线标志."""
        state = {
            "switch": "",
            "power": False,
            "raw": [],
            "source": "cloud",
            "online": self._online,
        }
        self._last_state = state
        async_dispatcher_send(self.hass, self._signal, state)

    @staticmethod
    def parse_state(read: list[int], online: bool = True) -> dict[str, Any]:
        """读状态 -> 实体状态字典（键名与 UDP 通道一致）."""

        def idx(index: int) -> int:
            return int(read[index]) if index < len(read) else 0

        cruise = idx(_READ_CRUISE)
        zero_cold_mode = cruise & _CLOUD_MODE_MASK
        mode_name = _CRUISE_NAMES.get(zero_cold_mode, f"未知模式({zero_cold_mode})")
        if cruise & _CLOUD_FLAG_SINGLE_CRUISE:
            # App 的零冷水标题在单巡航时直接显示「单巡航」，优先于低 4 位模式
            cruise_name = "单巡航"
        elif cruise & _CLOUD_FLAG_BOOST:
            cruise_name = f"水增压 {mode_name}"
        else:
            cruise_name = mode_name
        bath_code = idx(_READ_MODE)

        return {
            "switch": "打开" if idx(_READ_POWER) else "关闭",
            "power": bool(idx(_READ_POWER)),
            "set_temp": idx(_READ_SET_TEMP),
            # 燃气热水器实时参数：7 出水温度、12 进水温度、13 风机转速、25 水流量
            "current_temp": idx(_READ_OUTLET_TEMP),
            "inlet_temp": idx(_READ_INLET_TEMP),
            "fan_rpm": idx(_READ_FAN_RPM),
            "bath_mode_code": bath_code,
            "bath_mode": BATH_MODES.get(bath_code, f"未知模式({bath_code})"),
            "cruise_mode": cruise_name,
            "cruise_mode_code": cruise,
            "zero_cold_mode": zero_cold_mode,
            "single_cruise": bool(cruise & _CLOUD_FLAG_SINGLE_CRUISE),
            "water_boost": bool(cruise & _CLOUD_FLAG_BOOST),
            # 11 是热负荷 ×0.1，不是实时产水量；实时水流量走 25（APK 直接显示原值）
            "hot_labor": round(idx(_READ_HOT_LABOR) / 10, 2),
            "real_time_water": round(idx(_READ_WATER_FLOW), 2),
            "real_time_gas": round(idx(_READ_REAL_GAS) / 10, 3),
            "total_water": round(idx(_READ_TOTAL_WATER) / 10, 2),
            "total_gas": round(idx(_READ_TOTAL_GAS) / 10, 3),
            "flags": idx(_READ_FLAGS),
            "appoint": bool(idx(_READ_APPOINT)),
            # 非热水器设备只靠这几个通用键展示云端内容
            "raw": list(read),
            "source": "cloud",
            "online": bool(online),
        }

    # -------------------------------------------------------------- 控制

    async def async_set_power(self, on: bool) -> bool:
        """开 / 关热水器."""
        return await self._async_write(_WRITE_POWER, 1 if on else 0)

    async def async_set_temperature(self, temperature: int) -> bool:
        """设置水温."""
        try:
            temperature = int(temperature)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("温度值不是整数：%s，已忽略", temperature)
            return False
        return await self._async_write(_WRITE_TEMP, temperature)

    async def async_set_cruise_mode(self, mode: int) -> bool:
        """设置零冷水低 4 位模式：0 关闭 / 1 全天候 / 2 点动 / 3~4 预约."""
        if self._write_status is None:
            _LOGGER.warning("还没收到设备状态，巡航模式指令已忽略")
            return False
        try:
            mode = int(mode)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("巡航模式不是整数：%s，已忽略", mode)
            return False
        current = self._write_status[_WRITE_CRUISE]
        value = (current & 0xF0) | (mode & _CLOUD_MODE_MASK)
        return await self._async_write(_WRITE_CRUISE, value)

    async def async_trigger_cruise(self) -> bool:
        """打开单巡航（bit7），与 App 的 clickCruise 一致，不碰低 4 位模式."""
        return await self.async_set_single_cruise(True)

    async def async_set_bath_mode(self, code: int) -> bool:
        """切换卫浴模式（写状态下标 1）：1 普通 / 3 浴缸 / 17 洗漱 / 24 儿童浴 / 27 冷热浴."""
        try:
            code = int(code)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("未知卫浴模式码 %s，指令已忽略", code)
            return False
        if code not in BATH_MODES:
            _LOGGER.warning("未知卫浴模式码 %s，指令已忽略", code)
            return False
        return await self._async_write(1, code)

    async def async_set_boost(self, on: bool) -> bool:
        """水增压：零冷水字节 bit5，保留 bit7/bit6 与低 4 位模式."""
        if self._write_status is None:
            _LOGGER.warning("还没收到设备状态，水增压指令已忽略")
            return False
        current = self._write_status[_WRITE_CRUISE]
        value = _set_cloud_cruise_flag(current, _CLOUD_FLAG_BOOST, on)
        return await self._async_write(_WRITE_CRUISE, value)

    async def async_set_single_cruise(self, on: bool) -> bool:
        """单巡航：零冷水字节 bit7，保留 bit6/bit5 与低 4 位模式."""
        if self._write_status is None:
            _LOGGER.warning("还没收到设备状态，单巡航指令已忽略")
            return False
        current = self._write_status[_WRITE_CRUISE]
        value = _set_cloud_cruise_flag(current, _CLOUD_FLAG_SINGLE_CRUISE, on)
        return await self._async_write(_WRITE_CRUISE, value)

    async def _async_send_payload(self, payload: dict[str, Any]) -> bool:
        """发一帧 0x04；共用账号会话时借会话的连接发出去."""
        session = getattr(self, "_session", None)
        if session is not None:
            return await session.async_send_payload(payload)
        ws = self._ws
        if ws is None or ws.closed:
            _LOGGER.warning("万和云未连接，指令已忽略")
            return False
        async with self._send_lock:
            try:
                await ws.send_bytes(pack_frame(OP_UPDATE, payload))
            except Exception as err:  # noqa: BLE001 - 发送失败等重连
                _LOGGER.error("写设备状态失败：%s", err)
                return False
        return True

    async def _async_write(self, index: int, value: int) -> bool:
        """改一个写状态字段并整包下发."""
        if self._write_status is None:
            _LOGGER.warning("还没收到设备状态，指令已忽略（等下一次状态推送后重试）")
            return False
        if index < 0 or index >= len(self._write_status):
            _LOGGER.warning("状态下标 %s 超出设备状态长度 %s，已忽略", index, len(self._write_status))
            return False
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("状态值不是整数：%s，已忽略", value)
            return False
        ws = self._ws
        if getattr(self, "_session", None) is None and (ws is None or ws.closed):
            _LOGGER.warning("万和云未连接，指令已忽略")
            return False

        new_status = list(self._write_status)
        new_status[index] = number
        mirror = _MIRROR.get(index)
        payload = {
            "Status": new_status,
            "Id": self._device_id,
            "MsgId": 1,
            "Timestamp": int(time.time()),
            "Model": self._model,
            "Series": self._series,
        }
        if not await self._async_send_payload(payload):
            # 热水器只走 ws：App 的热水器控制不使用 sendCtrlCommandToDevice，
            # 那条 HTTP 接口即使返回 Code=ok 设备也不会执行，容易造成“界面变了、
            # 设备没动”的假成功，所以这里不再回退 HTTP。
            _LOGGER.warning("云端未连接，热水器指令未下发：字段 %s = %s", index, value)
            return False
        # 只有发送成功才改缓存，失败时保持原状态等重试
        self._write_status = new_status
        if (
            mirror is not None
            and self._read_status is not None
            and mirror < len(self._read_status)
        ):
            self._read_status[mirror] = number

        self._dispatch_state()
        _LOGGER.info("已下发状态：字段 %s = %s", index, value)
        return True

    # -------------------------------------------------------------- 非热水器通用控制
    async def _async_send_update(
        self,
        values: list[int],
        *,
        update_cache: bool,
        http_fallback: bool = True,
    ) -> bool:
        """下发一组状态值；短控制帧不改本地缓存，等设备 0x22 推送回读."""
        ws = self._ws
        if getattr(self, "_session", None) is None and (ws is None or ws.closed):
            _LOGGER.warning("万和云未连接，状态未下发")
            return False
        try:
            numbers = [int(value) for value in values]
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("状态数组里有非数字，已忽略：%s", values)
            return False
        if not numbers:
            _LOGGER.warning("状态数组为空，已忽略")
            return False

        payload = {
            "Status": numbers,
            "Id": self._device_id,
            "MsgId": 1,
            "Timestamp": int(time.time()),
            "Model": self._model,
            "Series": self._series,
        }
        if not await self._async_send_payload(payload):
            if not http_fallback or not await self._async_send_status_http_compat(numbers):
                return False

        if update_cache:
            self._read_status = list(numbers)
            self._dispatch_state()
        _LOGGER.info("已下发状态：%s 项", len(numbers))
        return True

    async def async_write_status(
        self, status: list[int], *, update_cache: bool = True
    ) -> bool:
        """把完整状态数组整包写回云端（油烟机 / 灶具等非热水器用）.

        万和 App 对这些设备还有更短的「控制帧」，但长度与字段随品类不同；
        这个整包接口保留给没有专用控制帧的设备 / 用户自定义数组。
        热水器服务下发时传 ``update_cache=False``：读状态下标与写数组不同，
        不能拿写数组覆盖本地读缓存。
        """
        return await self._async_send_update(status, update_cache=update_cache)

    # -------------------------------------------------------------- 档案驱动控制
    async def async_send_status_http(self, status: list[int]) -> bool:
        """走 App 同款 HTTP 接口下发整包状态.

        ``POST /api/user/sendCtrlCommandToDevice``，form-urlencoded，
        字段只有 ``uuid / token / deviceId / command``，``command`` 是
        Status 数组的逗号串（App 里就是 ``Status.toString()``），没有签名。
        """
        session = getattr(self, "_session", None)
        uuid = session.uuid if session is not None else self._uuid
        token = session.token if session is not None else self._token
        if not uuid or not token or not self._device_id:
            _LOGGER.debug("缺少 uuid / token / deviceId，跳过 HTTP 控制")
            return False
        try:
            numbers = [int(value) for value in status]
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("状态数组里有非数字，HTTP 控制已忽略：%s", status)
            return False
        if not numbers:
            return False

        session = async_get_clientsession(self.hass)
        payload = {
            "uuid": uuid,
            "token": token,
            "deviceId": self._device_id,
            "command": ",".join(str(value) for value in numbers),
        }
        try:
            async with session.post(
                SEND_CMD_URL,
                data=payload,
                headers={"Accept": "application/json, text/plain, */*"},
                timeout=_CTRL_HTTP_TIMEOUT,
            ) as response:
                text = await response.text()
                http_status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            _LOGGER.debug("HTTP 控制请求失败：%s", err)
            return False

        if http_status != 200:
            _LOGGER.warning("HTTP 控制返回 %s：%s", http_status, text[:120])
            return False
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            code = data.get("Code")
            if not _code_ok(code):
                _LOGGER.warning(
                    "HTTP 控制被拒绝：%s",
                    data.get("Message") or data.get("Msg") or code,
                )
                return False
        return True

    async def _async_send_status_http_compat(self, status: list[int]) -> bool:
        """HTTP 控制兼容层：19 项失败时回退旧版 12 项，照顾老机型."""
        if await self.async_send_status_http(status):
            return True
        if len(status) > 12:
            _LOGGER.info("19 项 HTTP 控制失败，回退旧版 12 项再试一次")
            return await self.async_send_status_http(status[:12])
        return False

    async def async_write_profile(self, profile, field, value: int) -> bool:
        """按档案改一位并整包下发（HTTP 优先，失败回退 websocket）.

        ``field`` 是档案里的 ``ProfileField``：烟机走整帧组装（先校验照明 /
        模式 / 风速 / 延时再发），其它品类按 ``write_map`` 重排整包。
        下发成功后把这一位同步进本地回读并 ``_dispatch_state()``，
        让同一台设备的其它实体（传感器 / 其它开关）一起刷新，而不是只
        刷新被操作的那一个实体。
        """
        if not self._read_status:
            _LOGGER.warning("还没收到设备状态，档案控制已忽略；等一次状态推送后重试")
            return False
        key = str(getattr(field, "key", "") or "")
        try:
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return False

        # 烟机：10 项整帧，任一字段缺失 / 非法就拒绝整帧
        if getattr(profile, "command", "") == "range_hood":
            return await self.async_set_range_hood(profile, **{key: value})

        status = profile.build_write(self._read_status)
        if not status:
            _LOGGER.warning(
                "档案 %s 的回读缺项或越界，拒绝下发（不补齐 0）",
                getattr(profile, "id", ""),
            )
            return False
        index = getattr(field, "write", None)
        if index is None:
            _LOGGER.warning("档案 %s 的字段 %s 没有写下标，已忽略", profile.id, key)
            return False
        if index < 0 or index >= len(status):
            _LOGGER.warning(
                "档案 %s 的写下标 %s 超出写数组长度 %s，已忽略",
                profile.id,
                index,
                len(status),
            )
            return False

        # 关机必须发全 0 完整状态数组的品类（烟机实测短帧关机码不生效）
        if (
            key == "power"
            and getattr(profile, "power_off_full_zero", False)
            and value == int(getattr(field, "off_value", 0))
        ):
            ok = await self._async_send_update(
                [0] * len(self._read_status), update_cache=False
            )
            if ok:
                self._mirror_read_status(getattr(field, "read", None), value)
                self._dispatch_state()
            return ok

        status[index] = value
        if await self.async_send_status_http(status):
            _LOGGER.info(
                "已通过 HTTP 下发档案 %s：写 %s = %s（共 %s 项）",
                profile.id,
                index,
                value,
                len(status),
            )
        else:
            _LOGGER.debug("HTTP 控制未成功，回退 websocket 整包下发")
            # HTTP 已经试过一次，websocket 失败时不要再走一遍 HTTP，
            # 避免同一个失败请求重复打两轮拖慢实体动作。
            ok = await self._async_send_update(
                status, update_cache=False, http_fallback=False
            )
            if not ok:
                return False
            _LOGGER.info(
                "已通过 websocket 下发档案 %s：写 %s = %s（共 %s 项）",
                profile.id,
                index,
                value,
                len(status),
            )
        # 乐观回填 + 广播：档案实体、档案传感器、云端状态传感器一起刷新
        self._mirror_read_status(getattr(field, "read", None), value)
        self._dispatch_state()
        return True

    # -------------------------------------------------------------- 烟机控制帧
    def _mirror_read_status(self, index: int | None, value: int) -> None:
        """把刚下发的一位同步进本地回读数组（越界 / 非法直接跳过）."""
        if self._read_status is None or index is None:
            return
        try:
            index = int(index)
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return
        if index < 0 or index >= len(self._read_status):
            return
        self._read_status[index] = value

    @staticmethod
    def _range_hood_required_fields() -> tuple[str, ...]:
        """烟机整帧必须齐全的字段（缺一项就拒绝整帧）."""
        return ("power", "light", "delay", "mode", "speed")

    def range_hood_command(self, profile=None, **changes: int) -> list[int]:
        """按档案 + 当前回读值组烟机控制帧；任一项缺失 / 非法就返回空数组.

        万和 App 的 10 项烟机写数组（模块 465 / 492，回读 1,2,3,4,5,6,8,10,11,15|18）：
        ``[0]=电源 0 关 1 开``、``[1]=延时关机``、``[2]/[3]=联动位``、
        ``[4]=模式``、``[5]=风速 1~6``、``[6]=照明``。

        以前回读缺失时会把模式默认成 1、风速默认成 2，于是只切照明也会
        顺手改风速；现在任何一项读不出来或不在允许范围内都直接拒绝整帧，
        由上层报错，让用户等状态推送后再试。
        """
        read = self._read_status or []
        if profile is None or not read:
            _LOGGER.warning("烟机缺少设备档案或还没收到状态，整帧已拒绝")
            return []
        if getattr(profile, "command", "") != "range_hood":
            _LOGGER.warning("档案 %s 不是烟机档案，整帧已拒绝", getattr(profile, "id", ""))
            return []
        if not getattr(profile, "verified", False):
            _LOGGER.warning(
                "档案 %s 尚未实机验证，烟机整帧已拒绝", getattr(profile, "id", "")
            )
            return []

        # 从关机态开机：关机时设备常把模式 / 风速回读成 0，严格校验会把
        # 开机帧直接卡死。只在这种情况下用档案 on_defaults 的安全值兜底，
        # 其它操作（开灯、调风速、延时）仍然要求所有字段合法，避免串改。
        defaults: dict[str, int] = {}
        if (
            _status_int(changes.get("power")) == 1
            and not self._range_hood_power_on(profile)
        ):
            defaults = {
                key: int(value)
                for key, value in getattr(profile, "on_defaults", {}).items()
                if key in self._range_hood_required_fields()
            }

        # 先按 write_map 组帧：照明 / 模式 / 风速 / 延时的回读值越界会在这里被拒
        frame = profile.build_write(read, skip_valid_keys=defaults)
        if not frame:
            _LOGGER.warning("烟机回读缺项或字段非法，整帧已拒绝（不补默认值）")
            return []

        values: dict[str, int] = {}
        for key in self._range_hood_required_fields():
            field = profile.field_by_key(key)
            if field is None or field.read is None:
                _LOGGER.warning("烟机档案 %s 缺字段 %s，整帧已拒绝", profile.id, key)
                return []
            number = _status_int(
                read[field.read] if 0 <= field.read < len(read) else None
            )
            if number is None:
                if key in defaults:
                    values[key] = defaults[key]
                    continue
                _LOGGER.warning("烟机字段 %s 回读缺失，整帧已拒绝", key)
                return []
            if field.valid_values and number not in field.valid_values:
                if key in defaults:
                    values[key] = defaults[key]
                    continue
                _LOGGER.warning(
                    "烟机字段 %s 回读值 %s 不在允许值 %s 内，整帧已拒绝",
                    key,
                    number,
                    field.valid_values,
                )
                return []
            values[key] = number

        for key, raw_value in changes.items():
            if key not in values:
                _LOGGER.warning("烟机控制字段 %s 不在档案里，整帧已拒绝", key)
                return []
            number = _status_int(raw_value)
            field = profile.field_by_key(key)
            if number is None:
                _LOGGER.warning("烟机控制字段 %s 不是整数：%s，整帧已拒绝", key, raw_value)
                return []
            if field is None or field.write is None:
                # 只读字段（例如默认档案里模式码不明确）不允许从外部改
                _LOGGER.warning("烟机字段 %s 在档案里是只读的，整帧已拒绝", key)
                return []
            if field.valid_values and number not in field.valid_values:
                _LOGGER.warning(
                    "烟机控制字段 %s 的值 %s 不在允许值 %s 内，整帧已拒绝",
                    key,
                    number,
                    field.valid_values,
                )
                return []
            values[key] = number

        # 电源：回读允许 0 开 / 1 关 / 2 待机；用户主动改电源时只接受 0 / 1，
        # 待机码 2 只能原样带回，不能由外部写进去（避免把烟机打到待机）。
        if values["power"] not in (0, 1, 2):
            _LOGGER.warning(
                "烟机电源回读值 %s 不合法（只支持 0 / 1 / 2），整帧已拒绝",
                values["power"],
            )
            return []
        if "power" in changes and values["power"] not in (0, 1):
            _LOGGER.warning(
                "烟机电源控制值 %s 不合法（只支持 0 / 1），整帧已拒绝",
                values["power"],
            )
            return []

        for key, number in values.items():
            field = profile.field_by_key(key)
            if field is None or field.write is None:
                continue
            frame[field.write] = number
        return frame

    async def async_set_range_hood(self, profile=None, **changes: int) -> bool:
        """下发烟机控制帧：先整帧校验，再按「开机改一位 / 关机发全 0」下发."""
        if profile is None or not getattr(profile, "verified", False):
            _LOGGER.warning("烟机档案未实机验证，控制指令已拒绝")
            return False
        if not self._read_status:
            _LOGGER.warning("还没收到烟机状态，控制指令已忽略；等一次状态推送后重试")
            return False

        if "power" in changes:
            power_value = _status_int(changes["power"])
            if power_value is None:
                _LOGGER.warning("烟机电源字段不是整数：%s，已忽略", changes["power"])
                return False
            if power_value == 0:
                # 实测：关机必须发全 0 完整状态数组，10 项短帧的关机码不生效。
                # 这里保持实测可用的长度；开机帧按 App 的 10 项写数组下发。
                ok = await self._async_send_update(
                    [0] * len(self._read_status), update_cache=False
                )
                if ok:
                    self._mirror_read_status(
                        getattr(profile.field_by_key("power"), "read", None), 0
                    )
                    self._dispatch_state()
                    _LOGGER.info("烟机已关机（全 0 状态数组）")
                return ok
        elif not self._range_hood_power_on(profile):
            # 没有显式带电源字段：只有烟机已经开机才允许改其它功能
            _LOGGER.warning("烟机已关闭，请先打开电源再操作其它功能")
            return False

        command = self.range_hood_command(profile, **changes)
        if not command:
            return False
        ok = await self._async_send_update(command, update_cache=False)
        if ok:
            # 整帧下发后把所有档案字段按写数组回填到回读数组，
            # 包括开机兜底的风速 / 模式，保证同一台设备的其它实体一起刷新。
            for field in getattr(profile, "fields", ()):
                if field.write is None or field.read is None:
                    continue
                if field.write >= len(command):
                    continue
                self._mirror_read_status(field.read, command[field.write])
            self._dispatch_state()
            _LOGGER.info("烟机指令已下发：%s", changes)
        return ok

    def _range_hood_power_on(self, profile=None) -> bool:
        """按档案电源位判断烟机是否开机."""
        read = self._read_status or []
        if profile is None:
            return False
        field = profile.field_by_key("power")
        if field is None or field.read is None or field.read >= len(read):
            return False
        value = _status_int(read[field.read])
        return value is not None and value == field.on_value

    async def async_set_status_index(
        self, index: int, value: int, *, update_cache: bool = True
    ) -> bool:
        """改状态数组里的一个下标并整包下发（非热水器通用控制）."""
        if not self._read_status:
            _LOGGER.warning("还没收到设备状态，无法按原数组下发；等一次状态推送后重试")
            return False
        try:
            index = int(index)
            value = int(value)
        except (TypeError, ValueError, OverflowError):
            return False
        if index < 0 or index > 63:
            _LOGGER.warning("状态下标 %s 超出范围（0~63），已忽略", index)
            return False
        status = list(self._read_status)
        while len(status) <= index:
            status.append(0)
        status[index] = value
        return await self.async_write_status(status, update_cache=update_cache)


# ---------------------------------------------------------------- 账号级会话


class VanwardAccountSession:
    """一个万和账号只保持一条云端连接，多台设备共用登录态.

    万和云端同一账号只允许一个 ws 在线：以前每条配置条目各连一条，
    第二条登录会把第一条踢掉，两条连接互相重连，界面就「在线 / 离线」
    反复跳。现在所有条目按账号（手机号）挂在同一个会话上：

    * 只有会话持有 websocket / token / 重连循环；
    * 登录响应的 ``Devices[]`` 广播给每个条目，由各自的客户端只挑自己的设备；
    * 控制指令也由条目组好帧，交给会话统一发出去。
    """

    def __init__(self, hass: HomeAssistant, key: str, data: dict[str, Any]) -> None:
        """Initialize the shared session."""
        self.hass = hass
        self.key = key
        self._mobile = str(data.get(CONF_MOBILE) or "")
        self._password = str(data.get(CONF_ACCOUNT_PASSWORD) or "")
        self._uuid = str(data.get(CONF_UUID) or "")
        self._token = str(data.get(CONF_TOKEN) or "")
        self._domain = _normalize_domain(data.get(CONF_WS_DOMAIN))

        self._members: dict[str, VanwardWSClient] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task | None = None
        self._send_lock = asyncio.Lock()
        self._stop = True
        self._login_ok = False
        self._last_ok = 0.0
        self._fail_count = 0
        self._retry_delay = 10
        # 账号密码登录连续失败计数：到 AUTH_MAX_RETRIES 次就停连、提示重新配置
        self._auth_fail_count = 0
        self._auth_notified = False
        # 服务端可能把设备分批放在多个登录帧里，全部缓存并回放给后加入的条目
        self._login_frames: list[bytes] = []
        self._devices: list[dict[str, Any]] = []

    # -------------------------------------------------------------- 基本信息

    @property
    def uuid(self) -> str:
        """当前账号的 uuid（token 刷新后会变）."""
        return self._uuid

    @property
    def token(self) -> str:
        """当前账号的 token（由会话统一刷新）."""
        return self._token

    @property
    def password(self) -> str:
        """账号密码（配置流程给新条目补齐凭据，避免只剩 token）."""
        return self._password

    @property
    def domain(self) -> str:
        """当前 ws 域名（token 刷新时可能更新）."""
        return self._domain

    @property
    def devices(self) -> list[dict[str, Any]]:
        """最近一次登录响应里的全部设备（配置流程直接复用，不再重复登录）."""
        return [dict(device) for device in self._devices]

    @property
    def connected(self) -> bool:
        """ws 是否已连上."""
        return self._ws is not None and not self._ws.closed

    @property
    def available(self) -> bool:
        """连接且登录成功，或刚断线仍在宽限期内."""
        if self.connected and self._login_ok:
            return True
        if not self._last_ok:
            return False
        return time.monotonic() - self._last_ok < OFFLINE_GRACE_SECONDS

    # -------------------------------------------------------------- 成员管理

    def register(self, client: VanwardWSClient) -> None:
        """把一条配置条目挂到本账号；已有登录帧就立即回放给它."""
        member_key = client._entry_id or client._device_id
        self._members[member_key] = client
        client._session = self
        # 先注册的条目可能没存账号密码，后来者补上，保证断线后还能重新登录
        if client._password:
            self._password = client._password
        if client._mobile:
            self._mobile = client._mobile
        if not self._uuid and client._uuid:
            self._uuid = client._uuid
        if self._login_frames:
            # 新条目晚于连接建立时，用缓存的登录帧补齐型号 / 在线 / 状态
            for frame in list(self._login_frames):
                client._handle_frame(frame)
        if not self.connected:
            # 会话当前断线：回放的是旧状态，按宽限期到点后标离线
            client._schedule_offline()
        client._notify_connection()

    def unregister(self, client: VanwardWSClient) -> None:
        """条目卸载时摘掉；最后一条摘掉后才断开连接."""
        member_key = client._entry_id or client._device_id
        if self._members.get(member_key) is client:
            self._members.pop(member_key, None)
        if getattr(client, "_session", None) is self:
            client._session = None

    def _notify_connections(self) -> None:
        """连接变化时让每个条目的实体重算 available."""
        for client in list(self._members.values()):
            client._notify_connection()

    # -------------------------------------------------------------- 生命周期

    async def async_start(self) -> None:
        """启动唯一的后台连接任务."""
        if self._task is not None and not self._task.done():
            return
        self._stop = False
        creator = getattr(self.hass, "async_create_background_task", None)
        if creator is not None:
            self._task = creator(self._async_run(), "vanward account websocket")
        else:  # 老版本 HA
            self._task = self.hass.async_create_task(self._async_run())

    async def async_stop_if_empty(self) -> None:
        """没有条目再用这个账号时才停止."""
        if self._members:
            return
        await self.async_stop()

    async def async_stop(self) -> None:
        """停止连接并从账号表里摘掉."""
        # 先从账号表摘除，再等 task 退出：否则重载 / 快速重建时，
        # 新 setup 可能拿到一个正在停止中的旧会话并复用它。
        store = getattr(self.hass, "data", {}).get(ACCOUNT_SESSIONS_KEY, {})
        if store.get(self.key) is self:
            store.pop(self.key, None)
        self._stop = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._async_close()

    async def _async_close(self) -> None:
        """关掉当前 ws."""
        # 连接一关就不再处于已登录状态，避免重连前实体仍显示「云端可用」。
        self._login_ok = False
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 - 关闭失败无影响
                pass

    async def _async_run(self) -> None:
        """自动重连主循环（整个账号只有这一条）."""
        while not self._stop:
            try:
                await self._async_session()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - 任何异常都只影响本次连接
                self._fail_count += 1
                if self._fail_count >= 3:
                    _LOGGER.warning("万和云账号连接中断（连续第 %s 次）：%s", self._fail_count, err)
                else:
                    _LOGGER.debug("万和云账号连接中断：%s", err)
            if self._stop:
                break
            _LOGGER.info(
                "%s 秒后重连万和云（账号 %s）",
                self._retry_delay,
                mask_mobile(self._mobile) or self._uuid,
            )
            await asyncio.sleep(self._retry_delay)
            self._retry_delay = min(self._retry_delay * 2, 300)

    async def _async_refresh_token(self) -> None:
        """重连前刷新 token（旧 token 在 ws 建立后即失效）."""
        if self._uuid and self._token:
            try:
                refreshed = await async_auto_login(self.hass, self._uuid, self._token)
            except VanwardError as err:
                # 自动刷新失败（token 过期 / 服务端拒绝 / 网络异常）时，
                # 下面还有账号密码兜底，不能直接拿旧 token 反复重连。
                _LOGGER.debug("自动刷新 token 失败，尝试账号密码：%s", err)
            else:
                if refreshed.get(CONF_TOKEN):
                    self._token = refreshed[CONF_TOKEN]
                    self._uuid = refreshed.get(CONF_UUID, self._uuid)
                    self._domain = _normalize_domain(
                        refreshed.get(CONF_WS_DOMAIN, self._domain)
                    )
                    return
        if self._mobile and self._password:
            login = await async_login(self.hass, self._mobile, self._password)
            self._uuid = login[CONF_UUID]
            self._token = login[CONF_TOKEN]
            self._domain = _normalize_domain(
                login.get(CONF_WS_DOMAIN, self._domain)
            )

    async def _async_session(self) -> None:
        """刷新 token -> 连接 -> 登录 -> 持续收包，并把帧广播给各条目."""
        try:
            await self._async_refresh_token()
        except VanwardAuthError as err:
            # 账号密码本身失效（改密 / 被风控）：不能每 5 分钟无限重试，
            # 连续 3 次就停连并提示用户重新配置（reauth）
            self._auth_fail_count += 1
            _LOGGER.warning(
                "万和账号 %s 登录失败（连续第 %s 次 / 共 %s 次会暂停）：%s",
                mask_mobile(self._mobile) or self.key,
                self._auth_fail_count,
                AUTH_MAX_RETRIES,
                err,
            )
            if self._auth_fail_count >= AUTH_MAX_RETRIES:
                # 先停连，再发通知 / 拉起 reauth：通知或 reauth 里任何异常
                # 都不能让重连循环继续拿错误密码每 5 分钟重试一次。
                self._stop = True
                await self._async_notify_auth_failure(err)
            raise
        except VanwardError as err:
            _LOGGER.debug("刷新 token 失败，直接用现有 token 连接：%s", err)

        # 先清掉上一次的登录成功标记：TCP 连上但登录响应还没回来时，
        # 不能让实体拿旧标记误判为「已登录」。
        self._login_ok = False
        ws = await _async_ws_connect(self.hass, self._domain)
        self._ws = ws
        # 每次新连接重新积累登录帧，避免回放上一次连接的过期状态
        self._login_frames = []
        self._devices = []
        self._notify_connections()
        heartbeat: asyncio.Task | None = None
        try:
            async with self._send_lock:
                await ws.send_bytes(
                    pack_frame(OP_LOGIN, {"Id": self._uuid, "Token": self._token})
                )
            heartbeat = self.hass.async_create_task(self._async_heartbeat(ws))
            async for message in ws:
                raw = frame_bytes(message)
                if raw is not None:
                    self._handle_frame(raw)
                elif message.type == aiohttp.WSMsgType.TEXT:
                    _LOGGER.error(
                        "万和云返回文本错误：%s（断开后刷新 token 重连）",
                        str(getattr(message, "data", ""))[:200],
                    )
                    await self._async_close()
                    break
                elif message.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
            await self._async_close()
            # 不立刻置离线：各条目按宽限期自己延迟判定
            for client in list(self._members.values()):
                client._schedule_offline()
            self._notify_connections()

    async def _async_notify_auth_failure(self, err: Exception) -> None:
        """连续登录失败：发持久通知 + 拉起 reauth，等用户重新配置."""
        if self._auth_notified:
            return
        self._auth_notified = True
        mobile = mask_mobile(self._mobile) or self.key
        title = "万和账号需要重新登录"
        message = (
            f"万和账号 {mobile} 连续 {self._auth_fail_count} 次登录失败。\n\n"
            f"最后一次错误：{err}\n\n"
            "请在「设置 → 设备与服务 → 万和智能」里点击「重新配置」重新输入账号密码，"
            "或重载该集成。重新登录前云端连接已暂停，设备显示为不可用。"
        )
        try:
            from homeassistant.components import persistent_notification

            persistent_notification.async_create(
                self.hass,
                message,
                title=title,
                notification_id=f"vanward_auth_{self.key}",
            )
        except Exception:  # noqa: BLE001 - 通知失败不影响停连
            _LOGGER.debug("创建万和登录失败通知失败", exc_info=True)
        _LOGGER.error("%s：%s", title, message.replace("\n", " "))
        # 立即把该账号下的设备置为离线，避免停连后实体还停留在“可用”外观
        for client in list(self._members.values()):
            try:
                client._force_offline()
            except Exception:  # noqa: BLE001 - 置灰失败不影响通知与 reauth
                _LOGGER.debug("标记万和设备离线失败", exc_info=True)
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if str(entry.data.get(CONF_MOBILE) or "") != self._mobile:
                continue
            starter = getattr(entry, "async_start_reauth", None)
            if starter is None:
                continue
            try:
                # async_start_reauth 是同步回调，返回 None；不能再塞进
                # async_create_task，否则 TypeError 会打断后面的停连逻辑。
                starter(self.hass)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("启动万和 reauth 失败", exc_info=True)
            return

    def _reset_auth_failure(self) -> None:
        """登录成功后清零失败计数，并清掉之前的失败通知."""
        if self._auth_notified:
            try:
                from homeassistant.components import persistent_notification

                persistent_notification.async_dismiss(
                    self.hass, f"vanward_auth_{self.key}"
                )
            except Exception:  # noqa: BLE001
                pass
        self._auth_fail_count = 0
        self._auth_notified = False

    async def _async_heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """定时发心跳，断了自己退出让主循环重连."""
        try:
            while not ws.closed:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                if ws.closed:
                    return
                async with self._send_lock:
                    await ws.send_bytes(pack_frame(OP_HEARTBEAT))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - 心跳失败即触发重连
            _LOGGER.debug("账号心跳发送失败：%s", err)
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    # -------------------------------------------------------------- 收包 / 发送

    def _handle_frame(self, raw: bytes) -> None:
        """账号级收包：解析登录响应，然后把原帧广播给每个条目."""
        opcode, payload, text = unpack_frame(raw)
        if opcode == OP_LOGIN:
            if isinstance(payload, dict) and not _code_ok(payload.get("Code")):
                message = str(
                    payload.get("Message") or payload.get("message") or payload.get("Code")
                )
                _LOGGER.error("万和云登录被拒绝：%s（刷新 token 后重连）", message)
                self.hass.async_create_task(self._async_close())
                return
            if text and not payload:
                _LOGGER.error("万和云登录被拒绝：%s（刷新 token 后重连）", text)
                self.hass.async_create_task(self._async_close())
                return
            if not isinstance(payload, dict) or not payload:
                _LOGGER.error("万和云登录响应为空二进制帧，不视为登录成功（断开重连）")
                self.hass.async_create_task(self._async_close())
                return
            self._login_ok = True
            self._last_ok = time.monotonic()
            self._retry_delay = 10
            self._fail_count = 0
            self._reset_auth_failure()
            first_frame = not self._login_frames
            self._login_frames.append(raw)
            # 设备多时首批帧不能丢，后加入的条目要能回放到自己的最新状态
            if len(self._login_frames) > 100:
                self._login_frames.pop(0)
            known = {
                str(device.get(CONF_DEVICE_ID) or ""): device
                for device in self._devices
            }
            for item in _device_items(payload):
                device = normalize_device(item)
                if device.get(CONF_DEVICE_ID):
                    known[device[CONF_DEVICE_ID]] = device
            self._devices = list(known.values())
            if first_frame:
                _LOGGER.info(
                    "万和云账号已登录：%s 台设备（一次登录，多设备共用）",
                    len(self._devices),
                )
            else:
                _LOGGER.debug(
                    "万和云登录响应续帧：累计 %s 台设备", len(self._devices)
                )
        if opcode in (OP_LOGIN, OP_STATUS_REPORT, OP_DEVICE_HEARTBEAT):
            self._last_ok = time.monotonic()

        for client in list(self._members.values()):
            # 单台设备解析异常不能冒泡终止整条账号连接，否则同账号下
            # 其他设备会一起掉线。
            try:
                client._handle_frame(raw)
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "设备 %s 处理云端帧失败（已跳过，连接继续）",
                    getattr(client, "_device_id", "?"),
                )

    async def async_send_payload(self, payload: dict[str, Any]) -> bool:
        """用账号连接发一帧 0x04."""
        ws = self._ws
        if ws is None or ws.closed:
            _LOGGER.warning("万和云未连接，指令已忽略")
            return False
        if not self._login_ok:
            _LOGGER.warning("万和云尚未登录成功，指令已忽略")
            return False
        async with self._send_lock:
            try:
                await ws.send_bytes(pack_frame(OP_UPDATE, payload))
            except Exception as err:  # noqa: BLE001 - 发送失败等重连
                _LOGGER.error("写设备状态失败：%s", err)
                return False
        return True

    async def async_wait_devices(self, timeout: float = 10.0) -> list[dict[str, Any]]:
        """等第一次登录响应里的设备列表（配置流程复用账号时用）."""
        deadline = time.monotonic() + timeout
        while not self._devices and not self._stop and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        return self.devices


def async_get_account_session(
    hass: HomeAssistant, data: dict[str, Any]
) -> VanwardAccountSession:
    """按账号取（或创建）唯一的会话；同一手机号永远只有一条 ws."""
    key = str(
        data.get(CONF_MOBILE)
        or data.get(CONF_UUID)
        or data.get(CONF_DEVICE_ID)
        or "default"
    ).strip()
    store = hass.data.setdefault(ACCOUNT_SESSIONS_KEY, {})
    session = store.get(key)
    if session is None:
        session = VanwardAccountSession(hass, key, data)
        store[key] = session
    return session


def async_find_account_session(
    hass: HomeAssistant, mobile: str = "", uuid: str = ""
) -> VanwardAccountSession | None:
    """配置流程里找已存在的账号会话，避免再登录一次."""
    store = getattr(hass, "data", {}).get(ACCOUNT_SESSIONS_KEY, {})
    if mobile:
        session = store.get(mobile)
        if session is not None:
            return session
    if uuid:
        for session in store.values():
            if session.uuid == uuid:
                return session
    # 既不按手机号也不按 uuid 命中时，不能随便拿「任意一个账号会话」：
    # 那样会把别的账号的设备列表复用到当前条目。
    return None