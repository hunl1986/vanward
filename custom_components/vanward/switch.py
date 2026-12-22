"""Switch platform.

热水器：功能位开关（单巡航 / 水增压）。
本地通道直接改功能标志位（长数组 idx2）：单巡航 bit0（0x80）、水增压 bit2（0x20）。
云端通道改零冷水字节：单巡航 bit7（0x80）、水增压 bit5（0x20），低 4 位保留模式。

非热水器（油烟机 / 灶具 / 洗碗机等）：

* 命中档案（``profiles/*.json``）的品类，按档案建开关（电源 / 分层洗 …）；
* 没有档案的品类退回「云端电源」开关，在完整状态数组上按下标写开 / 关值
  （下标与开 / 关值可在集成「配置」里改）。
"""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import entity_unique_id, iter_entry_devices
from .const import (
    CONF_IS_WATER_HEATER,
    CONF_POWER_INDEX,
    CONF_POWER_OFF_VALUE,
    CONF_POWER_ON_VALUE,
    CONTROL_MODE_LOCAL,
    DEFAULT_POWER_INDEX,
    DEFAULT_POWER_OFF_VALUE,
    DEFAULT_POWER_ON_VALUE,
    RANGE_HOOD_DELAY_INDEX,
    RANGE_HOOD_LIGHT_INDEX,
    is_range_hood,
)
from .mqtt_client import signal_connection_update, signal_state_update
from .profile_entities import ProfileSwitch
from .vanward_local import FLAG_BOOST, FLAG_SINGLE_CRUISE

_LOGGER = logging.getLogger(__name__)


