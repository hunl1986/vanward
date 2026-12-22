"""Sensor platform for Vanward Water Heater.

热水器：开关 / 设定温度 / 出水温度 / 进水温度 / 巡航 / 流量 / 耗水耗气 / 风机 / 通道。
其它设备（油烟机、灶具 …）：一个「云端状态」传感器，把云端 Status 数组
按下标拆成属性，方便对照 App 继续逆向。
"""
from __future__ import annotations

import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from . import DOMAIN, _is_lan_ip, entity_unique_id, iter_entry_devices
from .const import (
    CONF_ALIAS,
    CONF_DEVICE_TYPE,
    CONF_DEVICE_IP,
    CONF_FID,
    CONF_MODEL,
    CONTROL_MODE_LOCAL,
    MQTT_SENSOR_KEYS,
    MQTT_SENSOR_NAMES,
    mqtt_tail,
)
from .mqtt_client import signal_connection_update, signal_state_update
from .profile_entities import ProfileSensor

_LOGGER = logging.getLogger(__name__)

UNIT_CELSIUS = "°C"


def _number(value) -> float | None:
    """把状态里的数值安全转成 float；异常值不让传感器报错."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """为账号条目下的每台设备创建传感器."""
    entities = []
    for device_key, data in iter_entry_devices(hass, entry):
        entry_data = data["entry_data"]
        if not data.get("is_water_heater", True):
            entities.append(
                VanwardCloudStatusSensor(
                    hass,
                    device_key,
                    data["device_info"],
                    entry_data,
                )
            )
            profile = data.get("profile")
            if profile is not None:
                entities.extend(
                    ProfileSensor(hass, data, device_key, profile, item)
                    for item in profile.fields_for("sensor")
                )
            continue

        args = (hass, device_key, data["device_info"], entry_data)
        entities.extend(
            [
                VanwardSwitchSensor(*args),
                VanwardSetTempSensor(*args),
                VanwardCurrentTempSensor(*args),
                VanwardInletTempSensor(*args),
                VanwardCruiseModeSensor(*args),
                VanwardRealTimeWaterSensor(*args),
                VanwardTotalWaterSensor(*args),
                VanwardRealTimeGasSensor(*args),
                VanwardTotalGasSensor(*args),
                VanwardFanSensor(*args),
                VanwardChannelSensor(*args, control_mode=data["control_mode"]),
            ]
        )
        # 配了 MQTT 才显示这张「主题说明书」，挂在同一台设备下方便随时查
        if data.get("mqtt_client") is not None:
            entities.append(
                VanwardMqttTopicSensor(
                    hass,
                    device_key,
                    data["device_info"],
                    entry_data,
                    data.get("mqtt_topics") or {},
                )
            )
    if entities:
        async_add_entities(entities)


class VanwardBaseSensor(SensorEntity):
    """Base class for Vanward sensors."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    SUFFIX = "sensor"

    def __init__(self, hass, entry_id, device_info, entry_data):
        """Initialize base sensor."""
        self.hass = hass
        self._entry_id = entry_id
        self._attr_unique_id = entity_unique_id(entry_data, self.SUFFIX)
        self._attr_device_info = device_info

    @property
    def available(self) -> bool:
        """按当前控制通道判断可用性；拿不到条目信息时不误判."""
        data = getattr(self.hass, "data", {}).get(DOMAIN, {})
        if not isinstance(data, dict):
            return True
        info = data.get(self._entry_id)
        if not isinstance(info, dict):
            return True
        if info.get("control_mode") == CONTROL_MODE_LOCAL:
            local_client = info.get("local_client")
            return local_client is not None and local_client.available
        ws_client = info.get("ws_client")
        if ws_client is not None:
            return ws_client.available
        # 老配置没有 ws 时仍保留最后一次状态
        return True

    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added."""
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
        """控制通道变化时刷新 available；云端重连 / 本地超时都会走到这里."""
        self.async_write_ha_state()

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """Handle state update - override in subclasses."""
        raise NotImplementedError


class VanwardSwitchSensor(VanwardBaseSensor):
    """Switch status sensor."""

    _attr_name = "开关状态"
    _attr_icon = "mdi:power"
    SUFFIX = "kgzt"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = "关闭"

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = state.get("switch")
        if value:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardSetTempSensor(VanwardBaseSensor):
    """Set temperature sensor."""

    _attr_name = "设定温度"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UNIT_CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    SUFFIX = "sdwd"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = None

    @callback
    def _handle_state_update(self, state: dict) -> None:
        if "set_temp" in state:
            value = _number(state["set_temp"])
            if value is not None:
                self._attr_native_value = value
                self.async_write_ha_state()


class VanwardCurrentTempSensor(VanwardBaseSensor):
    """Current water temperature sensor."""

    _attr_name = "当前水温"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UNIT_CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    SUFFIX = "dqsw"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = None

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("current_temp"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardInletTempSensor(VanwardBaseSensor):
    """Inlet water temperature sensor."""

    _attr_name = "进水温度"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UNIT_CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    SUFFIX = "jswd"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = None

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("inlet_temp"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardCruiseModeSensor(VanwardBaseSensor):
    """Cruise mode sensor."""

    _attr_name = "巡航状态"
    _attr_icon = "mdi:water-pump"
    SUFFIX = "xhzt"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = None

    @callback
    def _handle_state_update(self, state: dict) -> None:
        if "cruise_mode" in state:
            self._attr_native_value = state["cruise_mode"]
            self.async_write_ha_state()


class VanwardRealTimeWaterSensor(VanwardBaseSensor):
    """Real-time water flow sensor (cloud Status[25])."""

    _attr_name = "实时水流量"
    _attr_device_class = getattr(SensorDeviceClass, "VOLUME_FLOW_RATE", None)
    _attr_native_unit_of_measurement = "L/min"
    _attr_state_class = SensorStateClass.MEASUREMENT
    SUFFIX = "sscs"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = 0

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("real_time_water"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardTotalWaterSensor(VanwardBaseSensor):
    """Total water consumption sensor."""

    _attr_name = "总耗水量"
    _attr_device_class = SensorDeviceClass.VOLUME
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    SUFFIX = "zhsl"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = 0

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("total_water"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardRealTimeGasSensor(VanwardBaseSensor):
    """Real-time gas consumption sensor."""

    _attr_name = "实时耗气"
    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_state_class = SensorStateClass.MEASUREMENT
    SUFFIX = "sshq"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = 0

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("real_time_gas"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardTotalGasSensor(VanwardBaseSensor):
    """Total gas consumption sensor."""

    _attr_name = "总耗气量"
    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    SUFFIX = "zhql"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = 0

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("total_gas"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardFanSensor(VanwardBaseSensor):
    """风机转速（本地协议 idx15）."""

    _attr_name = "风机转速"
    _attr_icon = "mdi:fan"
    _attr_native_unit_of_measurement = "RPM"
    _attr_state_class = SensorStateClass.MEASUREMENT
    SUFFIX = "fanspeed"

    def __init__(self, *args):
        super().__init__(*args)
        self._attr_native_value = None

    @callback
    def _handle_state_update(self, state: dict) -> None:
        value = _number(state.get("fan_rpm"))
        if value is not None:
            self._attr_native_value = value
            self.async_write_ha_state()


class VanwardChannelSensor(VanwardBaseSensor):
    """控制通道诊断（本地 / 云端）.

    这里显示的是条目里保存的「控制方式」，不是最近一帧状态来自哪条通道。
    云端控制但填了 IP / fId 时，集成仍会开本地 UDP 只做状态补充，状态帧
    的 source 会是 local；如果让 source 覆盖控制方式，界面就会在切到云端后
    很快跳回「本地控制」，看起来像切换失败。
    """

    _attr_name = "控制通道"
    _attr_icon = "mdi:lan-connect"
    SUFFIX = "channel"

    def __init__(self, *args, control_mode: str = "cloud"):
        """Initialize."""
        super().__init__(*args)
        self._local_mode = control_mode == CONTROL_MODE_LOCAL
        self._attr_native_value = "本地控制" if self._local_mode else "云端控制"
        entry_data = args[3] if len(args) > 3 else {}
        self._entry_data = entry_data
        self._state_source = ""

    @property
    def extra_state_attributes(self):
        """把 IP / fId、配置方式与最近状态来源一并显示."""
        has_local_identity = bool(self._entry_data.get(CONF_FID)) or _is_lan_ip(
            str(self._entry_data.get(CONF_DEVICE_IP) or "")
        )
        attrs = {
            "control_mode": "local" if self._local_mode else "cloud",
            "state_source": self._state_source or "未知",
            # 云端控制下仍可能用本地 UDP 补充状态，这不是控制方式被切回本地
            "local_state_supplement": (not self._local_mode) and has_local_identity,
            "device_ip": self._entry_data.get(CONF_DEVICE_IP) or "",
            "fid": self._entry_data.get(CONF_FID) or "",
        }
        return attrs

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """只更新「最近状态来源」属性，不覆盖条目里配置的控制方式."""
        source = state.get("source")
        if source and source != self._state_source:
            self._state_source = source
            self.async_write_ha_state()


class VanwardMqttTopicSensor(SensorEntity):
    """MQTT 主题说明书：配了 MQTT 时在设备页显示完整主题配置."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_name = "MQTT 主题"
    _attr_icon = "mdi:mqtt"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass, entry_id, device_info, entry_data, topics: dict):
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self._entry_data = entry_data
        self._topics = dict(topics or {})
        self._attr_unique_id = entity_unique_id(entry_data, "mqtt_topics")
        self._attr_device_info = device_info
        host = str(entry_data.get(CONF_HOST) or "")
        port = entry_data.get(CONF_PORT)
        self._attr_native_value = f"{host}:{port}" if host else "未配置"

    @property
    def extra_state_attributes(self) -> dict:
        """完整主题清单：中文名对完整主题，命令、状态、发现一次看全."""
        topics = self._topics
        tail = mqtt_tail(self._entry_data)
        sensor_states = {
            MQTT_SENSOR_NAMES[key]: topics.get(f"sensor_{key}", "")
            for key in MQTT_SENSOR_KEYS
        }
        sensor_discovery = {
            MQTT_SENSOR_NAMES[key]: (
                f"homeassistant/sensor/wanghe_sensor_{key}_{tail}/config"
            )
            for key in MQTT_SENSOR_KEYS
        }
        climate_discovery = f"homeassistant/climate/wanghe_{tail}/config"

        # 按「名称：主题」逐行列好，设备页直接照抄即可
        lines = [
            f"MQTT 服务器：{self._attr_native_value}",
            f"主题尾号：{tail}",
            f"目标温度（命令）：{topics.get('temp_cmd', '')}",
            f"目标温度（状态）：{topics.get('temp_state', '')}",
            f"开关（命令）：{topics.get('mode_cmd', '')}",
            f"开关（状态）：{topics.get('mode_state', '')}",
            f"38℃快捷（命令）：{topics.get('switch_38', '')}",
            f"42℃快捷（命令）：{topics.get('switch_42', '')}",
        ]
        for key in MQTT_SENSOR_KEYS:
            name = MQTT_SENSOR_NAMES[key]
            lines.append(f"{name}（状态）：{sensor_states[name]}")
            lines.append(f"{name}（发现）：{sensor_discovery[name]}")
        lines.append(f"温控面板（发现）：{climate_discovery}")

        return {
            "broker": self._attr_native_value,
            "topic_suffix": tail,
            "主题清单": lines,
            "temperature_command_topic": topics.get("temp_cmd", ""),
            "temperature_state_topic": topics.get("temp_state", ""),
            "mode_command_topic": topics.get("mode_cmd", ""),
            "mode_state_topic": topics.get("mode_state", ""),
            "switch_command_topics": {
                "38℃": topics.get("switch_38", ""),
                "42℃": topics.get("switch_42", ""),
            },
            "sensor_state_topics": sensor_states,
            "sensor_discovery_topics": sensor_discovery,
            "subscribed_topics": [
                topics.get("temp_cmd", ""),
                topics.get("mode_cmd", ""),
                topics.get("switch_38", ""),
                topics.get("switch_42", ""),
            ],
            "discovery_topics": [climate_discovery, *sensor_discovery.values()],
            "legacy_cleanup": "升级时自动清空旧固定主题的 retained 发现配置",
            "note": "每台设备的主题都带 DeviceId 末 6 位，多台同时开 MQTT 互不覆盖",
        }


