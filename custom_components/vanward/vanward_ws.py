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
    CONF_SERIES,
    CONF_SW_VERSION,
    CONF_TOKEN,
    CONF_UUID,
    CONF_WS_DOMAIN,
    HEARTBEAT_INTERVAL,
    LOGIN_URL,
    OP_DEVICE_HEARTBEAT,
    OP_HEARTBEAT,
    OP_LOGIN,
    OP_STATUS_REPORT,
    OP_UPDATE,
    WS_DEFAULT_DOMAIN,
    WS_PATH,
    WS_PORT,
)
from .mqtt_client import signal_connection_update, signal_state_update

_LOGGER = logging.getLogger(__name__)

_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)
_LOGIN_TIMEOUT = 20
_HEADER = struct.Struct(">Bi")

# 读状态下标（服务器返回的 Status[36]），来自社区逆向
_READ_POWER = 1
_READ_MODE = 2
_READ_UNKNOWN_4 = 4
_READ_SET_TEMP = 6
_READ_FLAGS = 8
_READ_REAL_WATER = 11
_READ_TOTAL_WATER = 14
_READ_TOTAL_GAS = 15
_READ_REAL_GAS = 17
_READ_CRUISE = 18
_READ_CRUISE_TEMP = 19
_READ_UNKNOWN_20 = 20
_READ_UNKNOWN_21 = 21
_READ_UNKNOWN_25 = 25
_READ_RESERVE = 33

# 写状态下标（发出去的 Status[12]）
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
    3: _READ_UNKNOWN_25,
    4: _READ_UNKNOWN_4,
    _WRITE_CRUISE: _READ_CRUISE,
    _WRITE_CRUISE_TEMP: _READ_CRUISE_TEMP,
    7: _READ_UNKNOWN_20,
    8: _READ_UNKNOWN_21,
    _WRITE_RESERVE: _READ_RESERVE,
}

