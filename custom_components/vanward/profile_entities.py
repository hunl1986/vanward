"""档案驱动的通用实体：一个 JSON 字段 = 一个 switch / select / number / sensor.

这些实体不做品类判断，读写下标全部来自 ``device_profile.DeviceProfile``：

* 控制时先按 ``write_map`` 把最新回读数组重排成写数组，只改目标那一位；
* 下发优先走万和云 HTTP ``sendCtrlCommandToDevice``，失败自动回退 websocket；
* 回读统一来自 ``signal_state_update`` 里的 ``raw``（完整 Status 数组）。

写成功后由 ws 侧把这一位同步进本地回读并广播 ``signal_state_update``：
同一台设备的档案实体、档案传感器、云端状态传感器会一起刷新，
不会被操作的那个实体也能立即看到新状态；设备下一次推送再校正。
"""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import entity_unique_id
from .device_profile import DeviceProfile, ProfileField
from .mqtt_client import signal_connection_update, signal_state_update

_LOGGER = logging.getLogger(__name__)


class _ProfileEntityBase:
    """档案实体公共部分：订阅状态、读下标、写一位."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(
        self,
        hass,
        data: dict,
        entry_id: str,
        profile: DeviceProfile,
        field: ProfileField,
    ) -> None:
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self._profile = profile
        self._field = field
        self.ws_client = data.get("ws_client")
        # 电源沿用旧版 unique_id，升级后直接替换原来的「云端电源」实体，
        # 不会在注册表里留下两个都能写电源的开关。
        suffix = (
            "cloud_power"
            if field.key == "power"
            else f"profile_{profile.id}_{field.key}"
        )
        self._attr_unique_id = entity_unique_id(data["entry_data"], suffix)
        self._attr_device_info = data["device_info"]
        self._attr_name = field.name
        if field.icon:
            self._attr_icon = field.icon
        if not field.enabled_default:
            self._attr_entity_registry_enabled_default = False
        self._raw: list = []
        # 依赖开机的功能（照明 / 模式 / 风速 / 延时 …）要知道电源位
        power_field = profile.field_by_key("power")
        self._power_read = power_field.read if power_field is not None else None
        self._power_on_value = power_field.on_value if power_field is not None else 1
        self._power_on: bool | None = None

    @property
    def available(self) -> bool:
        """云端连接断开时置为不可用；声明了 requires_power 的功能还要设备开机.

        短暂断线由 ``ws_client.available`` 的宽限期兜住，避免实体在重连
        空档里闪成不可用。
        """
        if self.ws_client is None or not self.ws_client.available:
            return False
        if self._field.requires_power and self._power_on is not True:
            return False
        return True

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
        """保存回读数组（拷贝一份，允许本地乐观改一位）."""
        raw = state.get("raw")
        if not isinstance(raw, list):
            return
        self._raw = list(raw)
        if self._power_read is None:
            self._power_on = True
        else:
            value = self._read_raw(self._power_read)
            self._power_on = None if value is None else value == self._power_on_value
        if self._refresh_from_raw():
            self.async_write_ha_state()

    # ------------------------------------------------------------ 读写

    def _read_raw(self, index: int | None) -> int | None:
        """取回读数组某一位，越界 / 非数字返回 None."""
        try:
            index = int(index) if index is not None else None
        except (TypeError, ValueError, OverflowError):
            return None
        if index is None or index < 0 or index >= len(self._raw):
            return None
        try:
            # 云端偶尔把状态写成 "1.0" 这类浮点串，直接 int() 会失败
            return int(float(self._raw[index]))
        except (TypeError, ValueError, OverflowError):
            return None

    def _set_local_raw(self, index: int | None, value: int) -> None:
        """在本地副本上改一位，用于写成功后的即时反馈."""
        try:
            index = int(index) if index is not None else None
        except (TypeError, ValueError, OverflowError):
            return
        if index is None or index < 0:
            return
        if index >= 4096:
            _LOGGER.warning("%s 的回读下标 %s 过大，跳过本地回填", self._attr_name, index)
            return
        while len(self._raw) <= index:
            self._raw.append(0)
        self._raw[index] = int(value)

    async def _async_write(self, index: int | None, value: int) -> bool:
        """按档案整包下发一位（字段定义一起交给 ws，便于整帧校验）."""
        try:
            index = int(index) if index is not None else None
        except (TypeError, ValueError, OverflowError):
            index = None
        if index is None:
            _LOGGER.warning("%s 没有配置写下标，已忽略", self._attr_name)
            return False
        if self.ws_client is None:
            _LOGGER.warning("云端未连接，%s 未下发", self._attr_name)
            return False
        # 声明了 valid_values 的字段（烟机模式 / 风速 / 照明 / 延时）先挡住非法值
        if self._field.valid_values and value not in self._field.valid_values:
            _LOGGER.warning(
                "%s 的下发值 %s 不在允许值 %s 内，已拒绝",
                self._attr_name,
                value,
                self._field.valid_values,
            )
            return False
        ok = await self.ws_client.async_write_profile(
            self._profile, self._field, value
        )
        if not ok:
            _LOGGER.warning(
                "%s 下发失败：云端未连接，或还没收到设备状态（等几秒再试）",
                self._attr_name,
            )
        return ok

    def _profile_attributes(self) -> dict:
        """诊断属性：用的哪个档案、读写哪一位."""
        return {
            "profile": self._profile.id,
            "write_index": self._field.write,
            "read_index": self._field.read,
            "write_length": self._profile.write_length,
        }

    @property
    def extra_state_attributes(self) -> dict:
        """默认把档案下标挂在属性里，子类可扩展."""
        return self._profile_attributes()

    def _refresh_from_raw(self) -> bool:
        """回读变化后是否需要刷新界面，子类覆盖."""
        return True


class ProfileSwitch(_ProfileEntityBase, SwitchEntity):
    """档案开关：回读位等于 on_value 视为打开."""

    @property
    def is_on(self) -> bool | None:
        """当前开关状态.

        照明类字段的「开」在有些型号是 1、有些是 100、HO8B 还可能是 2，
        所以除精确匹配 on_value 外，只要回读非 0 也视为打开。
        """
        value = self._read_raw(self._field.read)
        if value is None:
            return None
        if value == self._field.on_value:
            return True
        if self._field.key == "light" and value != self._field.off_value:
            return True
        return False

    @property
    def extra_state_attributes(self) -> dict:
        """诊断属性."""
        return {**self._profile_attributes(), "on_value": self._field.on_value}

    async def async_turn_on(self, **kwargs) -> None:
        """打开."""
        await self._async_apply(self._field.on_value, True)

    async def async_turn_off(self, **kwargs) -> None:
        """关闭."""
        await self._async_apply(self._field.off_value, False)

    async def _async_apply(self, value: int, is_on: bool) -> None:
        if not await self._async_write(self._field.write, value):
            raise HomeAssistantError(
                f"{self._attr_name}下发失败：云端未连接、还没收到设备状态，"
                "或回读字段缺失/不在允许范围内；请等状态刷新后重试"
            )
        self._set_local_raw(self._field.read, value)
        self.async_write_ha_state()
        _LOGGER.info(
            "%s%s（档案 %s，写 %s = %s）",
            self._attr_name,
            "打开" if is_on else "关闭",
            self._profile.id,
            self._field.write,
            value,
        )


class ProfileSelect(_ProfileEntityBase, SelectEntity):
    """档案下拉：options 的显示名 -> 下发值."""

    def __init__(self, hass, data, entry_id, profile, field) -> None:
        """Initialize."""
        super().__init__(hass, data, entry_id, profile, field)
        self._attr_options = list(field.options)
        self._by_value = {value: label for label, value in field.options.items()}

    @property
    def current_option(self) -> str | None:
        """按回读值映射成显示名，未知值不猜."""
        value = self._read_raw(self._field.read)
        if value is None:
            return None
        return self._by_value.get(value)

    async def async_select_option(self, option: str) -> None:
        """切换选项."""
        if option not in self._field.options:
            raise HomeAssistantError(f"{self._attr_name}不认识选项 {option}")
        value = self._field.options[option]
        if not await self._async_write(self._field.write, value):
            raise HomeAssistantError(
                f"{self._attr_name}切换失败：云端未连接、还没收到设备状态，"
                "或回读字段缺失/不在允许范围内；请等状态刷新后重试"
            )
        self._set_local_raw(self._field.read, value)
        self.async_write_ha_state()
        _LOGGER.info(
            "%s 切换为 %s（档案 %s，写 %s = %s）",
            self._attr_name,
            option,
            self._profile.id,
            self._field.write,
            value,
        )


class ProfileNumber(_ProfileEntityBase, NumberEntity):
    """档案数值：设定温度、延时等."""

    def __init__(self, hass, data, entry_id, profile, field) -> None:
        """Initialize."""
        super().__init__(hass, data, entry_id, profile, field)
        if field.minimum is not None:
            self._attr_native_min_value = float(field.minimum)
        if field.maximum is not None:
            self._attr_native_max_value = float(field.maximum)
        # 档案只写 min 或只写 max 时，HA 的默认另一端可能倒挂；这里兜一层，
        # 避免一个写得不完整的 JSON 让整个平台装载失败。
        if self._attr_native_min_value > self._attr_native_max_value:
            self._attr_native_max_value = self._attr_native_min_value
        self._attr_native_step = float(field.step or 1)
        if field.unit:
            self._attr_native_unit_of_measurement = field.unit
        if field.device_class:
            try:
                self._attr_device_class = NumberDeviceClass(field.device_class)
            except ValueError:
                _LOGGER.warning("数值实体不认识的 device_class：%s", field.device_class)

    @property
    def native_value(self) -> float | None:
        """回读值按 scale 换算."""
        raw = self._read_raw(self._field.read)
        if raw is None:
            return None
        value = raw * self._field.scale
        if self._field.scale == 1:
            return int(raw)
        precision = self._field.precision
        return round(value, precision if precision is not None else 2)

    async def async_set_native_value(self, value: float) -> None:
        """把界面数值换算回原始码再下发."""
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            _LOGGER.warning("%s 收到非法数值 %r，已忽略", self._attr_name, value)
            return
        scale = self._field.scale or 1
        raw = int(round(number / scale))
        # min/max 是显示单位，要换算回原始码后再 clamp
        if self._field.minimum is not None:
            raw = max(raw, int(round(float(self._field.minimum) / scale)))
        if self._field.maximum is not None:
            raw = min(raw, int(round(float(self._field.maximum) / scale)))
        if not await self._async_write(self._field.write, raw):
            raise HomeAssistantError(
                f"{self._attr_name}设置失败：云端未连接、还没收到设备状态，"
                "或回读字段缺失/不在允许范围内；请等状态刷新后重试"
            )
        self._set_local_raw(self._field.read, raw)
        self.async_write_ha_state()
        _LOGGER.info(
            "%s 设为 %s（档案 %s，写 %s = %s）",
            self._attr_name,
            value,
            self._profile.id,
            self._field.write,
            raw,
        )


class ProfileSensor(_ProfileEntityBase, SensorEntity):
    """档案传感器：回读某一位，支持倍率与枚举文本."""

    def __init__(self, hass, data, entry_id, profile, field) -> None:
        """Initialize."""
        super().__init__(hass, data, entry_id, profile, field)
        if field.unit:
            self._attr_native_unit_of_measurement = field.unit
        if field.device_class:
            try:
                self._attr_device_class = SensorDeviceClass(field.device_class)
            except ValueError:
                _LOGGER.warning("传感器不认识的 device_class：%s", field.device_class)
        if field.state_class:
            try:
                self._attr_state_class = SensorStateClass(field.state_class)
            except ValueError:
                _LOGGER.warning("传感器不认识的 state_class：%s", field.state_class)

    @property
    def native_value(self):
        """回读值；有 value_map 时返回文本，否则返回换算后的数字."""
        raw = self._read_raw(self._field.read)
        if raw is None:
            return None
        if self._field.value_map:
            return self._field.value_map.get(raw, f"未知({raw})")
        value = raw * self._field.scale
        if self._field.scale == 1:
            return raw
        precision = self._field.precision
        return round(value, precision if precision is not None else 2)

    @property
    def extra_state_attributes(self) -> dict:
        """诊断属性：原始值方便对照 App 的 Status 数组."""
        return {
            **self._profile_attributes(),
            "raw_value": self._read_raw(self._field.read),
        }


class ProfileButton(_ProfileEntityBase, ButtonEntity):
    """档案按钮：写一次固定值（例如净水器冲洗）."""

    @property
    def extra_state_attributes(self) -> dict:
        """诊断属性."""
        return {
            **self._profile_attributes(),
            "press_value": self._field.press_value,
        }

    async def async_press(self) -> None:
        """按下：写 press_value，设备自己复位."""
        if not await self._async_write(self._field.write, self._field.press_value):
            raise HomeAssistantError(
                f"{self._attr_name}触发失败：云端未连接、还没收到设备状态，"
                "或回读字段缺失/不在允许范围内；请等状态刷新后重试"
            )
        _LOGGER.info(
            "%s 已触发（档案 %s，写 %s = %s）",
            self._attr_name,
            self._profile.id,
            self._field.write,
            self._field.press_value,
        )
