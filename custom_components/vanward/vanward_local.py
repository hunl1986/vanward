"""万和局域网 UDP 7799 本地客户端（纯本地控制 + 状态广播接收）.

协议来自社区实测逆向（bbs.hassbian.com/thread-33717）：

* 帧结构：``[类型 1B][标志 1B=0x01][令牌 2B 大端][JSON 长度 2B 大端] + JSON``；
* 类型 ``0x00`` 状态查询 / ``0x01`` 写入控制 / ``0x02`` 状态应答 / ``0xC8`` 写入回执；
* 状态长数组 47 项，控制短数组 9 项 ``[0, 开关, 功能位, 设定温度, 0, 0, 卫浴模式, 巡航, 0]``；
* 写入要连发 3 次（间隔约 0.5 秒），且**关机态（idx1=0）的写入会被固件忽略**；
* 报文无来源校验，局域网内任意设备都能查询与控制。

本模块刻意不 import homeassistant，方便脱离 HA 做离线自测；
需要 HA 的地方（dispatcher / executor）都在函数内部延迟导入。
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import struct
import threading
import time
from typing import Any, Final

from .const import (
    BATH_MODES,
    LOCAL_OFFLINE_TIMEOUT,
    LOCAL_POLL_INTERVAL,
    LOCAL_POWER_ON_DELAY,
    LOCAL_SEND_INTERVAL,
    LOCAL_SEND_REPEAT,
    UDP_PORT,
)

_LOGGER = logging.getLogger(__name__)

# 第一次下发前等待状态应答的最长时间（秒）
STATUS_WAIT_TIMEOUT: Final = 2.0

# ---------------------------------------------------------------- 帧结构
FRAME_HEADER: Final = struct.Struct(">BBHH")
FRAME_FLAG: Final = 0x01

FRAME_QUERY: Final = 0x00
FRAME_CONTROL: Final = 0x01
FRAME_STATUS: Final = 0x02
FRAME_ACK: Final = 0xC8
_KNOWN_KINDS: Final = (FRAME_QUERY, FRAME_CONTROL, FRAME_STATUS, FRAME_ACK)

# ---------------------------------------------------------------- 长数组下标（47 项）
IDX_POWER: Final = 1        # 开关机 0/1
IDX_FLAGS: Final = 2        # 功能标志位（bit0 单巡航 0x80 / bit1 点动 0x40 / bit2 水增压 0x20 / bit3 E享 0x10 / bit7 全天候 0x01）
IDX_SET_TEMP: Final = 3     # 设定温度
IDX_RUN: Final = 4          # 运行状态位（1 加热 / 2 通水 / 4 风扇 / 8 防冻 / 16 龙头热水）
IDX_BATH_MODE: Final = 6    # 卫浴模式
IDX_OUTLET_TEMP: Final = 10  # 出水温度
IDX_GAS_STAGE: Final = 11   # 燃烧阶段（中置信度）
IDX_GAS_VALVE: Final = 12   # 燃气比例阀档位（中置信度）
IDX_FLOW: Final = 13        # 实时水流量 ×0.1 L/min
IDX_INLET_TEMP: Final = 14  # 进水温度
IDX_FAN: Final = 15         # 风机转速 RPM
IDX_TOTAL_WATER: Final = 16  # 总耗水量 ×0.1 m³
IDX_TOTAL_GAS: Final = 17   # 总耗气量 ×0.1 m³
IDX_CRUISE_TEMP: Final = 20  # 巡航保温温度
IDX_CRUISE: Final = 34      # 巡航 0 关 / 1 预约 / 2 自学习

# ---------------------------------------------------------------- 短数组下标（9 项）
SHORT_POWER: Final = 1
SHORT_FLAGS: Final = 2
SHORT_TEMP: Final = 3
SHORT_BATH_MODE: Final = 6
SHORT_CRUISE: Final = 7

# 功能位掩码
FLAG_SINGLE_CRUISE: Final = 0x80  # 单巡航
FLAG_JOG: Final = 0x40            # 点动
FLAG_BOOST: Final = 0x20          # 水增压
FLAG_E_CRUISE: Final = 0x10       # E享巡航
FLAG_ALL_DAY: Final = 0x01        # 全天候

_CRUISE_NAMES: Final = {0: "关闭", 1: "预约", 2: "自学习"}
_SET_TEMP_ALLOWED: Final = tuple(range(35, 49)) + (50, 55, 60, 65)


# ---------------------------------------------------------------- 编解码

def encode_frame(kind: int, payload: dict[str, Any], token: int = 0) -> bytes:
    """打包一帧：6 字节头 + UTF-8 JSON."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return FRAME_HEADER.pack(kind & 0xFF, FRAME_FLAG, token & 0xFFFF, len(body)) + body


