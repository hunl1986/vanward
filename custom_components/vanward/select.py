"""Select platform: 卫浴模式（热水器）/ 档案下拉（烟机模式与风速等）.

模式码来自 33717 实测：1 普通 / 3 浴缸 / 17 洗漱 / 24 儿童浴 / 27 冷热浴。
切换后固件会自动套用预设的设定温度与巡航保温温度，集成只如实回读。

非热水器命中档案时（例如烟机的模式 / 风速、壁挂炉的采暖模式 / 卫浴模式 / 季节），
下拉项由档案 JSON 的 ``options`` 决定，不再写死在代码里。
"""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import entity_unique_id, iter_entry_devices
from .const import (
    BATH_MODE_BY_NAME,
    BATH_MODES,
    CONF_IS_WATER_HEATER,
    CONTROL_MODE_LOCAL,
    water_heater_controls_enabled,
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
    """为账号条目下的每台设备创建下拉实体."""
    all_entities = []
    for device_key, data in iter_entry_devices(hass, entry):
        entry_data = data["entry_data"]
        if not bool(entry_data.get(CONF_IS_WATER_HEATER, True)):
            entities = []
            profile = data.get("profile")
            if profile is not None:
                entities.extend(
                    ProfileSelect(hass, data, device_key, profile, item)
                    for item in profile.fields_for("select")
                    if item.options
                )
            # 没有档案的品类只保留「云端状态」传感器，不建控制实体
            all_entities.extend(entities)
            continue
        if not water_heater_controls_enabled(entry_data):
            # 未验证的热水器只有 sensor，不建卫浴模式选择器。
            continue
        all_entities.append(
            VanwardBathModeSelect(
                hass,
                data["ws_client"],
                data["local_client"],
                data["device_info"],
                entry_data,
                device_key,
                data["control_mode"],
            )
        )
    if all_entities:
        async_add_entities(all_entities)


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
        # 热水器电源状态：关机 / 首帧未到时卫浴模式不可用
        self._heater_on: bool | None = None

    @property
    def available(self) -> bool:
        """热水器打开且控制通道可用时才允许切换卫浴模式."""
        if self._heater_on is not True:
            return False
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
        """更新当前模式并刷新可用性；关机时卫浴模式置灰."""
        refresh = False
        power = state.get("power")
        if isinstance(power, bool):
            self._heater_on = power
            refresh = True
        elif isinstance(power, (int, float)):
            self._heater_on = bool(power)
            refresh = True
        elif "switch" in state:
            self._heater_on = state.get("switch") == "打开"
            refresh = True

        name = state.get("bath_mode")
        if name in BATH_MODES.values():
            if self._attr_current_option != name:
                self._attr_current_option = name
                refresh = True
        elif name is not None:
            _LOGGER.debug("卫浴模式码不在已知范围：%s", name)
            if self._attr_current_option is not None:
                self._attr_current_option = None
                refresh = True
        elif "bath_mode" in state and self._attr_current_option is not None:
            # 回读为空：清空，避免显示过期档位
            self._attr_current_option = None
            refresh = True

        if refresh:
            self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """切换模式并下发；热水器关机时拒绝."""
        if self._heater_on is not True:
            reason = (
                "还没有收到热水器电源状态"
                if self._heater_on is None
                else "热水器处于关闭状态"
            )
            raise HomeAssistantError(f"{reason}，不能切换卫浴模式；请先打开热水器")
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

