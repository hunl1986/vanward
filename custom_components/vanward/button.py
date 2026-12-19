"""Button platform: 温度设置38度 / 温度设置42度 快捷按钮.

按下时先看热水器状态：处于加热（打开）状态才下发对应温度指令；
热水器关闭或状态未知时不做任何操作。
"""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, entity_unique_id
from .const import CONTROL_MODE_LOCAL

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
            if self.local_client is not None:
                await self.local_client.async_set_temperature(temperature)
        elif self.ws_client is not None:
            await self.ws_client.async_set_temperature(temperature)
        else:
            self.cloud_client.send_temperature(temperature)
        _LOGGER.info("按钮触发：设置温度 %s°C", self._temperature)