def decode_frame(raw: bytes) -> tuple[int, int, dict[str, Any]]:
    """解析一帧，返回 (类型, 令牌, 负载).

    兼容两种来源：带 6 字节头的标准帧，以及纯 JSON（部分固件/中间件直发）。
    解析不出来时返回 ``(-1, 0, {})``。
    """
    if not raw:
        return -1, 0, {}

    kind, token = -1, 0
    body = raw
    if len(raw) >= 6:
        head_kind, flag, head_token, length = FRAME_HEADER.unpack(raw[:6])
        if (
            head_kind in _KNOWN_KINDS
            and flag in (0x00, FRAME_FLAG)
            and length > 0
            and 6 + length <= len(raw)
        ):
            kind, token, body = head_kind, head_token, raw[6:6 + length]

    text = body.decode("utf-8", errors="ignore").strip()
    if not text:
        return kind, token, {}
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return kind, token, {}
    try:
        payload = json.loads(text[start:end + 1])
    except ValueError:
        return kind, token, {}
    return kind, token, payload if isinstance(payload, dict) else {}


def status_list(payload: dict[str, Any]) -> list[int]:
    """取出负载里的 Status 数组并统一转成 int 列表（兼容 JSON / 逗号串）."""
    status = payload.get("Status")
    if isinstance(status, (list, tuple)):
        items = status
    elif isinstance(status, str):
        text = status.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except ValueError:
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
    for value in items:
        try:
            result.append(int(float(value)))
        except (TypeError, ValueError, OverflowError):
            result.append(0)
    return result


def _idx(status: list[int], index: int) -> int:
    return int(status[index]) if 0 <= index < len(status) else 0


def describe_flags(flags: int) -> str:
    """功能标志位 -> 中文描述（只列出置位的功能）."""
    names = []
    if flags & FLAG_SINGLE_CRUISE:
        names.append("单巡航")
    if flags & FLAG_E_CRUISE:
        names.append("E享巡航")
    if flags & FLAG_JOG:
        names.append("点动")
    if flags & FLAG_BOOST:
        names.append("水增压")
    if flags & FLAG_ALL_DAY:
        names.append("全天候")
    return " + ".join(names) if names else "关闭"


def parse_status(status: list[int], source: str = "local") -> dict[str, Any]:
    """长数组 -> 实体统一状态字典（云端 / 本地共用同一套键名）."""
    flags = _idx(status, IDX_FLAGS)
    run = _idx(status, IDX_RUN)
    cruise = _idx(status, IDX_CRUISE)
    bath = _idx(status, IDX_BATH_MODE)
    return {
        "switch": "打开" if _idx(status, IDX_POWER) else "关闭",
        "power": bool(_idx(status, IDX_POWER)),
        "set_temp": _idx(status, IDX_SET_TEMP),
        "current_temp": _idx(status, IDX_OUTLET_TEMP),
        "inlet_temp": _idx(status, IDX_INLET_TEMP),
        "real_time_water": round(_idx(status, IDX_FLOW) / 10, 2),
        "real_time_gas": None,
        "total_water": round(_idx(status, IDX_TOTAL_WATER) / 10, 2),
        "total_gas": round(_idx(status, IDX_TOTAL_GAS) / 10, 2),
        "fan_rpm": _idx(status, IDX_FAN),
        "cruise_mode": _CRUISE_NAMES.get(cruise, f"未知({cruise})"),
        "cruise": cruise,
        "bath_mode": BATH_MODES.get(bath, f"未知({bath})"),
        "bath_mode_code": bath,
        "flags": flags,
        "flags_text": describe_flags(flags),
        "heating": bool(run & 0x01),
        "water_flow": bool(run & 0x02),
        "fan_running": bool(run & 0x04),
        "antifreeze": bool(run & 0x08),
        "tap_water": bool(run & 0x10),
        "run_flags": run,
        "raw": list(status),
        "source": source,
        "online": True,
    }


