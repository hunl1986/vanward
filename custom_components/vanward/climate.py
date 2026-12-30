"""Climate platform for Vanward Water Heater（云端 / 本地双通道）."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import entity_unique_id, iter_entry_devices
from .const import CONTROL_MODE_LOCAL, water_heater_controls_enabled
from .mqtt_client import (
    signal_command_received,
    signal_connection_update,
    signal_state_update,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """为账号条目下的每台热水器创建 climate 实体."""
    entities = []
    for device_key, data in iter_entry_devices(hass, entry):
        if not data.get("is_water_heater", True):
            continue
        if not water_heater_controls_enabled(data.get("entry_data") or {}):
            # 未验证的热水器只保留 sensor；不创建 climate，避免开关 / 调温 /
            # 模式命令落到没有实测过的硬件上。
            continue
        entities.append(
            VanwardWaterHeaterClimate(
                hass,
                data["ws_client"],
                data["local_client"],
                data["cloud_client"],
                data["state_store"],
                data["device_info"],
                data["entry_data"],
                device_key,
                data["control_mode"],
                data.get("mqtt_topics") or {},
            )
        )
    if entities:
        async_add_entities(entities)


class VanwardWaterHeaterClimate(ClimateEntity):
    """Representation of a Vanward Water Heater climate device."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_target_temperature_step = 1
    _attr_should_poll = False

    def __init__(
        self,
        hass,
        ws_client,
        local_client,
        cloud_client,
        state_store,
        device_info,
        entry_data,
        entry_id,
        control_mode,
        mqtt_topics: dict | None = None,
    ):
        """Initialize the climate entity."""
        self.hass = hass
        self.ws_client = ws_client
        self.local_client = local_client
        self.cloud_client = cloud_client
        self.state_store = state_store
        self._entry_id = entry_id
        self._topics = dict(mqtt_topics or {})
        self._local_mode = control_mode == CONTROL_MODE_LOCAL
        self._attr_unique_id = entity_unique_id(entry_data, "climate")
        self._attr_device_info = device_info
        self._hvac_mode = HVACMode.OFF
        # 是否已经收到过电源状态；未知时不要因为默认 OFF 就拒绝调温
        self._power_known = False
        self._current_temp = None
        # 本地协议的设定温度档位从 35℃ 起（48 以上跳 50/55/60/65）
        self._attr_min_temp = 35 if self._local_mode else 30
        self._attr_max_temp = 48
        self._target_temp = 42

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added."""
        await super().async_added_to_hass()

        # 监听状态更新（云端 ws 与局域网 UDP 都推这个信号）
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_state_update(self._entry_id), self._handle_state_update
            )
        )

        # 监听旧 MQTT 通道的命令回显（老配置条目才有）
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_command_received(self._entry_id), self._handle_command
            )
        )

        # 云端连上 / 断开时刷新 available，避免断线后一直显示可用
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_connection_update(self._entry_id),
                self._handle_connection_update,
            )
        )

    @callback
    def _handle_connection_update(self) -> None:
        """云端连接变化时刷新可用性."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """本地看 UDP 监听，云端看 websocket 连接；老配置没有 ws 时退回状态缓存."""
        if self._local_mode:
            return self.local_client is not None and self.local_client.available
        if self.ws_client is not None:
            return self.ws_client.available
        # 老配置没有 ws：只要还有旧的 HTTP 指令客户端，就保持可操作；
        # 状态未知由按钮 / 模式逻辑自行判断。
        return self.cloud_client is not None

    @property
    def hvac_mode(self) -> HVACMode:
        """Return current HVAC mode."""
        return self._hvac_mode

    @property
    def current_temperature(self) -> float | None:
        """Return current temperature."""
        return self._current_temp

    @property
    def target_temperature(self) -> float:
        """Return target temperature."""
        return self._target_temp

    def set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        self._apply_hvac_mode(hvac_mode)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode (新版 HA 调用入口)."""
        self._apply_hvac_mode(hvac_mode)

    def set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        self._apply_temperature(kwargs.get(ATTR_TEMPERATURE))

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature (新版 HA 调用入口)."""
        self._apply_temperature(kwargs.get(ATTR_TEMPERATURE))

    def _apply_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """更新状态并按当前控制通道下发开关指令."""
        if hvac_mode not in (HVACMode.OFF, HVACMode.HEAT):
            _LOGGER.warning("热水器不支持模式 %s，已忽略", hvac_mode)
            return
        if self._local_mode and (
            self.local_client is None or not self.local_client.available
        ):
            _LOGGER.warning("本地通道不可用，开关指令未下发")
            return
        if (
            not self._local_mode
            and self.ws_client is not None
            and not self.ws_client.available
        ):
            _LOGGER.warning("云端通道尚未登录成功，开关指令未下发")
            return
        if not self._local_mode and self.ws_client is None and self.cloud_client is None:
            _LOGGER.warning("没有可用的云端通道，开关指令未下发")
            return
        self._hvac_mode = hvac_mode
        self._power_known = True
        # 同步给共享状态，温度快捷按钮据此判断是否允许调温
        self.state_store.set_power(hvac_mode == HVACMode.HEAT)
        self.async_write_ha_state()

        turn_on = hvac_mode == HVACMode.HEAT
        self.hass.async_create_task(self._async_send_power(turn_on))
        _LOGGER.info("Set water heater mode to: %s（%s）", hvac_mode, self._channel_name)

    def _apply_temperature(self, temperature: Any) -> None:
        """更新状态并按当前控制通道下发温度指令."""
        if temperature is None:
            return
        # 已经确认关机时不允许调温：本地 UDP 的 ensure_power_on 会顺手开机，
        # 云端写温度带 power=0 设备也不会执行，表现和快捷按钮不一致。
        if self._power_known and self._hvac_mode != HVACMode.HEAT:
            raise HomeAssistantError(
                "热水器处于关闭状态，不能设置温度；请先打开热水器"
            )
        if self._local_mode and (
            self.local_client is None or not self.local_client.available
        ):
            _LOGGER.warning("本地通道不可用，温度指令未下发")
            return
        if (
            not self._local_mode
            and self.ws_client is not None
            and not self.ws_client.available
        ):
            _LOGGER.warning("云端通道尚未登录成功，温度指令未下发")
            return
        if not self._local_mode and self.ws_client is None and self.cloud_client is None:
            _LOGGER.warning("没有可用的云端通道，温度指令未下发")
            return

        try:
            value = int(temperature)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("温度值不是整数：%s，已忽略", temperature)
            return
        if value < self._attr_min_temp or value > self._attr_max_temp:
            _LOGGER.warning("温度 %s℃ 超出可设范围，已忽略", value)
            return

        self._target_temp = value
        self.async_write_ha_state()
        self.hass.async_create_task(self._async_send_temperature(value))
        _LOGGER.info("Set target temperature to: %s°C（%s）", value, self._channel_name)

    @property
    def _channel_name(self) -> str:
        return "本地" if self._local_mode else "云端"

    async def _async_send_power(self, on: bool) -> None:
        """开关机：本地走 UDP 0x01，云端走 ws 写状态."""
        if self._local_mode:
            if self.local_client is not None:
                await self.local_client.async_set_power(on)
            return
        if self.ws_client is not None:
            await self.ws_client.async_set_power(on)
        elif self.cloud_client is not None:
            if on:
                self.cloud_client.send_turn_on()
            else:
                self.cloud_client.send_turn_off()

    async def _async_send_temperature(self, temperature: int) -> None:
        """调温：本地走 UDP 短数组，云端走 ws 写状态."""
        if self._local_mode:
            if self.local_client is not None:
                await self.local_client.async_set_temperature(temperature)
            return
        if self.ws_client is not None:
            await self.ws_client.async_set_temperature(temperature)
        elif self.cloud_client is not None:
            self.cloud_client.send_temperature(temperature)

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """Handle state update from ws / UDP."""
        changed = False

        if "switch" in state:
            self._power_known = True
            if state["switch"] == "打开" and self._hvac_mode != HVACMode.HEAT:
                self._hvac_mode = HVACMode.HEAT
                changed = True
            elif state["switch"] == "关闭" and self._hvac_mode != HVACMode.OFF:
                self._hvac_mode = HVACMode.OFF
                changed = True

        if state.get("current_temp") is not None:
            try:
                new_temp = float(state["current_temp"])
            except (TypeError, ValueError, OverflowError):
                new_temp = None
            if new_temp is not None and self._current_temp != new_temp:
                self._current_temp = new_temp
                changed = True

        if "set_temp" in state:
            try:
                new_set_temp = float(state["set_temp"])
            except (TypeError, ValueError, OverflowError):
                new_set_temp = None
            if new_set_temp is not None and self._target_temp != new_set_temp:
                self._target_temp = new_set_temp
                changed = True

        if changed:
            self.async_write_ha_state()

    @callback
    def _handle_command(self, command: dict) -> None:
        """Handle MQTT command messages（只认本设备的命令主题）."""
        topic = command.get("topic", "")
        payload = str(command.get("payload", "")).strip()
        mode_payload = payload.lower()
        mode_topic = self._topics.get("mode_cmd")
        temp_topic = self._topics.get("temp_cmd")

        if mode_topic and topic == mode_topic:
            if mode_payload == "heat" and self._hvac_mode != HVACMode.HEAT:
                self._apply_hvac_mode(HVACMode.HEAT)
            elif mode_payload == "off" and self._hvac_mode != HVACMode.OFF:
                self._apply_hvac_mode(HVACMode.OFF)
        elif temp_topic and topic == temp_topic:
            try:
                temp = float(payload)
            except ValueError:
                return
            if self._power_known and self._hvac_mode != HVACMode.HEAT:
                _LOGGER.warning("热水器关闭中，MQTT 温度指令已忽略；请先打开热水器")
                return
            if self._attr_min_temp <= temp <= self._attr_max_temp:
                self._apply_temperature(temp)
        elif topic == self._topics.get("switch_38"):
            if self._power_known and self._hvac_mode != HVACMode.HEAT:
                _LOGGER.warning("热水器关闭中，38℃ 快捷指令已忽略")
                return
            self._apply_temperature(38)
        elif topic == self._topics.get("switch_42"):
            if self._power_known and self._hvac_mode != HVACMode.HEAT:
                _LOGGER.warning("热水器关闭中，42℃ 快捷指令已忽略")
                return
            self._apply_temperature(42)
