"""万和云 voiceControl 的指令报文构造.

报文格式与 flows.json 里的 function 节点完全一致：

* 请求头：appId / timestamp / signature / Content-Type / Accept / User-Agent 等；
* 请求体：order=<URL 编码 JSON>&uid=<USER_ID>，JSON 里包含 messageId、name、
  namespace、payLoadVersion、userId、deviceId、value、from。

USER_ID、DEVICE_ID、NAMESPACE 以及每条指令的 messageId / timestamp / signature
都由用户在添加集成时输入（见 config_flow.py 的三步向导），这里只负责把它们拼成
flows.json 原样的请求头和请求体。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Final, Mapping
from urllib.parse import quote

from .const import CONF_COMMANDS, CONF_DEVICE_ID, CONF_NAMESPACE, CONF_USER_ID

# 云接口地址（flows.json 中 http request 节点的 url）
API_URL: Final = "https://rubyapi.vanward.com/api/v1/public-device-service/voiceControl"

# flows.json 中的公共请求头（不含 timestamp / signature / Content-Length）
BASE_HEADERS: Final[dict[str, str]] = {
    "appId": "d0d8311e",
    "Accept": "*/*",
    "Accept-Encoding": "gzip, deflate, br",
    "Accept-Language": "zh-Hans-CN;q=1",
    "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
    "User-Agent": "VanwardSiri/0.5.9 (iPhone; iOS 15.7.1; Scale/2.00)",
    "Connection": "keep-alive",
}

# 指令 key：on/off 为开关，其余为设定温度
COMMAND_KEYS: Final[tuple[str, ...]] = ("on", "off") + tuple(str(t) for t in range(30, 49))

# 三步向导里每一屏负责的指令
STEP_IDENTITY_KEYS: Final[tuple[str, ...]] = ("on", "off")
STEP_LOW_KEYS: Final[tuple[str, ...]] = tuple(str(t) for t in range(30, 40))
STEP_HIGH_KEYS: Final[tuple[str, ...]] = tuple(str(t) for t in range(40, 49))

# 每条指令的 name 字段
_FIXED_NAMES: Final[dict[str, str]] = {"on": "TurnOn", "off": "TurnOff"}
_TEMPERATURE_NAME: Final = "SetTemperature"


def command_name(key: str) -> str:
    """返回指令的 name 字段."""
    return _FIXED_NAMES.get(key, _TEMPERATURE_NAME)


def command_key_temperature(temperature: int) -> str | None:
    """把温度换算成指令 key，没有对应指令时返回 None."""
    key = str(int(temperature))
    return key if key in COMMAND_KEYS else None


@dataclass(frozen=True)
class VanwardCommandSet:
    """一个配置条目对应的云接口指令集（全部由用户填写，不留默认值）."""

    user_id: str
    device_id: str
    namespace: str
    commands: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def from_entry_data(cls, data: Mapping[str, Any]) -> "VanwardCommandSet":
        """从配置条目的 data 构造指令集；缺什么就留空."""
        raw_commands = data.get(CONF_COMMANDS)
        commands: dict[str, dict[str, str]] = {}
        if isinstance(raw_commands, Mapping):
            for key in COMMAND_KEYS:
                item = raw_commands.get(key) or {}
                if not isinstance(item, Mapping):
                    item = {}
                commands[key] = {
                    part: str(item.get(part) or "")
                    for part in ("message_id", "timestamp", "signature")
                }

        return cls(
            user_id=str(data.get(CONF_USER_ID) or ""),
            device_id=str(data.get(CONF_DEVICE_ID) or ""),
            namespace=str(data.get(CONF_NAMESPACE) or ""),
            commands=commands,
        )

    # ------------------------------------------------------------------ 查询

    def has(self, key: str) -> bool:
        """该指令是否已配置完整（账号信息与三个字段都齐才算）."""
        if not (self.user_id and self.device_id and self.namespace):
            return False
        command = self.commands.get(key)
        return bool(
            command
            and command.get("message_id")
            and command.get("timestamp")
            and command.get("signature")
        )

    @property
    def supported_temperatures(self) -> tuple[int, ...]:
        """已配置好的温度指令."""
        return tuple(
            int(key)
            for key in COMMAND_KEYS
            if key.isdigit() and self.has(key)
        )

    # ------------------------------------------------------------------ 构造

    def build_body(self, key: str) -> str:
        """按 flows.json 的原样拼出 x-www-form-urlencoded 请求体."""
        command = self.commands[key]
        header = {
            "messageId": command["message_id"],
            "name": command_name(key),
            "namespace": self.namespace,
            "payLoadVersion": 1,
        }
        payload: dict[str, str] = {"userId": self.user_id, "deviceId": self.device_id}
        if key.isdigit():
            payload["value"] = key
        payload["from"] = "siri"

        order = {"header": header, "payload": payload}
        raw = json.dumps(order, separators=(",", ":"), ensure_ascii=False)
        return f"order={quote(raw, safe='')}&uid={self.user_id}"

    def build_headers(self, key: str, body: str) -> dict[str, str]:
        """按 flows.json 的原样拼出请求头（Host 由 HTTP 客户端按实际地址补齐）."""
        command = self.commands[key]
        headers = dict(BASE_HEADERS)
        headers["timestamp"] = command["timestamp"]
        headers["signature"] = command["signature"]
        headers["Content-Length"] = str(len(body.encode("utf-8")))
        return headers