def build_short_status(status: list[int], updates: dict[int, int] | None = None) -> list[int]:
    """长数组 + 需要改的字段 -> 9 元素控制短数组。

    短数组只覆盖控制位（idx0~8），不带任何实时传感值，
    因此不会像"整帧透传长数组"那样触发保护性关机。
    """
    short = [
        0,
        1 if _idx(status, IDX_POWER) else 0,
        _idx(status, IDX_FLAGS),
        _idx(status, IDX_SET_TEMP),
        0,
        0,
        _idx(status, IDX_BATH_MODE),
        _idx(status, IDX_CRUISE),
        0,
    ]
    for index, value in (updates or {}).items():
        if 0 <= index < len(short):
            short[index] = int(value)
    return short


def temperature_allowed(temperature: int) -> bool:
    """设定温度是否在固件接受的档位上（35~48 每 1℃，之后 50/55/60/65）."""
    return int(temperature) in _SET_TEMP_ALLOWED


def broadcast_address(ip: str) -> str:
    """由设备 IP 推同网段广播地址（拿不到时退回 255.255.255.255）."""
    parts = str(ip or "").split(".")
    if len(parts) == 4 and all(part.isdigit() for part in parts):
        return f"{parts[0]}.{parts[1]}.{parts[2]}.255"
    return "255.255.255.255"


# ---------------------------------------------------------------- 发现

