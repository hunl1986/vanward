"""热水器开关状态的共享记录（供按钮判断能否调温）.

状态来源（只读，不改变 UDP / MQTT 的原有处理逻辑）：

* UDP 报文解析后派发的 状态信号（"switch": "打开" / "关闭"）；
* MQTT 的开关状态主题回显（heat / off，带 retain，重连后也能拿到最后一次状态）；
* 用户在 HA 里切换气候实体的模式时，由 climate.py 主动告知（乐观更新）。
"""
from __future__ import annotations

from typing import Any


class VanwardStateStore:
    """记录热水器当前是打开还是关闭."""

    def __init__(self) -> None:
        """初始状态未知（还没收到任何状态）."""
        self._is_on: bool | None = None

    @property
    def is_on(self) -> bool:
        """热水器是否处于加热（打开）状态；未知时为 False."""
        return self._is_on is True

    @property
    def known(self) -> bool:
        """是否已经收到过状态."""
        return self._is_on is not None

    def set_power(self, is_on: bool) -> None:
        """直接设置开关状态."""
        self._is_on = bool(is_on)

    def handle_state_update(self, state: dict[str, Any]) -> None:
        """处理 UDP 派发的状态字典."""
        switch = state.get("switch")
        if switch == "打开":
            self._is_on = True
        elif switch == "关闭":
            self._is_on = False

    def handle_command(self, command: dict[str, Any]) -> None:
        """处理本设备 MQTT 模式主题回显（heat / off）.

        命令信号已按配置条目隔离，这里不必再按主题过滤。
        """
        payload = str(command.get("payload", "")).strip().lower()
        if payload == "heat":
            self._is_on = True
        elif payload == "off":
            self._is_on = False