def _safe_int(value, default: int) -> int:
    """配置里手改坏的下标 / 值不要拖垮整个平台."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """为账号条目下的每台设备创建开关."""
    all_entities = []
    for device_key, data in iter_entry_devices(hass, entry):
        entry_data = data["entry_data"]
        if not bool(entry_data.get(CONF_IS_WATER_HEATER, True)):
            profile = data.get("profile")
            if profile is not None:
                entities = [
                    ProfileSwitch(hass, data, device_key, profile, item)
                    for item in profile.fields_for("switch")
                ]
            else:
                entities = [VanwardCloudPowerSwitch(hass, data, device_key)]
            if is_range_hood(entry_data) and profile is None:
                entities.extend(
                    [
                        VanwardRangeHoodSwitch(
                            hass, data, device_key, name="照明",
                            suffix="hood_light", index=RANGE_HOOD_LIGHT_INDEX,
                            field="light", icon="mdi:lightbulb",
                        ),
                        VanwardRangeHoodSwitch(
                            hass, data, device_key, name="延时关机",
                            suffix="hood_delay", index=RANGE_HOOD_DELAY_INDEX,
                            field="delay", icon="mdi:timer-outline",
                        ),
                    ]
                )
            all_entities.extend(entities)
            continue

        args = (
            hass,
            data["ws_client"],
            data["local_client"],
            data["device_info"],
            entry_data,
            device_key,
            data["control_mode"],
        )
        all_entities.extend(
            [
                VanwardFlagSwitch(*args, name="单巡航", suffix="single_cruise", mask=FLAG_SINGLE_CRUISE, icon="mdi:speedometer"),
                VanwardFlagSwitch(*args, name="水增压", suffix="boost", mask=FLAG_BOOST, icon="mdi:water-pump"),
            ]
        )
    if all_entities:
        async_add_entities(all_entities)


class VanwardFlagSwitch(SwitchEntity):
    """读功能标志位的开关."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(
        self,
        hass,
        ws_client,
        local_client,
        device_info,
        entry_data,
        entry_id,
        control_mode,
        name: str,
        suffix: str,
        mask: int,
        icon: str,
    ) -> None:
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self.ws_client = ws_client
        self.local_client = local_client
        self._local_mode = control_mode == CONTROL_MODE_LOCAL
        self._mask = mask
        self._suffix = suffix
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = entity_unique_id(entry_data, suffix)
        self._attr_device_info = device_info
        self._attr_is_on = False
        # 热水器电源状态：关闭时单巡航 / 水增压不允许打开，避免顺手把
        # 整台热水器一起开机。None 表示还没收到首帧。
        self._heater_on: bool | None = None

    @property
    def available(self) -> bool:
        """本地看 UDP 监听，云端看 websocket 连接；热水器关闭时置灰."""
        if self._local_mode:
            connected = self.local_client is not None and self.local_client.available
        elif self.ws_client is not None:
            connected = self.ws_client.available
        else:
            connected = False
        if not connected:
            return False
        # 水增压必须热水器开机后才能使用：关机 / 首帧未到时整体置灰，
        # 即使上一次水增压还留着重开状态，也不允许在关机态操作。
        if self._suffix == "boost":
            return self._heater_on is True
        # 单巡航已经打开的仍保持可操作，方便在关机前手动关掉；
        # 关闭状态只有确认热水器开着才可用，首帧未到 / 热水器关机都置灰，
        # 避免点一下把热水器一起带开机。
        return self._attr_is_on or self._heater_on is True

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
        """按功能位刷新开关状态；云端单巡航/水增压在巡航字，不在 flags."""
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

        value: bool | None = None
        if state.get("source") == "cloud" and "cruise_mode_code" in state:
            try:
                code = int(state.get("cruise_mode_code") or 0)
            except (TypeError, ValueError, OverflowError):
                code = None
            if code is not None:
                if self._suffix == "single_cruise":
                    value = bool(code & FLAG_SINGLE_CRUISE)
                else:
                    value = bool(code & FLAG_BOOST)
        else:
            flags = state.get("flags")
            if flags is not None:
                try:
                    value = bool(int(flags) & self._mask)
                except (TypeError, ValueError, OverflowError):
                    value = None
        if value is not None:
            # 即使值没变也要写一次：设备首包到达通常晚于实体创建，
            # 这一步同时让 available 从“登录前的不可用”刷新回来。
            self._attr_is_on = value
            refresh = True
        if refresh:
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        """打开."""
        await self._async_apply(True)

    async def async_turn_off(self, **kwargs) -> None:
        """关闭."""
        await self._async_apply(False)

    async def _async_apply(self, on: bool) -> None:
        if self._suffix == "boost" and self._heater_on is not True:
            # 水增压是热水器开机后的功能：关机态连关闭也不允许操作，
            # 避免通过服务 / 自动化绕过界面置灰。
            reason = (
                "还没有收到热水器电源状态"
                if self._heater_on is None
                else "热水器处于关闭状态"
            )
            raise HomeAssistantError(f"{reason}，{self._attr_name}不可使用；请先打开热水器")
        if on and self._heater_on is not True:
            # 单巡航是热水器开机后的功能；关机态下发会被固件
            # 当成「先开机再设置」，表现就是点开关把热水器一起打开。
            reason = (
                "还没有收到热水器电源状态"
                if self._heater_on is None
                else "热水器处于关闭状态"
            )
            raise HomeAssistantError(
                f"{reason}，不能打开{self._attr_name}；请先打开热水器"
            )
        if self._local_mode:
            if self.local_client is None:
                _LOGGER.warning("本地通道未启动，%s 未下发", self._attr_name)
                return
            ok = await self.local_client.async_set_flag(self._mask, on)
        else:
            if self.ws_client is None:
                _LOGGER.warning("云端未连接，%s 未下发", self._attr_name)
                return
            if self._mask == FLAG_SINGLE_CRUISE:
                ok = await self.ws_client.async_set_single_cruise(on)
            else:
                ok = await self.ws_client.async_set_boost(on)
        if not ok:
            _LOGGER.warning(
                "%s%s失败：设备未连接或还没收到状态",
                self._attr_name,
                "打开" if on else "关闭",
            )
            return
        _LOGGER.info("%s%s（%s）", self._attr_name, "打开" if on else "关闭",
                     "本地" if self._local_mode else "云端")


