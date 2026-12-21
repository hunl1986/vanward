"""Button platform：热水器 38/42 度快捷按钮 + 档案按钮（如净水器冲洗）.

热水器按钮：处于加热（打开）状态才下发对应温度指令；
关闭或状态未知时不做任何操作。

非热水器命中档案时，按档案里的 ``platform: button`` 字段建按钮，
按钮只写一次固定值（例如净水器冲洗位 = 1）。
"""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, entity_unique_id
from .const import CONTROL_MODE_LOCAL
from .mqtt_client import signal_connection_update
from .profile_entities import ProfileButton

_LOGGER = logging.getLogger(__name__)

# 快捷温度
PRESET_TEMPERATURES: tuple[str, ...] = ("38", "42")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vanward Water Heater preset buttons."""
    data = hass.data[DOMAIN][entry.entry_id]
    if not data.get("is_water_heater", True):
        profile = data.get("profile")
        entities = (
            [
                ProfileButton(hass, data, entry.entry_id, profile, item)
                for item in profile.fields_for("button")
            ]
            if profile is not None
            else []
        )
        if entities:
            async_add_entities(entities)
        return
    async_add_entities(
        [
            VanwardPresetButton(
                hass,
                data["ws_client"],
                data["local_client"],
                data["cloud_client"],
                data["state_store"],
                data["device_info"],
                data["entry_data"],
                entry.entry_id,
                temperature,
                data["control_mode"],
            )
            for temperature in PRESET_TEMPERATURES
        ]
    )


class VanwardPresetButton(ButtonEntity):
    """一键设置到指定温度的按钮."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_icon = "mdi:water-thermometer"

    def __init__(
        self,
        hass,
        ws_client,
        local_client,
        cloud_client,
        state_store,
        device_info,
        entry_data,
        entry_id: str,
        temperature: str,
        control_mode: str = "cloud",
    ) -> None:
        """Initialize preset button."""
        self.hass = hass
        self.ws_client = ws_client
        self.local_client = local_client
        self.cloud_client = cloud_client
        self.state_store = state_store
        self._entry_id = entry_id
        self._temperature = temperature
        self._local_mode = control_mode == CONTROL_MODE_LOCAL
        self._attr_unique_id = entity_unique_id(entry_data, f"button_{temperature}")
        self._attr_name = f"温度设置{temperature}度"
        self._attr_device_info = device_info

    @property
    def available(self) -> bool:
        """控制通道不可用时按钮灰显，避免点了才失败."""
        if self._local_mode:
            return self.local_client is not None and self.local_client.available
        if self.ws_client is not None:
            return self.ws_client.available
        return True

    async def async_added_to_hass(self) -> None:
        """Subscribe to connection changes."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_connection_update(self._entry_id),
                self._handle_connection_update,
            )
        )

    @callback
    def _handle_connection_update(self) -> None:
        """控制通道变化时刷新可用性."""
        self.async_write_ha_state()

    async def async_press(self) -> None:
        """按下按钮：开机状态才调温，关机状态什么都不做."""
        if not self.state_store.is_on:
            reason = "已关闭" if self.state_store.known else "状态未知（还没收到热水器报文）"
            _LOGGER.info(
                "热水器%s，忽略「温度设置%s度」按钮", reason, self._temperature
            )
            return

        temperature = int(self._temperature)
        if self._local_mode:
            if self.local_client is None or not self.local_client.available:
                _LOGGER.warning("本地通道不可用，温度设置按钮未下发")
                return
            if not await self.local_client.async_set_temperature(temperature):
                _LOGGER.warning("温度设置按钮下发失败，请检查热水器是否在线")
                return
        elif self.ws_client is not None:
            if not await self.ws_client.async_set_temperature(temperature):
                _LOGGER.warning("温度设置按钮下发失败：云端未连接或还没收到状态")
                return
        elif self.cloud_client is not None:
            self.cloud_client.send_temperature(temperature)
        else:
            _LOGGER.warning("没有可用的云端通道，温度设置按钮未下发")
            return
        _LOGGER.info("按钮触发：设置温度 %s°C", self._temperature)