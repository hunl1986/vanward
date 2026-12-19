"""万和云 voiceControl HTTP 客户端.

把「打开热水器 / 关闭热水器 / 设置温度」按 flows.json 的报文格式，
以 HTTP POST 发送到 flows.json 里 http request 节点配置的地址。
USER_ID / DEVICE_ID / NAMESPACE / messageId / timestamp / signature
均由用户在添加集成时输入（见 config_flow.py 的三步向导）。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .vanward_payload import (
    API_URL,
    VanwardCommandSet,
    command_key_temperature,
    command_name,
)

_LOGGER = logging.getLogger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


class VanwardCloudClient:
    """云接口控制客户端（打开 / 关闭 / 调温）."""

    def __init__(self, hass: HomeAssistant, commands: VanwardCommandSet) -> None:
        """Initialize the cloud client."""
        self.hass = hass
        self.commands = commands
        self.last_error: str | None = None
        self.last_status: int | None = None

    # ---------------------------------------------------------------- 对外入口
    # 以下方法可以在事件循环里调用，也可以在实体的同步方法（线程池）里调用，
    # 内部统一转到事件循环上异步发送，不阻塞。

    def send_turn_on(self) -> None:
        """发送「打开热水器」指令."""
        self._schedule("on")

    def send_turn_off(self) -> None:
        """发送「关闭热水器」指令."""
        self._schedule("off")

    def send_temperature(self, temperature: float | int) -> None:
        """发送「设置温度」指令."""
        key = command_key_temperature(int(temperature))
        if key is None or not self.commands.has(key):
            supported = self.commands.supported_temperatures
            _LOGGER.warning(
                "温度 %s°C 没有可用的指令，已跳过（已配置: %s）",
                temperature,
                ", ".join(str(item) for item in supported) or "无",
            )
            return
        self._schedule(key)

    # ---------------------------------------------------------------- 内部实现

    def _schedule(self, key: str) -> None:
        """把发送任务调度到 HA 事件循环上（线程安全）."""
        coro = self._async_send(key)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self.hass.loop:
            self.hass.async_create_task(coro)
        else:
            self.hass.loop.call_soon_threadsafe(self.hass.async_create_task, coro)

    async def _async_send(self, key: str) -> bool:
        """按配置的请求头和请求数据发送一条指令."""
        if not self.commands.has(key):
            _LOGGER.warning("指令 %s 未配置 messageId/timestamp/signature，已跳过", key)
            return False

        body = self.commands.build_body(key)
        headers = self.commands.build_headers(key, body)
        name = command_name(key)

        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                API_URL,
                data=body.encode("utf-8"),
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                self.last_status = status
                text: str = ""
                try:
                    text = await response.text()
                except Exception:  # noqa: BLE001 - 响应体解不出来也不影响判断
                    text = "<响应体无法解码>"

                if status == 200:
                    self.last_error = None
                    _LOGGER.info(
                        "云指令已发送: %s(%s), HTTP %s, 响应: %s",
                        name,
                        key,
                        status,
                        text[:300],
                    )
                    return True

                self.last_error = f"HTTP {status}: {text[:200]}"
                _LOGGER.error(
                    "云指令发送失败: %s(%s), HTTP %s, 响应: %s",
                    name,
                    key,
                    status,
                    text[:300],
                )
                return False

        except asyncio.TimeoutError:
            self.last_error = "请求超时"
            _LOGGER.error("云指令发送超时: %s(%s)", name, key)
        except aiohttp.ClientError as err:
            self.last_error = str(err)
            _LOGGER.error("云指令发送失败: %s(%s), %s", name, key, err)
        except Exception as err:  # noqa: BLE001 - 不让异常打断实体
            self.last_error = str(err)
            _LOGGER.exception("云指令发送异常: %s(%s), %s", name, key, err)
        return False

    @property
    def available_commands(self) -> dict[str, Any]:
        """返回当前指令集，便于调试."""
        return self.commands.commands