class VanwardCloudPowerSwitch(SwitchEntity):
    """非热水器的云端电源开关：在完整状态数组上按下标写开 / 关值."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(self, hass, data: dict, entry_id: str = "") -> None:
        """Initialize."""
        entry_data = data["entry_data"]
        self.hass = hass
        self._entry_id = entry_id
        self.ws_client = data["ws_client"]
        self._index = max(
            0,
            min(
                63,
                _safe_int(
                    entry_data.get(CONF_POWER_INDEX, DEFAULT_POWER_INDEX),
                    DEFAULT_POWER_INDEX,
                ),
            ),
        )
        self._on_value = max(
            0,
            min(
                255,
                _safe_int(
                    entry_data.get(CONF_POWER_ON_VALUE, DEFAULT_POWER_ON_VALUE),
                    DEFAULT_POWER_ON_VALUE,
                ),
            ),
        )
        self._off_value = max(
            0,
            min(
                255,
                _safe_int(
                    entry_data.get(CONF_POWER_OFF_VALUE, DEFAULT_POWER_OFF_VALUE),
                    DEFAULT_POWER_OFF_VALUE,
                ),
            ),
        )
        self._range_hood = is_range_hood(entry_data)
        self._attr_name = "云端电源"
        self._attr_icon = "mdi:power"
        self._attr_unique_id = entity_unique_id(entry_data, "cloud_power")
        self._attr_device_info = data["device_info"]
        self._attr_is_on = None

    @property
    def available(self) -> bool:
        """云端连接断开时置为不可用."""
        return self.ws_client is not None and self.ws_client.available

    @property
    def extra_state_attributes(self) -> dict:
        """把用到的下标和值暴露出来，方便在开发者工具里核对."""
        return {
            "状态下标": self._index,
            "开值": self._on_value,
            "关值": self._off_value,
            "控制方式": "烟机短控制帧" if self._range_hood else "云端整包状态回传",
        }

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

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """从完整状态数组里读出电源位."""
        raw = state.get("raw")
        if not raw or self._index >= len(raw):
            # 数组还没到 / 本机状态不够长：不要继续显示上一次的开关状态
            if self._attr_is_on is not None:
                self._attr_is_on = None
                self.async_write_ha_state()
            return
        try:
            value = int(raw[self._index])
        except (TypeError, ValueError, OverflowError):
            if self._attr_is_on is not None:
                self._attr_is_on = None
                self.async_write_ha_state()
            return
        is_on = value == self._on_value
        if is_on != self._attr_is_on:
            self._attr_is_on = is_on
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        """打开."""
        await self._async_apply(self._on_value, "打开")

    async def async_turn_off(self, **kwargs) -> None:
        """关闭."""
        await self._async_apply(self._off_value, "关闭")

    async def _async_apply(self, value: int, action: str) -> None:
        if self.ws_client is None:
            _LOGGER.warning("云端未连接，%s 未下发", self._attr_name)
            return
        if self._range_hood:
            ok = await self.ws_client.async_set_range_hood_power(
                value == self._on_value
            )
        else:
            ok = await self.ws_client.async_set_status_index(self._index, value)
        if ok:
            self._attr_is_on = value == self._on_value
            self.async_write_ha_state()
            _LOGGER.info("%s%s（云端下标 %s = %s）", self._attr_name, action, self._index, value)
        else:
            _LOGGER.warning(
                "%s%s失败：云端未连接或还没收到设备状态", self._attr_name, action
            )


class VanwardRangeHoodSwitch(SwitchEntity):
    """烟机功能开关（照明 / 延时关机），走 10 项短控制帧."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(
        self,
        hass,
        data: dict,
        entry_id: str,
        *,
        name: str,
        suffix: str,
        index: int,
        field: str,
        icon: str,
    ) -> None:
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self.ws_client = data["ws_client"]
        self._index = index
        self._field = field
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = entity_unique_id(data["entry_data"], suffix)
        self._attr_device_info = data["device_info"]
        self._attr_is_on = None
        # 烟机电源状态：关机 / 首帧未到时照明、延时不可用
        self._hood_on: bool | None = None

    @property
    def available(self) -> bool:
        """云端已连接且烟机开着时才允许操作照明 / 延时."""
        if self.ws_client is None or not self.ws_client.available:
            return False
        return self._hood_on is True

    @property
    def extra_state_attributes(self) -> dict:
        """暴露回读下标，方便核对."""
        return {"状态下标": self._index, "控制方式": "烟机短控制帧"}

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

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """按完整状态数组刷新开关."""
        refresh = False
        raw = state.get("raw")
        if isinstance(raw, list) and len(raw) > 1:
            try:
                power = bool(int(raw[1]))
            except (TypeError, ValueError, OverflowError):
                power = None
            if power != self._hood_on:
                self._hood_on = power
                refresh = True
        if not raw or self._index >= len(raw):
            # 数组还没到 / 不够长：清空，避免显示上一次的开关状态
            if self._attr_is_on is not None:
                self._attr_is_on = None
                refresh = True
        else:
            try:
                is_on = bool(int(raw[self._index]))
            except (TypeError, ValueError, OverflowError):
                is_on = None
            if is_on != self._attr_is_on:
                self._attr_is_on = is_on
                refresh = True
        if refresh:
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        """打开."""
        await self._async_apply(1)

    async def async_turn_off(self, **kwargs) -> None:
        """关闭."""
        await self._async_apply(0)

    async def _async_apply(self, value: int) -> None:
        if self._hood_on is not True:
            raise HomeAssistantError("烟机处于关闭状态，请先打开电源再操作")
        if self.ws_client is None:
            raise HomeAssistantError("云端未连接")
        ok = await self.ws_client.async_set_range_hood(**{self._field: value})
        if ok:
            self._attr_is_on = bool(value)
            self.async_write_ha_state()
            _LOGGER.info("%s%s（烟机短控制帧）", self._attr_name, "打开" if value else "关闭")
        else:
            _LOGGER.warning("%s下发失败：云端未连接或还没收到状态", self._attr_name)