def _open_socket(bind_port: int = UDP_PORT) -> socket.socket:
    """打开可收发广播的 UDP socket（端口占用时抛 OSError）.

    常驻客户端与发现都独占端口：多个 socket 共享 7799 会让内核把广播
    分给错误的 socket（多台热水器互相丢包）。端口被占用时调用方
    改绑临时端口，用单播 / 广播查询工作。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("0.0.0.0", bind_port))
    except OSError:
        sock.close()
        raise
    return sock


def _query_frame() -> bytes:
    """状态查询帧（0x00，空状态）."""
    return encode_frame(FRAME_QUERY, {"fId": "", "Status": []}, token=1)


def _remember(found: dict[str, dict[str, Any]], data: bytes, addr: tuple[str, int]) -> None:
    """解析一帧，若是有效设备报文就按 IP 记下来."""
    kind, _token, payload = decode_frame(data)
    status = status_list(payload)
    fid = str(payload.get("fId") or "").strip()
    if not fid and not status:
        return
    # 只带 9 项控制数组、没有 fId 的报文通常是别的客户端下发的回执，
    # 不能当成一台新热水器列出来。
    if not fid and len(status) < IDX_CRUISE + 1:
        return
    found[addr[0]] = {
        "ip": addr[0],
        "fid": fid,
        "status": status,
        "kind": kind,
    }


def probe_device(ip: str, timeout: float = 3.0, port: int = UDP_PORT) -> dict[str, Any]:
    """向指定 IP 发 0x00 查询帧，等状态应帧（不占用 7799，用临时端口）.

    增强点：查询帧重复发 3 次（部分固件首包会丢）、记录应答耗时、
    也接受设备自己的周期广播。返回
    ``{"online": bool, "fid": str, "status": [...], "rtt": ms|None}``。
    """
    result: dict[str, Any] = {"online": False, "fid": "", "status": [], "rtt": None}
    if not ip:
        return result
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        sock.bind(("0.0.0.0", 0))
        sock.settimeout(0.4)
        frame = _query_frame()
        deadline = time.time() + timeout
        next_send = 0.0
        sent_at = 0.0
        while time.time() < deadline:
            now = time.time()
            if now >= next_send:
                try:
                    sock.sendto(frame, (ip, port))
                except OSError:
                    pass
                sent_at = time.time()
                next_send = now + 0.8
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if addr[0] != ip:
                # 探测指定 IP 时，别被局域网里另一台热水器的广播冒充
                continue
            kind, _token, payload = decode_frame(data)
            if not isinstance(payload, dict):
                continue
            status = status_list(payload)
            fid = str(payload.get("fId") or "").strip()
            if fid or len(status) >= IDX_CRUISE + 1:
                result.update(
                    online=True,
                    fid=fid,
                    status=status,
                    kind=kind,
                    rtt=int((time.time() - sent_at) * 1000) if sent_at else None,
                )
                break
    except OSError as err:
        _LOGGER.debug("探测 %s 失败：%s", ip, err)
    finally:
        sock.close()
    return result


def discover_devices(
    ip_hint: str = "", timeout: float = 6.0, port: int = UDP_PORT
) -> list[dict[str, Any]]:
    """主动广播查询 + 被动监听，找出局域网里的热水器.

    比单纯等广播更可靠：向 255.255.255.255 和 ``ip_hint`` 每隔约 1.2 秒发一次
    0x00 查询（设备会直接应答，不用等它自己广播），同时收所有 7799 报文。
    端口被占用（已有一台设备在用本地通道）时改绑临时端口，继续用广播 / 单播
    查询，设备会把应答发回源端口，因此仍能发现其它热水器。
    阻塞函数，调用方放进 executor 里跑。
    """
    found: dict[str, dict[str, Any]] = {}
    targets = ["255.255.255.255"]
    if ip_hint:
        targets.append(ip_hint)

    sock: socket.socket | None = None
    try:
        # 发现也尽量独占 7799 收广播；端口已被常驻客户端占用时，
        # 改绑临时端口继续广播查询——设备会把应答发回源端口，
        # 这样不会去抢运行中客户端的广播包，也仍然能发现其它热水器。
        sock = _open_socket(port)
    except OSError:
        try:
            sock = _open_socket(0)
            _LOGGER.info("UDP %s 已被占用，本次发现改用临时端口广播查询", port)
        except OSError as err:
            _LOGGER.warning("监听 UDP %s 失败（可能已被占用）：%s", port, err)

    if sock is not None:
        try:
            sock.settimeout(0.4)
            deadline = time.time() + timeout
            next_send = 0.0
            while time.time() < deadline:
                now = time.time()
                if now >= next_send:
                    for target in targets:
                        try:
                            sock.sendto(_query_frame(), (target, port))
                        except OSError:
                            pass
                    next_send = now + 1.2
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                _remember(found, data, addr)
        finally:
            sock.close()

    # 端口被占用、或者指定的 IP 还没出现：再用临时端口探一次这个 IP。
    # found 以 IP 为键，不能直接 ``ip_hint not in found``，否则同一台会重复。
    known_ips = {str(item.get("ip") or "") for item in found.values()}
    if ip_hint and ip_hint not in known_ips:
        probe = probe_device(ip_hint, timeout=min(3.0, timeout), port=port)
        if probe.get("online"):
            found[ip_hint] = {
                "ip": ip_hint,
                "fid": str(probe.get("fid") or ""),
                "status": list(probe.get("status") or []),
                "kind": probe.get("kind", -1),
            }

    return sorted(found.values(), key=lambda item: item["ip"])


# ---------------------------------------------------------------- 本地客户端

class VanwardLocalClient:
    """常驻 UDP 客户端：收广播、维护最新状态、下发控制."""

    def __init__(
        self,
        hass,
        device_ip: str = "",
        fid: str = "",
        port: int = UDP_PORT,
        entry_id: str = "",
    ) -> None:
        """初始化."""
        self.hass = hass
        self.device_ip = str(device_ip or "").strip()
        self.fid = str(fid or "").strip()
        self.port = port
        self.entry_id = str(entry_id or "")
        self._broadcast_socket = False

        self.status: list[int] | None = None
        self.last_seen: float = 0.0
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._token = 0
        self._send_lock = threading.Lock()
        self._offline_notified = False
        self._started_at = 0.0

    # -------------------------------------------------------------- 生命周期

    @property
    def available(self) -> bool:
        """本地通道是否可用.

        只要监听已启动就算可用：刚添加、还没收到第一帧时只是数值未知，
        不应该让整个实体显示「不可用」。真离线交给 60 秒超时判断。
        """
        if not self._running or self._sock is None:
            return False
        if not self.last_seen:
            # 刚启动时给设备一个广播周期；超过离线阈值仍一帧都没收到，
            # 说明 IP / 端口配置有问题，不能一直显示为可用。
            return bool(
                self._started_at
                and (time.time() - self._started_at) < LOCAL_OFFLINE_TIMEOUT
            )
        return (time.time() - self.last_seen) < LOCAL_OFFLINE_TIMEOUT

    @property
    def online(self) -> bool:
        return self.available

    def start(self) -> None:
        """打开 7799 并在后台线程收包（阻塞调用，放 executor 里执行）.

        多个本地条目不能同时绑 7799（内核会把广播分给错误的那一个），
        所以第一条独占 7799 收广播；后续条目改绑临时端口，靠主动单播查询
        （每 3 秒一次）拿状态，同样能控制，且不会串台。
        """
        if self._running:
            return
        try:
            self._sock = _open_socket(self.port)
            self._broadcast_socket = True
        except OSError as err:
            try:
                self._sock = _open_socket(0)
            except OSError as inner:
                _LOGGER.error("本地通道启动失败：%s（%s）", err, inner)
                return
            self._broadcast_socket = False
            _LOGGER.info(
                "UDP %s 已被其它本地条目占用（%s），本设备改用单播轮询（IP %s）",
                self.port,
                err,
                self.device_ip or "待自动识别",
            )
        self._sock.settimeout(1.0)
        self._running = True
        self._started_at = time.time()
        self._offline_notified = False
        self._thread = threading.Thread(target=self._listen_loop, daemon=True)
        try:
            self._thread.start()
        except Exception:
            # 线程起不来就回滚，避免留下「显示可用但没人收包」的僵尸通道
            self._running = False
            self._thread = None
            sock, self._sock = self._sock, None
            if sock is not None:
                sock.close()
            raise
        _LOGGER.info(
            "本地通道已启动：%s（设备 %s，fId %s）",
            "监听 0.0.0.0:%s" % self.port if self._broadcast_socket else "临时端口轮询",
            self.device_ip or "未指定",
            self.fid or "待自动识别",
        )

    def stop(self) -> None:
        """停止监听."""
        self._running = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        _LOGGER.info("本地通道已停止")

    def _listen_loop(self) -> None:
        """收包主循环（后台线程），期间主动补查询."""
        next_poll = 0.0
        sock = self._sock
        try:
            while self._running and sock is not None:
                now = time.time()
                stale = (not self.last_seen) or (now - self.last_seen) >= LOCAL_POLL_INTERVAL
                if stale and now >= next_poll:
                    self._send_frame(FRAME_QUERY, {"fId": self.fid, "Status": []})
                    # 已记住 fId、但原 IP 超过离线阈值没应答时，再补一次广播查询：
                    # 设备 DHCP 换 IP 后，单播旧 IP 永远收不到；广播应答会被
                    # _handle_datagram 按 fId 认领并自动更新新 IP。
                    if (
                        (self.fid or self.device_ip)
                        and now - max(self.last_seen, self._started_at)
                        >= LOCAL_OFFLINE_TIMEOUT
                    ):
                        self._send_frame(
                            FRAME_QUERY,
                            {"fId": self.fid, "Status": []},
                            target=("255.255.255.255", self.port),
                        )
                    next_poll = now + LOCAL_POLL_INTERVAL
                # 超过 60 秒没有任何应答：主动通知实体重算 available，
                # 否则 should_poll=False 的实体不会自己从「在线」变成「离线」。
                if (
                    self._started_at
                    and now - max(self.last_seen, self._started_at)
                    >= LOCAL_OFFLINE_TIMEOUT
                    and not self._offline_notified
                ):
                    self._offline_notified = True
                    self._dispatch_connection()
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    self._handle_datagram(data, addr)
                except Exception as err:  # noqa: BLE001 - 单帧异常不能停掉监听
                    _LOGGER.debug("处理本地报文失败：%s", err)
        finally:
            # 异常退出时别让实体误以为本地通道仍然可用
            self._running = False

    def _handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        """解析一帧：认领设备 -> 更新状态 -> 推给实体."""
        kind, _token, payload = decode_frame(data)
        if not isinstance(payload, dict):
            return
        status = status_list(payload)
        fid = str(payload.get("fId") or "").strip()
        if not status:
            return
        # 9 项短控制帧 / 回执也会带 Status，不能把它当成长状态写进缓存，
        # 否则下一次组控制帧时会用错数组、甚至把设备状态改坏。
        if len(status) < IDX_CRUISE + 1:
            _LOGGER.debug(
                "忽略长度 %s 的非状态数组（来自 %s）", len(status), addr[0]
            )
            return

        # 设备认领规则：知道 fId 就按 fId 匹配；不知道就按配置的 IP 或首个广播认领。
        # 注意 UDP 7799 没有来源认证，不能用「任意来源的无 fId 包」改设备地址。
        if self.fid:
            if fid:
                if fid != self.fid:
                    return
            elif not self.device_ip or addr[0] != self.device_ip:
                # 已知 fId 但报文不带 fId 时，只能认已记录的 IP；否则丢弃
                return
        else:
            if self.device_ip and addr[0] != self.device_ip:
                return
            if fid:
                self.fid = fid
                _LOGGER.info("本地通道已识别设备 fId：%s（%s）", fid, addr[0])

        if self.device_ip and addr[0] != self.device_ip:
            # 设备换了 IP（DHCP 续租），跟着更新
            _LOGGER.info("设备 IP 变化：%s -> %s", self.device_ip, addr[0])
        self.device_ip = addr[0]

        self.status = status
        self.last_seen = time.time()
        recovered = self._offline_notified
        self._offline_notified = False

        state = parse_status(status, source="local")
        state["fid"] = self.fid
        state["ip"] = self.device_ip
        state["kind"] = kind
        # MQTT 发布统一由 __init__.py 挂在状态信号上，本地/云端共用一套，
        # 这里不再直接 publish，避免同一条状态发两次。
        self._dispatch(state)
        if recovered:
            # 本地实体在离线时被判为不可用；设备恢复后要补一次连接信号，
            # 否则只订阅连接信号的实体（例如快捷温度按钮）会一直灰着。
            self._dispatch_connection()

    def _dispatch(self, state: dict[str, Any]) -> None:
        """线程安全地把状态发给本条目自己的实体."""
        try:
            from homeassistant.helpers.dispatcher import async_dispatcher_send

            from .mqtt_client import signal_state_update
        except Exception:  # noqa: BLE001 - 离线自测时没有 HA
            return
        signal = signal_state_update(
            self.entry_id or self.fid or self.device_ip or "default"
        )
        loop = getattr(self.hass, "loop", None)
        if loop is None:
            async_dispatcher_send(self.hass, signal, state)
            return
        loop.call_soon_threadsafe(async_dispatcher_send, self.hass, signal, state)

    def _dispatch_connection(self) -> None:
        """线程安全地通知实体重算可用性（本地超时离线 / 恢复）."""
        try:
            from homeassistant.helpers.dispatcher import async_dispatcher_send

            from .mqtt_client import signal_connection_update
        except Exception:  # noqa: BLE001 - 离线自测时没有 HA
            return
        signal = signal_connection_update(
            self.entry_id or self.fid or self.device_ip or "default"
        )
        loop = getattr(self.hass, "loop", None)
        if loop is None:
            async_dispatcher_send(self.hass, signal)
            return
        loop.call_soon_threadsafe(async_dispatcher_send, self.hass, signal)

    # -------------------------------------------------------------- 控制

    def _next_token(self) -> int:
        with self._send_lock:
            self._token = (self._token + 1) & 0xFFFF
            return self._token

    def _target(self) -> tuple[str, int]:
        ip = self.device_ip or broadcast_address(self.device_ip)
        return (ip or "255.255.255.255", self.port)

    def _send_frame(
        self,
        kind: int,
        payload: dict[str, Any],
        target: tuple[str, int] | None = None,
    ) -> bool:
        """发一帧（同步，线程安全）；target 为空时用当前设备 IP / 广播."""
        sock = self._sock
        if sock is None:
            _LOGGER.warning("本地通道未启动，指令已丢弃")
            return False
        frame = encode_frame(kind, payload, self._next_token())
        try:
            sock.sendto(frame, target or self._target())
        except OSError as err:
            _LOGGER.error("本地发送失败：%s", err)
            return False
        return True

    async def _async_wait_status(self, timeout: float | None = None) -> bool:
        """还没收到状态时主动查询并等一会儿（「无应答也保存」后第一次点按钮）."""
        if self.status is not None:
            return True
        if self._sock is None:
            return False
        if timeout is None:
            timeout = STATUS_WAIT_TIMEOUT
        self._send_frame(FRAME_QUERY, {"fId": self.fid, "Status": []})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.status is not None:
                return True
            await asyncio.sleep(0.1)
        return self.status is not None

    async def async_write(self, updates: dict[int, int], ensure_power_on: bool = True) -> bool:
        """下发改动（短数组），必要时先开机，再连发 3 次."""
        if self.status is None and not await self._async_wait_status():
            _LOGGER.warning(
                "查询 2 秒仍没收到热水器应答，本地指令已忽略（请确认浴控器已绑定、IP 正确）"
            )
            return False

        power_off = not _idx(self.status, IDX_POWER)
        if power_off and ensure_power_on and SHORT_POWER not in updates:
            _LOGGER.info("热水器处于关机态，先开机再下发")
            if not await self._async_send_short({SHORT_POWER: 1}):
                _LOGGER.warning("开机帧发送失败，本次调温已取消")
                return False
            # 开机帧成功后，后面的功能帧必须显式带「开机」，
            # 否则固件会按关机态忽略温度 / 模式写入。
            updates = {**updates, SHORT_POWER: 1}
            await asyncio.sleep(LOCAL_POWER_ON_DELAY)

        return await self._async_send_short(updates)

    async def _async_send_short(self, updates: dict[int, int]) -> bool:
        """按当前状态拼短数组并连发."""
        status = self.status or []
        ok = False
        for attempt in range(LOCAL_SEND_REPEAT):
            short = build_short_status(status, updates)
            payload = {"fId": self.fid, "Status": short}
            ok = self._send_frame(FRAME_CONTROL, payload) or ok
            if attempt < LOCAL_SEND_REPEAT - 1:
                await asyncio.sleep(LOCAL_SEND_INTERVAL)
        if ok:
            # 本地先置位，界面即时响应；最终以广播回读为准
            for index, value in updates.items():
                long_index = {SHORT_POWER: IDX_POWER, SHORT_FLAGS: IDX_FLAGS,
                              SHORT_TEMP: IDX_SET_TEMP, SHORT_BATH_MODE: IDX_BATH_MODE,
                              SHORT_CRUISE: IDX_CRUISE}.get(index)
                if long_index is not None and self.status is not None and long_index < len(self.status):
                    self.status[long_index] = int(value)
            _LOGGER.info("本地指令已下发 %s（fId %s）", updates, self.fid or "未知")
        return ok

    async def async_set_power(self, on: bool) -> bool:
        """开关机."""
        return await self.async_write({SHORT_POWER: 1 if on else 0}, ensure_power_on=False)

    async def async_set_temperature(self, temperature: int) -> bool:
        """设定温度（非法档位直接拒绝）."""
        try:
            temperature = int(temperature)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("温度值不是整数：%s，已忽略", temperature)
            return False
        if not temperature_allowed(temperature):
            _LOGGER.warning("温度 %s℃ 不是固件支持的档位，已拒绝", temperature)
            return False
        return await self.async_write({SHORT_TEMP: temperature})

    async def async_set_bath_mode(self, code: int) -> bool:
        """切换卫浴模式（1 普通 / 3 浴缸 / 17 洗漱 / 24 儿童浴 / 27 冷热浴）."""
        try:
            code = int(code)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("未知卫浴模式码 %s", code)
            return False
        if code not in BATH_MODES:
            _LOGGER.warning("未知卫浴模式码 %s", code)
            return False
        return await self.async_write({SHORT_BATH_MODE: code})

    async def async_set_flag(self, mask: int, on: bool) -> bool:
        """设置 / 清除功能位（单巡航、水增压等）."""
        # 先等到首帧状态再算新值：否则 status 还是 None 时 current=0，
        # 会把设备原有的其它功能位（点动 / E享 / 全天候）一起清掉。
        if self.status is None and not await self._async_wait_status():
            _LOGGER.warning("查询 2 秒仍没收到热水器应答，功能位指令已忽略")
            return False
        current = _idx(self.status or [], IDX_FLAGS)
        value = (current | mask) if on else (current & ~mask & 0xFF)
        # 关闭功能位时绝不能为了写 flags 先把热水器打开；只有打开功能位才允许
        # 走 async_write 的「关机态先开机」流程（实体层已拦截关机态打开）。
        return await self.async_write(
            {SHORT_FLAGS: value}, ensure_power_on=on
        )

    async def async_trigger_single_cruise(self) -> bool:
        """触发单巡航（置 bit0）."""
        return await self.async_set_flag(FLAG_SINGLE_CRUISE, True)

    async def async_query(self) -> bool:
        """主动查询一次状态（0x00）."""
        return self._send_frame(FRAME_QUERY, {"fId": self.fid, "Status": []})