_CRUISE_NAMES = {0: "关闭", 1: "全天候", 2: "点动"}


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
    domain = domains[0] if isinstance(domains, list) and domains else WS_DEFAULT_DOMAIN
    return {
        CONF_UUID: str(user.get("Uuid") or ""),
        CONF_TOKEN: str(user.get("Token") or ""),
        CONF_WS_DOMAIN: str(domain),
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
    if isinstance(domains, list) and domains:
        result[CONF_WS_DOMAIN] = str(domains[0])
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
    return {
        CONF_DEVICE_ID: device_id,
        CONF_ALIAS: alias,
        CONF_MODEL: model,
        CONF_SERIES: series,
        CONF_SW_VERSION: _first_str(device, ("Version", "version", "SWVersion")),
        CONF_DEVICE_TYPE: device_type,
        CONF_DEVICE_IP: device_ip,
        "online": bool(online),
        "status": status if isinstance(status, list) else [],
    }


def _dedupe_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按设备号去重，保留第一次出现的顺序."""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for device in devices:
        device_id = device.get(CONF_DEVICE_ID) or ""
        if device_id:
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
    还要再等 2 秒静默期，把后续帧一起合并。
    """
    ws = await _async_ws_connect(hass, domain or WS_DEFAULT_DOMAIN)
    devices: list[dict[str, Any]] = []
    raw_items: list[dict[str, Any]] = []
    dumped = False
    try:
        await ws.send_bytes(pack_frame(OP_LOGIN, {"Id": uuid, "Token": token}))
        async with asyncio.timeout(_LOGIN_TIMEOUT):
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
                if message.type != aiohttp.WSMsgType.BINARY:
                    continue
                opcode, payload, text = unpack_frame(message.data)
                if opcode != OP_LOGIN:
                    continue
                if not payload:
                    if devices:
                        break
                    raise VanwardConnectionError(
                        f"登录被拒绝：{text or '服务端返回空内容'}"
                    )
                if payload.get("Code") not in (0, None):
                    raise VanwardConnectionError(
                        f"登录被拒绝：{payload.get('Msg') or payload.get('Code')}"
                    )
                items = _extract_device_items(payload)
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
        raise VanwardConnectionError("等待设备列表超时") from err
    finally:
        await ws.close()

    if not raw_items:
        raise VanwardNoDeviceError("账号下没有找到设备")

    usable = [device for device in devices if device.get(CONF_DEVICE_ID)]
    missing = len(devices) - len(usable)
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
        self._domain = str(data.get(CONF_WS_DOMAIN) or WS_DEFAULT_DOMAIN)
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
        """ws 是否已连上."""
        return self._ws is not None and not self._ws.closed

    @property
    def online(self) -> bool:
        """设备是否在线（最近一次登录响应里的 isOnline）."""
        return self._online

    async def async_start(self) -> None:
        """启动后台连接任务."""
        if self._task is not None:
            return
        self._stop = False
        creator = getattr(self.hass, "async_create_background_task", None)
        if creator is not None:
            self._task = creator(self._async_run(), "vanward websocket")
        else:  # 老版本 HA
            self._task = self.hass.async_create_task(self._async_run())

    async def async_stop(self) -> None:
        """停止后台任务并断开连接."""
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
                _LOGGER.warning("万和云连接中断：%s", err)
            if self._stop:
                break
            _LOGGER.info("%s 秒后重连万和云", self._retry_delay)
            await asyncio.sleep(self._retry_delay)
            self._retry_delay = min(self._retry_delay * 2, 300)

    async def _async_refresh_token(self) -> None:
        """重连前刷新 token（旧 token 在 ws 建立后即失效）."""
        if self._uuid and self._token:
            refreshed = await async_auto_login(self.hass, self._uuid, self._token)
            if refreshed.get(CONF_TOKEN):
                self._token = refreshed[CONF_TOKEN]
                self._uuid = refreshed.get(CONF_UUID, self._uuid)
                self._domain = refreshed.get(CONF_WS_DOMAIN, self._domain)
                return
        if self._mobile and self._password:
            login = await async_login(self.hass, self._mobile, self._password)
            self._uuid = login[CONF_UUID]
            self._token = login[CONF_TOKEN]
            self._domain = login.get(CONF_WS_DOMAIN, self._domain)

    async def _async_session(self) -> None:
        """完成一次「刷新 token + 连接 + 登录 + 持续收包」."""
        try:
            await self._async_refresh_token()
        except VanwardError as err:
            _LOGGER.debug("刷新 token 失败，直接用现有 token 连接：%s", err)

        ws = await _async_ws_connect(self.hass, self._domain)
        self._ws = ws
        self._notify_connection()
        self._retry_delay = 10
        heartbeat: asyncio.Task | None = None
        try:
            await ws.send_bytes(pack_frame(OP_LOGIN, {"Id": self._uuid, "Token": self._token}))
            heartbeat = self.hass.async_create_task(self._async_heartbeat(ws))
            async for message in ws:
                if message.type == aiohttp.WSMsgType.BINARY:
                    self._handle_frame(message.data)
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
            self._online = False
            self._dispatch_state()
            self._notify_connection()

    async def _async_heartbeat(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """定时发心跳，断了自己退出让主循环重连."""
        try:
            while not ws.closed:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                if ws.closed:
                    return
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
            if isinstance(payload, dict) and payload.get("Code") not in (0, None):
                # 有些服务端版本把 token 失效放在 JSON 的 Code 里，而不是纯文本
                message = str(payload.get("Message") or payload.get("message") or payload.get("Code"))
                _LOGGER.error("万和云登录被拒绝：%s（刷新 token 后重连）", message)
                self.hass.async_create_task(self._async_close())
                return
            for item in _extract_device_items(payload):
                device = normalize_device(item)
                if device[CONF_DEVICE_ID] != self._device_id:
                    continue
                self._online = device["online"]
                self._model = device[CONF_MODEL] or self._model
                self._series = device[CONF_SERIES] or self._series
                if device["status"]:
                    self._apply_read_status(device["status"])
                _LOGGER.info(
                    "万和云已登录：%s（%s %s）%s",
                    device[CONF_ALIAS] or device[CONF_DEVICE_TYPE] or self._device_id,
                    device[CONF_DEVICE_TYPE],
                    self._model,
                    "在线" if self._online else "离线",
                )
                return
            if text and not payload:
                # token 失效等：主动断开，让主循环刷新 token 后重连
                _LOGGER.error("万和云登录被拒绝：%s（刷新 token 后重连）", text)
                self.hass.async_create_task(self._async_close())
                return
            _LOGGER.warning("登录响应里没有找到设备 %s", self._device_id)
        elif opcode == OP_STATUS_REPORT:
            if str(payload.get("Id") or "") != self._device_id:
                return
            status = payload.get("Status")
            if isinstance(status, list) and status:
                self._online = True
                self._apply_read_status(status)
        elif opcode == OP_DEVICE_HEARTBEAT:
            if str(payload.get("Id") or "") != self._device_id:
                return
            self._online = True
            # 设备定时心跳：顺手补发一次缓存状态，
            # 避免实体比首包登录响应晚创建时一直显示旧值
            if self._last_state is not None:
                async_dispatcher_send(self.hass, self._signal, self._last_state)

    def _apply_read_status(self, status: list[int]) -> None:
        """保存读状态 -> 换算写状态 -> 推给实体."""
        try:
            self._read_status = [int(value) for value in status]
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("设备状态里有非数字，整帧已忽略：%s", status[:20])
            return
        self._write_status = self._build_write_status(self._read_status)
        self._dispatch_state()

    def _build_write_status(self, read: list[int]) -> list[int]:
        """读状态（36 项）按社区逆向往写状态（12 项）.""" 

        def idx(index: int) -> int:
            return int(read[index]) if index < len(read) else 0

        return [
            idx(_READ_POWER),
            idx(_READ_MODE),
            idx(_READ_SET_TEMP),
            idx(_READ_UNKNOWN_25),
            idx(_READ_UNKNOWN_4),
            idx(_READ_CRUISE),
            idx(_READ_CRUISE_TEMP),
            idx(_READ_UNKNOWN_20),
            idx(_READ_UNKNOWN_21),
            0,  # 触发一次零冷水巡航，1 为触发
            0,  # 固定为 0
            idx(_READ_RESERVE),
        ]

    def _dispatch_state(self) -> None:
        """把状态换算成实体用的字典，通过 dispatcher 发给各平台."""
        if self._read_status is None:
            return
        state = self.parse_state(self._read_status, online=self._online)
        self._last_state = state
        async_dispatcher_send(self.hass, self._signal, state)

    @staticmethod
    def parse_state(read: list[int], online: bool = True) -> dict[str, Any]:
        """读状态 -> 实体状态字典（键名与 UDP 通道一致）."""

        def idx(index: int) -> int:
            return int(read[index]) if index < len(read) else 0

        cruise = idx(_READ_CRUISE)
        cruise_name = _CRUISE_NAMES.get(cruise & 0x0F, f"未知模式({cruise})")
        if cruise & 0x20:
            cruise_name = f"水增压 {cruise_name}"

        return {
            "switch": "打开" if idx(_READ_POWER) else "关闭",
            "power": bool(idx(_READ_POWER)),
            "set_temp": idx(_READ_SET_TEMP),
            "cruise_mode": cruise_name,
            "real_time_water": round(idx(_READ_REAL_WATER) / 10, 2),
            "real_time_gas": round(idx(_READ_REAL_GAS) / 10, 3),
            "total_water": round(idx(_READ_TOTAL_WATER) / 10, 2),
            "total_gas": round(idx(_READ_TOTAL_GAS) / 10, 3),
            "flags": idx(_READ_FLAGS),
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
        return await self._async_write(_WRITE_TEMP, int(temperature))

    async def async_set_cruise_mode(self, mode: int, boost: bool | None = None) -> bool:
        """设置零冷水巡航模式：0 关闭 / 1 全天候 / 2 点动，bit5 为水增压."""
        if self._write_status is None:
            _LOGGER.warning("还没收到设备状态，巡航模式指令已忽略")
            return False
        current = self._write_status[_WRITE_CRUISE]
        value = (current & 0xF0) | (int(mode) & 0x0F)
        if boost is not None:
            value = value | 0x20 if boost else value & ~0x20
        return await self._async_write(_WRITE_CRUISE, value)

    async def async_trigger_cruise(self) -> bool:
        """触发一次零冷水巡航（热水器完成后自动停止）."""
        return await self._async_write(9, 1)

    async def async_set_bath_mode(self, code: int) -> bool:
        """切换卫浴模式（写状态下标 1）：1 普通 / 3 浴缸 / 17 洗漱 / 24 儿童浴 / 27 冷热浴."""
        if int(code) not in BATH_MODES:
            _LOGGER.warning("未知卫浴模式码 %s，指令已忽略", code)
            return False
        return await self._async_write(1, int(code))

    async def async_set_boost(self, on: bool) -> bool:
        """水增压：巡航位 bit5."""
        current = self._write_status[_WRITE_CRUISE] if self._write_status else 0
        return await self.async_set_cruise_mode(current & 0x0F, boost=on)

    async def async_set_single_cruise(self, on: bool) -> bool:
        """单巡航：云端只支持触发一次，关闭交给固件自己结束."""
        if not on:
            _LOGGER.info("云端通道不支持停止单巡航，已忽略（等固件自己结束）")
            return False
        return await self.async_trigger_cruise()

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
        if ws is None or ws.closed:
            _LOGGER.warning("万和云未连接，指令已忽略")
            return False

        async with self._send_lock:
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
            try:
                await ws.send_bytes(pack_frame(OP_UPDATE, payload))
            except Exception as err:  # noqa: BLE001 - 发送失败等重连
                _LOGGER.error("写设备状态失败：%s", err)
                return False
            # 只有发送成功才改缓存，失败时保持原状态等重试
            self._write_status = new_status
            if (
                mirror is not None
                and self._read_status is not None
                and mirror < len(self._read_status)
            ):
                self._read_status[mirror] = number

        # 触发一次的标记用完就清掉，避免下次改温度又触发一次巡航
        if index == 9:
            self._write_status[9] = 0

        self._dispatch_state()
        _LOGGER.info("已下发状态：字段 %s = %s", index, value)
        return True

    # -------------------------------------------------------------- 非热水器通用控制
    async def _async_send_update(self, values: list[int], *, update_cache: bool) -> bool:
        """下发一组状态值；短控制帧不改本地缓存，等设备 0x22 推送回读."""
        ws = self._ws
        if ws is None or ws.closed:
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

        async with self._send_lock:
            payload = {
                "Status": numbers,
                "Id": self._device_id,
                "MsgId": 1,
                "Timestamp": int(time.time()),
                "Model": self._model,
                "Series": self._series,
            }
            try:
                await ws.send_bytes(pack_frame(OP_UPDATE, payload))
            except Exception as err:  # noqa: BLE001 - 发送失败等重连
                _LOGGER.error("下发状态失败：%s", err)
                return False

        if update_cache:
            self._read_status = list(numbers)
            self._dispatch_state()
        _LOGGER.info("已下发状态：%s 项", len(numbers))
        return True

    async def async_write_status(self, status: list[int]) -> bool:
        """把完整状态数组整包写回云端（油烟机 / 灶具等非热水器用）.

        万和 App 对这些设备还有更短的「控制帧」，但长度与字段随品类不同；
        这个整包接口保留给没有专用控制帧的设备 / 用户自定义数组。
        """
        return await self._async_send_update(status, update_cache=True)

    # -------------------------------------------------------------- 烟机专用控制帧（实测）
    def range_hood_command(self, **changes: int) -> list[int]:
        """按当前回读值组 10 项烟机控制帧.

        实测（CXW-310-L13Q）：[0]=1 开机 / 2 关机，[1]=照明，[4]=模式，
        [5]=风速 1~6，[6]=延时关机；对应回读 Status 的下标 1/2/5/6/8。
        """
        read = self._read_status or []

        def idx(index: int, default: int = 0) -> int:
            if index < len(read):
                try:
                    return int(read[index])
                except (TypeError, ValueError, OverflowError):
                    return default
            return default

        values = {
            "power": 1,
            "light": 1 if idx(2) else 0,
            "mode": idx(5) or 1,
            "speed": idx(6) or 2,
            "delay": 1 if idx(8) else 0,
        }
        values.update({key: int(value) for key, value in changes.items() if value is not None})
        return [
            values["power"],
            values["light"],
            0,
            0,
            values["mode"],
            values["speed"],
            values["delay"],
            0,
            0,
            0,
        ]

    async def async_set_range_hood(self, **changes: int) -> bool:
        """下发烟机控制帧（开机 / 照明 / 模式 / 风速 / 延时）."""
        if self._read_status is None:
            _LOGGER.warning("还没收到烟机状态，控制指令已忽略；等一次状态推送后重试")
            return False
        power_cmd = changes.get("power")
        if power_cmd is None:
            # 没有显式带电源字段：只有烟机已经开机才允许改其它功能
            if not self._range_hood_power_on():
                _LOGGER.warning("烟机已关闭，请先打开电源再操作其它功能")
                return False
        else:
            try:
                requested_power = int(power_cmd)
            except (TypeError, ValueError, OverflowError):
                _LOGGER.warning("烟机电源字段不是整数：%s，已忽略", power_cmd)
                return False
            if requested_power != 1 and not self._range_hood_power_on():
                # 显式要求关机时，已经关机就无需再下发
                _LOGGER.warning("烟机已关闭，关机指令已忽略")
                return False
        return await self._async_send_update(
            self.range_hood_command(**changes), update_cache=False
        )

    def _range_hood_power_on(self) -> bool:
        """回读电源位（Status[1]）."""
        read = self._read_status or []
        if len(read) < 2:
            return False
        try:
            return bool(int(read[1]))
        except (TypeError, ValueError, OverflowError):
            return False

    async def async_set_range_hood_power(self, on: bool) -> bool:
        """烟机开关：开机用短控制帧，关机用全 0 状态（实测关机码单独下发不生效）."""
        if self._read_status is None:
            _LOGGER.warning("还没收到烟机状态，开关指令已忽略；等一次状态推送后重试")
            return False
        if on:
            return await self.async_set_range_hood(power=1)
        return await self.async_write_status([0] * len(self._read_status))

    async def async_set_status_index(self, index: int, value: int) -> bool:
        """改状态数组里的一个下标并整包下发（非热水器通用控制）."""
        if self._read_status is None:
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
        return await self.async_write_status(status)