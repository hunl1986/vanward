"""Select platform: 卫浴模式（热水器）/ 烟机模式与风速 / 档案下拉.

模式码来自 33717 实测：1 普通 / 3 浴缸 / 17 洗漱 / 24 儿童浴 / 27 冷热浴。
切换后固件会自动套用预设的设定温度与巡航保温温度，集成只如实回读。

非热水器命中档案时（例如壁挂炉的采暖模式 / 卫浴模式 / 季节），
下拉项由档案 JSON 的 ``options`` 决定，不再写死在代码里。
"""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, entity_unique_id
from .const import (
    BATH_MODE_BY_NAME,
    BATH_MODES,
    CONF_IS_WATER_HEATER,
    CONTROL_MODE_LOCAL,
    RANGE_HOOD_MODE_BY_NAME,
    RANGE_HOOD_MODE_INDEX,
    RANGE_HOOD_MODES,
    RANGE_HOOD_SPEED_INDEX,
    RANGE_HOOD_SPEEDS,
    is_range_hood,
)
from .mqtt_client import signal_connection_update, signal_state_update
from .profile_entities import ProfileSelect

_LOGGER = logging.getLogger(__name__)

OPTIONS: list[str] = list(BATH_MODE_BY_NAME)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the bath mode select."""
    data = hass.data[DOMAIN][entry.entry_id]
    entry_data = data["entry_data"]
    if not bool(entry_data.get(CONF_IS_WATER_HEATER, True)):
        entities = []
        profile = data.get("profile")
        if profile is not None:
            entities.extend(
                ProfileSelect(hass, data, entry.entry_id, profile, item)
                for item in profile.fields_for("select")
                if item.options
            )
        if is_range_hood(entry_data) and profile is None:
            entities.extend(
                [
                    VanwardRangeHoodModeSelect(hass, data, entry.entry_id),
                    VanwardRangeHoodSpeedSelect(hass, data, entry.entry_id),
                ]
            )
        if entities:
            async_add_entities(entities)
        return
    async_add_entities(
        [
            VanwardBathModeSelect(
                hass,
                data["ws_client"],
                data["local_client"],
                data["device_info"],
                data["entry_data"],
                entry.entry_id,
                data["control_mode"],
            )
        ]
    )


class VanwardBathModeSelect(SelectEntity):
    """卫浴模式选择器."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_name = "卫浴模式"
    _attr_icon = "mdi:shower"
    _attr_options = OPTIONS

    def __init__(
        self, hass, ws_client, local_client, device_info, entry_data, entry_id, control_mode
    ):
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self.ws_client = ws_client
        self.local_client = local_client
        self._local_mode = control_mode == CONTROL_MODE_LOCAL
        self._attr_unique_id = entity_unique_id(entry_data, "bath_mode")
        self._attr_device_info = device_info
        self._attr_current_option = None

    @property
    def available(self) -> bool:
        """本地看 UDP 监听，云端看 websocket 连接."""
        if self._local_mode:
            return self.local_client is not None and self.local_client.available
        if self.ws_client is not None:
            return self.ws_client.available
        return False

    async def async_added_to_hass(self) -> None:
        """Subscribe to state updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_state_update(self._entry_id), self._handle_state_update
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_connection_update(self._entry_id),
                self._handle_connection_update,
            )
        )

    @callback
    def _handle_connection_update(self) -> None:
        """连接变化时刷新可用性."""
        self.async_write_ha_state()

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """更新当前模式；回读未知 / 无效时清空，避免显示过期档位."""
        if "bath_mode" not in state:
            return
        name = state.get("bath_mode")
        if name in BATH_MODES.values():
            if self._attr_current_option != name:
                self._attr_current_option = name
                self.async_write_ha_state()
            return
        if name is not None:
            _LOGGER.debug("卫浴模式码不在已知范围：%s", name)
        if self._attr_current_option is not None:
            self._attr_current_option = None
            self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """切换模式并下发."""
        code = BATH_MODE_BY_NAME.get(option)
        if code is None:
            _LOGGER.warning("未知卫浴模式：%s", option)
            return
        if self._local_mode:
            if self.local_client is None:
                _LOGGER.warning("本地通道未启动，卫浴模式未下发")
                return
            ok = await self.local_client.async_set_bath_mode(code)
        elif self.ws_client is not None:
            ok = await self.ws_client.async_set_bath_mode(code)
        else:
            _LOGGER.warning("云端未连接，卫浴模式未下发")
            return
        if not ok:
            _LOGGER.warning("切换卫浴模式失败：设备未连接或还没收到状态")
            return
        _LOGGER.info("切换卫浴模式：%s（%s）", option, "本地" if self._local_mode else "云端")


class _VanwardRangeHoodSelectBase(SelectEntity):
    """烟机下拉实体的公共部分（订阅状态、读 raw 下标）."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _index = 0

    def __init__(self, hass, data: dict, entry_id: str) -> None:
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self.ws_client = data["ws_client"]
        self._attr_device_info = data["device_info"]
        self._attr_current_option = None

    @property
    def available(self) -> bool:
        """云端连接断开时置为不可用."""
        return self.ws_client is not None and self.ws_client.available

    async def async_added_to_hass(self) -> None:
        """Subscribe to state updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_state_update(self._entry_id), self._handle_state_update
            )
        )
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

    def _raw_value(self, state: dict) -> int | None:
        raw = state.get("raw")
        if not raw or self._index >= len(raw):
            return None
        try:
            return int(raw[self._index])
        except (TypeError, ValueError, OverflowError):
            return None

    async def _async_send(self, **changes: int) -> bool:
        if self.ws_client is None:
            _LOGGER.warning("云端未连接，%s 未下发", self._attr_name)
            return False
        return bool(await self.ws_client.async_set_range_hood(**changes))


class VanwardRangeHoodModeSelect(_VanwardRangeHoodSelectBase):
    """烟机模式：普通 / 爆炒 / 巡航增压."""

    _attr_name = "烟机模式"
    _attr_icon = "mdi:fan"
    _attr_options = list(RANGE_HOOD_MODES.values())
    _index = RANGE_HOOD_MODE_INDEX

    def __init__(self, hass, data: dict, entry_id: str) -> None:
        """Initialize."""
        super().__init__(hass, data, entry_id)
        self._attr_unique_id = entity_unique_id(data["entry_data"], "hood_mode")

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """按回读下标刷新模式；未知值清空，避免显示过期档位."""
        code = self._raw_value(state)
        name = RANGE_HOOD_MODES.get(code)
        if name != self._attr_current_option:
            self._attr_current_option = name
            self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """切换烟机模式."""
        code = RANGE_HOOD_MODE_BY_NAME.get(option)
        if code is None:
            _LOGGER.warning("未知烟机模式：%s", option)
            return
        if not await self._async_send(mode=code):
            return
        self._attr_current_option = option
        self.async_write_ha_state()
        _LOGGER.info("切换烟机模式：%s", option)


class VanwardRangeHoodSpeedSelect(_VanwardRangeHoodSelectBase):
    """烟机风速：1~6 档."""

    _attr_name = "烟机风速"
    _attr_icon = "mdi:speedometer"
    _attr_options = list(RANGE_HOOD_SPEEDS)
    _index = RANGE_HOOD_SPEED_INDEX

    def __init__(self, hass, data: dict, entry_id: str) -> None:
        """Initialize."""
        super().__init__(hass, data, entry_id)
        self._attr_unique_id = entity_unique_id(data["entry_data"], "hood_speed")

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """按回读下标刷新风速；未知值清空，避免显示过期档位."""
        level = self._raw_value(state)
        name = f"{level}档" if level and 1 <= level <= 6 else None
        if name != self._attr_current_option:
            self._attr_current_option = name
            self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """切换风速档位."""
        if option not in RANGE_HOOD_SPEEDS:
            _LOGGER.warning("未知风速档位：%s", option)
            return
        level = int(option.removesuffix("档"))
        if not await self._async_send(speed=level):
            return
        self._attr_current_option = option
        self.async_write_ha_state()
        _LOGGER.info("切换烟机风速：%s", option)