class VanwardCloudStatusSensor(SensorEntity):
    """非热水器设备的云端状态展示：状态数组按下标拆进属性."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_name = "云端状态"
    _attr_icon = "mdi:cloud-question"

    def __init__(self, hass, entry_id, device_info, entry_data):
        """Initialize."""
        self.hass = hass
        self._entry_id = entry_id
        self._attr_unique_id = entity_unique_id(entry_data, "cloud_status")
        self._attr_device_info = device_info
        self._entry_data = entry_data
        self._attr_native_value = "等待云端数据"
        self._raw: list = []
        self._online = False

    async def async_added_to_hass(self) -> None:
        """Subscribe to state updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_state_update(self._entry_id), self._handle_state_update
            )
        )

    @callback
    def _handle_state_update(self, state: dict) -> None:
        """保存原始数组并刷新；允许只带 online 的离线通知."""
        changed = False
        raw = state.get("raw")
        if isinstance(raw, list) and raw:
            values: list[int] = []
            for value in raw:
                if not isinstance(value, (int, float)):
                    # 保留位置，非数字按 0 展示；否则后面的 status_N 会整体错位
                    values.append(0)
                    continue
                try:
                    values.append(int(value))
                except (ValueError, OverflowError):
                    # NaN / inf 之类的异常数值按 0 展示，别让传感器整个报错
                    values.append(0)
            if values != self._raw:
                self._raw = values
                changed = True
        if "online" in state:
            online = bool(state.get("online"))
            if online != self._online:
                changed = True
            self._online = online
            self._attr_native_value = "在线" if self._online else "离线"
        # 以前只在收到 online 时刷新，纯 raw 变化（同一条连接内设备上报）
        # 会让 status_N 属性一直停在旧值。
        if changed:
            self.async_write_ha_state()

    @property
    def extra_state_attributes(self):
        """云端内容：原始数组 + 按下标展开的字段."""
        attrs = {
            "device_type": self._entry_data.get(CONF_DEVICE_TYPE) or "",
            "model": self._entry_data.get(CONF_MODEL) or "",
            "alias": self._entry_data.get(CONF_ALIAS) or "",
            "device_id": self._entry_data.get("device_id") or "",
            "status_count": len(self._raw),
            "status": list(self._raw),
        }
        for index, value in enumerate(self._raw[:40]):
            attrs[f"status_{index}"] = value
        return attrs
