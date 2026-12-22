"""Number platform：档案驱动的数值实体（设定温度、预约延时等）.

只对「非热水器 + 命中档案」的设备建实体；热水器温度仍由 climate 实体负责。
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import iter_entry_devices
from .profile_entities import ProfileNumber

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """为账号条目下每台带档案的设备创建数值实体."""
    entities = []
    for device_key, data in iter_entry_devices(hass, entry):
        if data.get("is_water_heater", True):
            continue
        profile = data.get("profile")
        if profile is None:
            continue
        fields = profile.fields_for("number")
        if not fields:
            continue
        _LOGGER.info("按档案 %s 创建 %s 个数值实体", profile.id, len(fields))
        entities.extend(
            ProfileNumber(hass, data, device_key, profile, item) for item in fields
        )
    if entities:
        async_add_entities(entities)
