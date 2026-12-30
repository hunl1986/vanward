"""离线自测：不连 HA / 不连网 / 不连设备，验证 1.3.2 的整条流程.

覆盖：
1. 本地协议帧编解码（6 字节头 / 纯 JSON 两种）；
2. 长数组 -> 短控制数组、状态解析、温度档位、广播地址；
3. 设备品类识别（热水器 / 油烟机 …）与下拉框文字；
4. 四屏向导：登录 -> 全部设备 + 控制方式 -> 本地 IP -> MQTT -> 创建条目；
5. 非热水器 + 本地控制的拦截、IP 格式校验、无应答拦截与「强制保存」；
6. 本地客户端下发：关机态先开机、短数组内容、连发 3 次、多设备防串台；
7. 云端设备信息里的 IP 提取、云端状态里带 raw；
8. 云端整包写状态、烟机短控制帧、非热水器电源映射；
9. 信号按条目隔离、实体可用性、MQTT 主题按设备区分。
"""
import asyncio
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

ROOT = Path(r"G:\智能家居集成\万和集成\custom_components\vanward")
PASS, FAIL = [], []
PWD = "password"  # homeassistant.const.CONF_PASSWORD 的字面量


def mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name + ("" if cond else f" -> {extra}"))


# ---------------- 桩：voluptuous ----------------
class _Marker:
    def __init__(self, key, default=None, has_default=False):
        self.key, self.default, self.has_default = key, default, has_default

    def __hash__(self):
        return hash(self.key)


class Required(_Marker):
    def __init__(self, key, default=None):
        super().__init__(key, default, default is not None)


class Optional(_Marker):
    def __init__(self, key, default=None):
        super().__init__(key, default, default is not None)


class In:
    def __init__(self, container):
        self.container = container


class Coerce:
    """桩：只记录目标类型，测试里不真正转换."""

    def __init__(self, target=int):
        self.target = target


class Schema:
    def __init__(self, schema):
        self.schema = schema


mod("voluptuous", Schema=Schema, Required=Required, Optional=Optional, In=In, Coerce=Coerce)


# ---------------- 桩：homeassistant ----------------
class HomeAssistantError(Exception):
    pass


class _FakeConfigFlowBase:
    def __init__(self):
        self.hass = None
        self.context = {}

    def __init_subclass__(cls, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)
        cls.domain = domain

    def async_show_form(self, step_id, data_schema=None, errors=None, description_placeholders=None):
        return {
            "type": "form",
            "step_id": step_id,
            "errors": errors or {},
            "placeholders": description_placeholders or {},
            "schema": data_schema,
        }

    def async_create_entry(self, title, data):
        return {"type": "create_entry", "title": title, "data": data}

    def async_abort(self, reason, description_placeholders=None):
        return {
            "type": "abort",
            "reason": reason,
            "placeholders": description_placeholders or {},
        }

    async def async_set_unique_id(self, unique_id):
        self._unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        pass

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeOptionsFlowBase:
    def __init__(self, entry=None):
        self._entry_arg = entry
        self.hass = None

    @property
    def config_entry(self):
        return getattr(self, "_entry", None)

    def async_show_form(self, step_id, data_schema=None, errors=None, description_placeholders=None):
        return {
            "type": "form",
            "step_id": step_id,
            "errors": errors or {},
            "placeholders": description_placeholders or {},
            "schema": data_schema,
        }

    def async_create_entry(self, title, data):
        return {"type": "create_entry", "title": title, "data": data}


Platform = types.SimpleNamespace(CLIMATE="climate", SENSOR="sensor", BUTTON="button", SELECT="select", SWITCH="switch", NUMBER="number")

mod("homeassistant")
mod(
    "homeassistant.const",
    CONF_HOST="host",
    CONF_NAME="name",
    CONF_PASSWORD="password",
    CONF_PORT="port",
    CONF_USERNAME="username",
    Platform=Platform,
    UnitOfVolume=types.SimpleNamespace(CUBIC_METERS="m³"),
)
mod("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
mod("homeassistant.data_entry_flow", FlowResult=dict)
mod("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
mod("homeassistant.helpers")
mod("homeassistant.helpers.typing", ConfigType=dict)
mod("homeassistant.helpers.config_validation", port=lambda v: int(v), empty_config_schema=lambda d: {})
mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: None)
mod("homeassistant.helpers.dispatcher", async_dispatcher_send=lambda *a, **k: None,
    async_dispatcher_connect=lambda *a, **k: (lambda: None))
mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
ADMIN_SERVICE_CALLS = []


def _fake_register_admin_service(hass, domain, service, service_func, schema=None):
    """替身：记录管理员服务注册，验证用的是 helpers.service 的模块级函数."""
    ADMIN_SERVICE_CALLS.append((domain, service, service_func, schema))
    return None


mod(
    "homeassistant.helpers.service",
    async_register_admin_service=_fake_register_admin_service,
)
mod(
    "homeassistant.helpers.entity",
    EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"),
)
mod(
    "homeassistant.helpers.selector",
    TextSelector=lambda config=None: ("text_selector", config),
    TextSelectorConfig=lambda **kwargs: kwargs,
    TextSelectorType=types.SimpleNamespace(PASSWORD="password", TEXT="text"),
    SelectSelector=lambda config=None: ("select_selector", config),
    SelectSelectorConfig=lambda **kwargs: types.SimpleNamespace(**kwargs),
    SelectOptionDict=lambda **kwargs: kwargs,
)
mod("homeassistant.config_entries", ConfigFlow=_FakeConfigFlowBase, ConfigEntry=object,
    OptionsFlow=_FakeOptionsFlowBase)
mod("homeassistant.components")
mod("homeassistant.components.switch", SwitchEntity=object)
class _EnumStub(types.SimpleNamespace):
    """桩：既当枚举取属性，又能在实例化时原样返回字符串."""

    def __call__(self, value):
        return value


mod(
    "homeassistant.components.sensor",
    SensorEntity=object,
    SensorDeviceClass=_EnumStub(
        TEMPERATURE="temperature", VOLUME="volume", GAS="gas",
        PRESSURE="pressure", HUMIDITY="humidity",
    ),
    SensorStateClass=_EnumStub(MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"),
)
# 1.4.0 新增：档案实体会用到 select / number / button 三个平台
mod("homeassistant.components.select", SelectEntity=object)
mod("homeassistant.components.number", NumberEntity=object, NumberMode=types.SimpleNamespace(AUTO="auto", BOX="box", SLIDER="slider"), NumberDeviceClass=_EnumStub(TEMPERATURE="temperature"))
mod("homeassistant.components.button", ButtonEntity=object)


class _FakeClient:
    def __init__(self, *a, **k):
        pass


class WSMsgType:
    BINARY = 2
    CLOSED = 8
    CLOSING = 9
    ERROR = 1


mod(
    "aiohttp",
    ClientTimeout=_FakeClient,
    ClientSession=_FakeClient,
    ClientWebSocketResponse=_FakeClient,
    ClientError=type("ClientError", (Exception,), {}),
    ClientSSLError=type("ClientSSLError", (Exception,), {}),
    ClientConnectorCertificateError=type("ClientConnectorCertificateError", (Exception,), {}),
    WSMsgType=WSMsgType,
)


class _FakeMqttClient:
    def __init__(self, *a, **k):
        pass

    def username_pw_set(self, *a, **k):
        pass

    def connect_async(self, *a, **k):
        pass

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


mod("paho", mqtt=mod("paho.mqtt", client=mod(
    "paho.mqtt.client", Client=_FakeMqttClient,
    CallbackAPIVersion=types.SimpleNamespace(VERSION1=1),
)))

# ---------------- 加载集成模块 ----------------
pkg = types.ModuleType("vw")
pkg.__path__ = [str(ROOT)]
sys.modules["vw"] = pkg
mod("vw.mqtt_client", signal_state_update=lambda entry_id: f"state_{entry_id}",
    signal_connection_update=lambda entry_id: f"conn_{entry_id}",
    signal_command_received=lambda entry_id: f"cmd_{entry_id}", MQTTClient=object)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


const = load("vw.const", ROOT / "const.py")
local = load("vw.vanward_local", ROOT / "vanward_local.py")
ws = load("vw.vanward_ws", ROOT / "vanward_ws.py")
cf = load("vw.config_flow", ROOT / "config_flow.py")
MODE_CLOUD = const.CONTROL_MODE_CLOUD
MODE_LOCAL = const.CONTROL_MODE_LOCAL

# __init__.py 要按包加载，才能测平台分流和通用写状态服务
_spec = importlib.util.spec_from_file_location(
    "vw", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
core = importlib.util.module_from_spec(_spec)
sys.modules["vw"] = core
_spec.loader.exec_module(core)

switch_mod = load("vw.switch", ROOT / "switch.py")
sensor_mod = load("vw.sensor", ROOT / "sensor.py")
select_mod = load("vw.select", ROOT / "select.py")
button_mod = load("vw.button", ROOT / "button.py")
state_mod = load("vw.state_store", ROOT / "state_store.py")
mqtt_mod = load("vw.mqtt_client_real", ROOT / "mqtt_client.py")
profile_mod = load("vw.device_profile", ROOT / "device_profile.py")
profile_entities = load("vw.profile_entities", ROOT / "profile_entities.py")

# ================================================================ 1. 帧编解码
frame = local.encode_frame(local.FRAME_CONTROL, {"fId": "abc", "Status": [0, 1, 48]}, token=7)
check("1-1 帧头 6 字节", len(frame) - len('{"fId":"abc","Status":[0,1,48]}') == 6, len(frame))
kind, token, payload = local.decode_frame(frame)
check("1-2 类型解析", kind == local.FRAME_CONTROL, kind)
check("1-3 令牌解析", token == 7, token)
check("1-4 负载解析", payload.get("fId") == "abc" and payload["Status"] == [0, 1, 48], payload)

kind2, _t, payload2 = local.decode_frame(b'{"fId":"x","Status":[1,2]}\r\n')
check("1-5 纯 JSON 兼容", payload2.get("fId") == "x" and kind2 == -1, (kind2, payload2))
check("1-6 垃圾数据不抛异常", local.decode_frame(b"\x00\x01\x02") == (-1, 0, {}), local.decode_frame(b"\x00\x01\x02"))

# ================================================================ 2. 状态解析
LONG = [0, 1, 176, 42, 23, 0, 17, 0, 0, 0, 44, 2, 3, 73, 16, 2256,
        566, 169, 0, 0, 38, 0, 0, 1, 0, 30, 18, 0, 16, 12, 0, 0, 0, 0, 1] + [0] * 12
state = local.parse_status(LONG)
check("2-1 开关", state["switch"] == "打开", state["switch"])
check("2-2 设定温度", state["set_temp"] == 42, state["set_temp"])
check("2-3 出水温度(idx10)", state["current_temp"] == 44, state["current_temp"])
check("2-4 进水温度(idx14)", state["inlet_temp"] == 16, state["inlet_temp"])
check("2-5 流量 ×0.1", state["real_time_water"] == 7.3, state["real_time_water"])
check("2-6 总耗水量 ×0.1", state["total_water"] == 56.6, state["total_water"])
check("2-7 风机转速", state["fan_rpm"] == 2256, state["fan_rpm"])
check("2-8 卫浴模式 17=洗漱", state["bath_mode"] == "洗漱", state["bath_mode"])
check("2-9 巡航 1=预约", state["cruise_mode"] == "预约", state["cruise_mode"])
check("2-10 功能位文字", "单巡航" in state["flags_text"] and "水增压" in state["flags_text"], state["flags_text"])
check("2-11 运行位：通水+风扇+龙头", state["water_flow"] and state["fan_running"] and state["tap_water"], state["run_flags"])
check("2-12 带 raw 与来源", state["raw"] == LONG and state["source"] == "local", state["source"])

short = local.build_short_status(LONG, {local.SHORT_TEMP: 45})
check("2-13 短数组 9 项", len(short) == 9, short)
check("2-14 短数组拷贝开关/功能位/模式", short[1] == 1 and short[2] == 176 and short[6] == 17, short)
check("2-15 短数组改温度", short[3] == 45, short)
check("2-16 短数组巡航位来自 idx34", short[7] == 1, short)
check("2-17 短数组不含实时传感值", short[4] == 0 and short[8] == 0, short)

check("2-18 温度 45 合法", local.temperature_allowed(45))
check("2-19 温度 49 非法", not local.temperature_allowed(49))
check("2-20 温度 50 合法", local.temperature_allowed(50))
check("2-21 广播地址", local.broadcast_address("192.168.1.11") == "192.168.1.255", local.broadcast_address("192.168.1.11"))

# ================================================================ 3. 设备品类
HEATER = {
    const.CONF_DEVICE_ID: "e1f9a12c32bd479c931089662346e4e0",
    const.CONF_ALIAS: "客卫热水器",
    const.CONF_MODEL: "JSLQ27-LS5W16",
    const.CONF_SERIES: "LS5",
    const.CONF_SW_VERSION: "1.0.3",
    const.CONF_DEVICE_TYPE: "燃气热水器",
    const.CONF_DEVICE_IP: "192.168.1.11",
    "online": True,
    "status": [],
}
HOOD = {
    const.CONF_DEVICE_ID: "aabbccddeeff00112233445566778899",
    const.CONF_ALIAS: "厨房烟机",
    const.CONF_MODEL: "CXW-260-J516",
    const.CONF_SERIES: "J5",
    const.CONF_SW_VERSION: "1.0.0",
    const.CONF_DEVICE_TYPE: "吸油烟机",
    "online": False,
    "status": [],
}
LEGACY = {
    const.CONF_DEVICE_ID: "00001111222233334444555566667777",
    const.CONF_ALIAS: "",
    const.CONF_MODEL: "JSQ30-16",
    const.CONF_SERIES: "",
    const.CONF_SW_VERSION: "",
    const.CONF_DEVICE_TYPE: "",
    "online": True,
    "status": [],
}
check("3-1 热水器识别", cf.is_water_heater(HEATER))
check("3-2 油烟机识别", cf.device_kind(HOOD) == "抽油烟机", cf.device_kind(HOOD))
check("3-3 油烟机不是热水器", not cf.is_water_heater(HOOD))
check("3-4 类型为空按热水器兜底", cf.is_water_heater(LEGACY), cf.device_kind(LEGACY))
check("3-5 下拉文字带别名/品类/型号/在线", all(
    part in cf._device_label(HEATER) for part in ("客卫热水器", "热水器", "JSLQ27-LS5W16", "在线")
), cf._device_label(HEATER))
check("3-6 无别名兜底", cf._device_label(LEGACY).startswith("未命名设备"), cf._device_label(LEGACY))

# ================================================================ 4. 向导流程
FAKE_ACCOUNT = {
    const.CONF_UUID: "uuid-1234",
    const.CONF_TOKEN: "token-5678",
    const.CONF_WS_DOMAIN: "rubyusercomet.vanward.com",
    "mobile": "13800000000",
}


async def fake_login(hass, mobile, password):
    if password == "wrong":
        raise ws.VanwardAuthError("登录失败,账号或密码错误")
    return dict(FAKE_ACCOUNT)


async def fake_fetch(hass, uuid, token, domain):
    return [dict(HEATER), dict(HOOD), dict(LEGACY)]


cf.async_login = fake_login
cf.async_fetch_devices = fake_fetch
cf.discover_devices = lambda ip_hint="", timeout=6.0: [{"ip": "192.168.1.11", "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG}]
cf.probe_device = lambda ip, timeout=3.0: {"online": True, "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG, "rtt": 12}


class _FakeFlowConfigEntries:
    def __init__(self, entries=None):
        self.entries = list(entries or [])

    def async_entries(self, domain):
        return list(self.entries)

    def async_update_entry(self, entry, data=None, **kwargs):
        if data is not None:
            entry.data = dict(data)
        for key, value in kwargs.items():
            setattr(entry, key, value)

    async def async_reload(self, entry_id):
        return True


class _FakeHass:
    def __init__(self, entries=None):
        self.data = {}
        self.config_entries = _FakeFlowConfigEntries(entries)
        self.tasks = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_task(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


def new_flow():
    flow = cf.ConfigFlow()
    flow.hass = _FakeHass()
    return flow


async def flow_tests():
    # 第 1 屏
    flow = new_flow()
    res = await flow.async_step_user({const.CONF_MOBILE: "139", PWD: "x"})
    check("4-1 手机号格式错误停在 user 屏", res["step_id"] == "user" and res["errors"].get(const.CONF_MOBILE) == "invalid_mobile", res["errors"])
    pwd_marker = list(res["schema"].schema)[1]
    check(
        "4-1b 密码输入框用密码选择器（界面掩码）",
        res["schema"].schema[pwd_marker] == ("text_selector", {"type": "password"}),
        res["schema"].schema[pwd_marker],
    )

    flow = new_flow()
    res = await flow.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "wrong"})
    check("4-2 密码错误 -> invalid_auth", res["errors"].get("base") == "invalid_auth", res["errors"])

    # 第 2 屏：全部设备
    flow = new_flow()
    res = await flow.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "pwd"})
    check("4-3 登录后进入 device 屏", res["step_id"] == "device", res["step_id"])
    check("4-4 占位符：设备总数 3", res["placeholders"].get("count") == "3", res["placeholders"])
    check("4-5 占位符：热水器 2 台", res["placeholders"].get("heaters") == "2", res["placeholders"])
    schema_dict = res["schema"].schema
    markers = list(schema_dict)
    device_marker = markers[0]
    mode_marker = markers[1]
    options = schema_dict[device_marker].container
    modes = schema_dict[mode_marker].container
    check("4-6 下拉列出全部 3 台设备", len(options) == 3, list(options.values()))
    check("4-7 油烟机也在列表里", any("抽油烟机" in v for v in options.values()), list(options.values()))
    check("4-8 设备没有默认值（必须手动选）", not device_marker.has_default)
    check("4-9 控制方式默认云端", mode_marker.default == MODE_CLOUD and "云端控制" in modes[MODE_CLOUD], modes)
    check("4-10 控制方式含本地选项", "本地控制" in modes[MODE_LOCAL])

    # 非热水器 + 本地 -> 拦截
    res = await flow.async_step_device({const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_LOCAL})
    check("4-11 非热水器选本地被拦截", res["step_id"] == "device" and res["errors"].get(const.CONF_CONTROL_MODE) == "local_water_heater_only", res["errors"])

    # 非热水器 + 云端 -> 直接建条目（跳过 MQTT）
    res = await flow.async_step_device({const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_CLOUD})
    check("4-12 非热水器云端直接建条目", res["type"] == "create_entry", res["type"])
    check("4-13 非热水器数据：is_water_heater=False", res["data"].get(const.CONF_IS_WATER_HEATER) is False, res["data"].get(const.CONF_IS_WATER_HEATER))
    check("4-14 非热水器强制云端", res["data"].get(const.CONF_CONTROL_MODE) == MODE_CLOUD, res["data"].get(const.CONF_CONTROL_MODE))
    check("4-15 非热水器品类写成抽油烟机", res["data"].get(const.CONF_DEVICE_TYPE) == "抽油烟机", res["data"].get(const.CONF_DEVICE_TYPE))
    check(
        "4-15a 非热水器不再写入电源映射",
        not any(
            key in res["data"]
            for key in (
                const.CONF_POWER_INDEX,
                const.CONF_POWER_ON_VALUE,
                const.CONF_POWER_OFF_VALUE,
            )
        ),
        res["data"],
    )

    # 热水器 + 云端 -> MQTT 屏 -> 留空跳过
    flow = new_flow()
    await flow.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "pwd"})
    res = await flow.async_step_device({const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_CLOUD})
    check("4-16 热水器云端进入 mqtt 屏", res["step_id"] == "mqtt", res["step_id"])
    mqtt_fields = res["schema"].schema
    mqtt_pwd = next(
        (value for marker, value in mqtt_fields.items() if marker.key == PWD),
        None,
    )
    check(
        "4-16b MQTT 密码也掩码",
        mqtt_pwd == ("text_selector", {"type": "password"}),
        mqtt_pwd,
    )
    res = await flow.async_step_mqtt({"host": "", "port": 1883, "username": "", "password": "", "name": "万和热水器"})
    check("4-17 MQTT 留空可跳过并建条目", res["type"] == "create_entry", res["type"])
    check("4-18 条目带 is_water_heater=True", res["data"].get(const.CONF_IS_WATER_HEATER) is True)
    check("4-19 云端模式不写 IP", res["data"].get(const.CONF_CONTROL_MODE) == MODE_CLOUD, res["data"].get(const.CONF_CONTROL_MODE))

    # 热水器 + 本地 -> local_ip 屏
    flow = new_flow()
    await flow.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "pwd"})
    res = await flow.async_step_device({const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_LOCAL})
    check("4-20 热水器本地进入 local_ip 屏", res["step_id"] == "local_ip", res["step_id"])
    check("4-21 探测结果写进提示", "192.168.1.11" in res["placeholders"].get("found", ""), res["placeholders"])
    markers = {m.key: m for m in res["schema"].schema}
    ip_marker = markers[const.CONF_DEVICE_IP]
    fid_marker = markers[const.CONF_FID]
    check("4-22 IP 预填探测值", ip_marker.default == "192.168.1.11", ip_marker.default)
    check("4-23 fId 预填探测值", fid_marker.default.startswith("3159f685"), fid_marker.default)
    force_marker = markers["force"]
    check("4-23a「无应答也保存」默认勾选", force_marker.key == "force" and force_marker.default is True, (force_marker.key, force_marker.default))
    found_text = res["placeholders"].get("found", "")
    check("4-23b 首屏标注「已探测到」", found_text.startswith("✅") and "已探测到" in found_text and "192.168.1.11" in found_text, found_text)
    check("4-23c 首屏带 fId 尾号", "fc4e9557" in found_text, found_text)

    # 没探到时要明确写「暂未探测到应答」
    cf.discover_devices = lambda ip_hint="", timeout=6.0: []
    cf.probe_device = lambda ip, timeout=3.0: {"online": False, "fid": "", "status": [], "rtt": None}
    flow_none = new_flow()
    await flow_none.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "pwd"})
    res_none = await flow_none.async_step_device({const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_LOCAL})
    none_text = res_none["placeholders"].get("found", "")
    check("4-23d 未发现设备给中文警告", none_text.startswith("⚠️") and "未探测到热水器" in none_text, none_text)
    check("4-23e 未探测到该 IP 时明确指出", "暂未探测到应答" in none_text, none_text)

    # 恢复：后续用例继续用「能探到」的桩
    cf.discover_devices = lambda ip_hint="", timeout=6.0: [{"ip": "192.168.1.11", "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG}]

    # IP 格式错误
    cf.probe_device = lambda ip, timeout=3.0: {"online": True, "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG}
    res = await flow.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1", const.CONF_FID: "", "force": False})
    check("4-24 非法 IP 拦截", res["errors"].get(const.CONF_DEVICE_IP) == "invalid_ip", res["errors"])

    # 探测无应答 -> 拦截
    cf.probe_device = lambda ip, timeout=3.0: {"online": False, "fid": "", "status": []}
    res = await flow.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.50", const.CONF_FID: "", "force": False})
    check("4-25 无应答拦截", res["errors"].get("base") == "local_no_response", res["errors"])
    # 勾选强制保存 -> 继续
    res = await flow.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.50", const.CONF_FID: "", "force": True})
    check("4-26 强制保存进入 mqtt 屏", res["step_id"] == "mqtt", res["step_id"])

    # 探测成功 -> MQTT -> 建条目，IP / fId 入条目
    flow2 = new_flow()
    await flow2.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "pwd"})
    await flow2.async_step_device({const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_LOCAL})
    cf.probe_device = lambda ip, timeout=3.0: {"online": True, "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG}
    res = await flow2.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.11", const.CONF_FID: "", "force": False})
    check("4-27 探测成功进入 mqtt 屏", res["step_id"] == "mqtt", res["step_id"])
    res = await flow2.async_step_mqtt({"host": "", "port": 1883, "username": "", "password": "", "name": "万和热水器"})
    check("4-28 本地条目 control_mode=local", res["data"].get(const.CONF_CONTROL_MODE) == MODE_LOCAL, res["data"].get(const.CONF_CONTROL_MODE))
    check("4-29 本地条目写入 IP", res["data"].get(const.CONF_DEVICE_IP) == "192.168.1.11", res["data"].get(const.CONF_DEVICE_IP))
    check("4-30 本地条目自动带出 fId", res["data"].get(const.CONF_FID).startswith("3159f685"), res["data"].get(const.CONF_FID))

    # 下拉框默认选中探测结果时，手改 IP 仍以手填值为准
    res = await flow2.async_step_local_ip(
        {
            cf._PICKED_DEVICE: "192.168.1.11|3159f685ea51417286c47a77fc4e9557",
            const.CONF_DEVICE_IP: "192.168.1.60",
            const.CONF_FID: "",
            "force": False,
        }
    )
    check(
        "4-31 手改 IP 不被下拉框默认选项覆盖",
        res["step_id"] == "mqtt"
        and flow2._device.get(const.CONF_DEVICE_IP) == "192.168.1.60",
        (res.get("step_id"), flow2._device.get(const.CONF_DEVICE_IP)),
    )

    ip, fid, pick = cf._resolve_local_input(
        {
            cf._PICKED_DEVICE: "192.168.1.11|3159f685ea51417286c47a77fc4e9557",
            const.CONF_DEVICE_IP: "192.168.1.60",
            const.CONF_FID: "",
        },
        default_ip="",
        default_fid="",
    )
    check(
        "4-32 没有默认 IP 时手填 IP 仍优先于下拉框",
        ip == "192.168.1.60" and pick == cf._PICK_MANUAL,
        (ip, fid, pick),
    )


# ================================================================ 5. 本地客户端下发
class FakeSock:
    def __init__(self):
        self.sent = []
        self.closed = False

    def sendto(self, data, addr):
        self.sent.append((data, addr))

    def close(self):
        self.closed = True


class FakeHass2:
    loop = None


async def client_tests():
    client = local.VanwardLocalClient(FakeHass2(), device_ip="192.168.1.11", fid="3159f685ea51417286c47a77fc4e9557")
    client._sock = FakeSock()
    client._dispatch = lambda state: None

    # 没有状态时：先发查询，等一小会儿仍无应答就不下发控制帧
    old_wait = local.STATUS_WAIT_TIMEOUT
    local.STATUS_WAIT_TIMEOUT = 0.15
    ok = await client.async_set_temperature(45)
    kinds = [local.decode_frame(raw)[0] for raw, _addr in client._sock.sent]
    local.STATUS_WAIT_TIMEOUT = old_wait
    check(
        "5-1 未收到状态时先查询、不下发控制",
        ok is False and bool(client._sock.sent) and all(kind == local.FRAME_QUERY for kind in kinds),
        kinds,
    )
    client._sock.sent.clear()

    # 关机态调温 -> 先发开机再发温度
    client.status = [0, 0, 48, 40] + [0] * 43
    client.status[local.IDX_POWER] = 0
    client.status[local.IDX_FLAGS] = 48
    client.status[local.IDX_BATH_MODE] = 1
    ok = await client.async_set_temperature(45)
    frames = [local.decode_frame(raw)[2] for raw, _addr in client._sock.sent]
    check("5-2 关机态调温共 6 帧（3 开机 + 3 温度）", len(frames) == 6, len(frames))
    check("5-3 前 3 帧是开机", all(f["Status"][1] == 1 for f in frames[:3]) and len(frames[0]["Status"]) == 9, frames[:1])
    check(
        "5-3b 后 3 帧也显式带开机位（关机态调温不被固件忽略）",
        all(f["Status"][1] == 1 for f in frames[3:]),
        [f["Status"][1] for f in frames],
    )
    check("5-4 后 3 帧是 45℃", all(f["Status"][3] == 45 for f in frames[3:]), [f["Status"][3] for f in frames[3:]])
    check("5-5 帧里带 fId", all(f["fId"] == "3159f685ea51417286c47a77fc4e9557" for f in frames), frames[0].get("fId"))
    check("5-6 发往设备 7799", all(addr == ("192.168.1.11", 7799) for _r, addr in client._sock.sent), client._sock.sent[0][1])

    # 开机态直接调温，非法温度拒绝
    client._sock.sent.clear()
    client.status[local.IDX_POWER] = 1
    ok = await client.async_set_temperature(49)
    check("5-7 非法温度 49 被拒绝", ok is False and not client._sock.sent, ok)
    ok = await client.async_set_bath_mode(24)
    frames = [local.decode_frame(raw)[2] for raw, _a in client._sock.sent]
    check("5-8 卫浴模式 24 下发 3 帧", ok and len(frames) == 3 and all(f["Status"][6] == 24 for f in frames), [f["Status"][6] for f in frames])
    check("5-9 下发后本地先置位", client.status[local.IDX_BATH_MODE] == 24, client.status[local.IDX_BATH_MODE])

    # 单巡航开关走功能位
    client._sock.sent.clear()
    ok = await client.async_set_flag(local.FLAG_SINGLE_CRUISE, True)
    frames = [local.decode_frame(raw)[2] for raw, _a in client._sock.sent]
    check("5-10 单巡航置 bit0", ok and all(f["Status"][2] & 0x80 for f in frames), [f["Status"][2] for f in frames])
    ok = await client.async_set_flag(local.FLAG_SINGLE_CRUISE, False)
    check("5-11 单巡航清 bit0", ok and not (client.status[local.IDX_FLAGS] & 0x80), client.status[local.IDX_FLAGS])

    # 关机态关闭单巡航：只能清功能位，绝不能先开机
    client.status[local.IDX_POWER] = 0
    client.status[local.IDX_FLAGS] = 0x80
    client._sock.sent.clear()
    ok = await client.async_set_flag(local.FLAG_SINGLE_CRUISE, False)
    frames = [local.decode_frame(raw)[2] for raw, _a in client._sock.sent]
    check(
        "5-11a 关机态关单巡航不会先开机",
        ok
        and len(frames) == local.LOCAL_SEND_REPEAT
        and all(f["Status"][1] == 0 and not (f["Status"][2] & 0x80) for f in frames),
        [(f["Status"][1], f["Status"][2]) for f in frames],
    )

    # 首帧未到就点单巡航：必须先等状态，不能在 flags=0 的基础上覆盖掉已有功能位
    fresh_flag = local.VanwardLocalClient(
        FakeHass2(), device_ip="192.168.1.11", fid="3159f685ea51417286c47a77fc4e9557"
    )
    fresh_flag._sock = FakeSock()
    fresh_flag._dispatch = lambda state: None

    async def _give_flags() -> bool:
        fresh_flag.status = [0, 1, 0x10, 42] + [0] * 43
        return True

    fresh_flag._async_wait_status = _give_flags
    ok = await fresh_flag.async_set_flag(local.FLAG_SINGLE_CRUISE, True)
    frames = [local.decode_frame(raw)[2] for raw, _a in fresh_flag._sock.sent]
    check(
        "5-11b 首帧前开单巡航保留原有 E享 位",
        ok and frames and all(f["Status"][2] == 0x90 for f in frames),
        [f["Status"][2] for f in frames],
    )

    # 认领规则：fId 未知但知道 IP 时，别的设备的广播不能认领（多设备防串台）
    snooper = local.VanwardLocalClient(FakeHass2(), device_ip="192.168.1.11", fid="")
    snooper._dispatch = lambda state: None
    other = local.encode_frame(local.FRAME_STATUS, {"fId": "f" * 32, "Status": [0, 1, 48, 42] + [0] * 43}, token=3)
    snooper._handle_datagram(other, ("192.168.1.99", 7799))
    check("5-12 其它 IP 的广播不认领", snooper.status is None and snooper.fid == "", (snooper.status, snooper.fid))
    snooper._handle_datagram(other, ("192.168.1.11", 7799))
    check("5-13 自己的 IP 才认领", snooper.status is not None and snooper.fid == "f" * 32, snooper.fid)

    # 已知 fId 但固件报文不带 fId：来源 IP 不是自己的，不能改设备地址
    known = local.VanwardLocalClient(
        FakeHass2(), device_ip="192.168.1.11", fid="a" * 32
    )
    known._dispatch = lambda state: None
    no_fid = local.encode_frame(
        local.FRAME_STATUS, {"Status": [0, 1, 48, 42] + [0] * 43}, token=4
    )
    known._handle_datagram(no_fid, ("192.168.1.99", 7799))
    check(
        "5-14 已知 fId 时无 fId 报文不抢设备 IP",
        known.status is None and known.device_ip == "192.168.1.11",
        (known.status, known.device_ip),
    )
    known._handle_datagram(no_fid, ("192.168.1.11", 7799))
    check(
        "5-15 已知 fId 时自己 IP 的无 fId 报文仍接受",
        known.status is not None and known.fid == "a" * 32,
        (known.status, known.fid),
    )

    # 两台都已知 fId：另一台的报文即使来自局域网，也不能写进本条目
    strict = local.VanwardLocalClient(
        FakeHass2(), device_ip="192.168.1.11", fid="a" * 32
    )
    strict._dispatch = lambda state: None
    other_fid = local.encode_frame(
        local.FRAME_STATUS,
        {"fId": "b" * 32, "Status": [0, 1, 48, 42] + [0] * 43},
        token=5,
    )
    strict._handle_datagram(other_fid, ("192.168.1.12", 7799))
    check(
        "5-16 其它 fId 的热水器不会串进本条目",
        strict.status is None and strict.fid == "a" * 32,
        (strict.status, strict.fid),
    )


# ================================================================ 6. 选项流程（配置按钮）
class FakeEntry:
    def __init__(self, data):
        self.data = dict(data)
        self.entry_id = "entry-1"
        self.title = "万和热水器"


class FakeConfigEntries:
    def __init__(self):
        self.reloads = []
        self.updated = []

    def async_update_entry(self, entry, data=None, **kwargs):
        if data is not None:
            entry.data = dict(data)
        self.updated.append(dict(entry.data))

    async def async_reload(self, entry_id):
        self.reloads.append(entry_id)
        return True


class FakeHass3:
    def __init__(self):
        self.config_entries = FakeConfigEntries()
        self.tasks = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_task(self, coro):
        self.tasks.append(asyncio.create_task(coro))


def heater_entry(mode=MODE_CLOUD):
    return FakeEntry({
        **FAKE_ACCOUNT,
        const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID],
        const.CONF_ALIAS: HEATER[const.CONF_ALIAS],
        const.CONF_MODEL: HEATER[const.CONF_MODEL],
        const.CONF_SERIES: HEATER[const.CONF_SERIES],
        const.CONF_SW_VERSION: HEATER[const.CONF_SW_VERSION],
        const.CONF_DEVICE_TYPE: "热水器",
        const.CONF_IS_WATER_HEATER: True,
        const.CONF_CONTROL_MODE: mode,
        const.CONF_DEVICE_IP: "192.168.1.11" if mode == MODE_LOCAL else "",
        const.CONF_FID: "3159f685ea51417286c47a77fc4e9557" if mode == MODE_LOCAL else "",
    })


async def options_tests():
    cf.discover_devices = lambda ip_hint="", timeout=6.0: [{"ip": "192.168.1.11", "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG}]
    cf.probe_device = lambda ip, timeout=3.0: {
        "online": True,
        # 按 IP 返回真实的 fId：探测结果才是这台设备当前的身份
        "fid": "b" * 32 if ip == "192.168.1.12" else "3159f685ea51417286c47a77fc4e9557",
        "status": LONG,
        "rtt": 9,
    }

    entry = heater_entry(MODE_CLOUD)
    flow = cf.ConfigFlow.async_get_options_flow(entry)
    flow.hass = FakeHass3()
    res = await flow.async_step_init()
    schema_dict = res["schema"].schema
    marker = list(schema_dict)[0]
    opts = schema_dict[marker].container
    check("6-1 配置按钮给到 init 表单", res["type"] == "form" and res["step_id"] == "init", res["step_id"])
    check("6-2 云端/本地两个选项", set(opts) == {MODE_CLOUD, MODE_LOCAL}, opts)
    check("6-3 默认选当前方式", marker.default == MODE_CLOUD, marker.default)
    check("6-4 描述带当前设备与方式", "客卫热水器" in res["placeholders"]["device"] and res["placeholders"]["current"] == "云端控制", res["placeholders"])
    check(
        "6-4a 配置页可选择重新探测 IP",
        any(getattr(key, "key", None) == const.CONF_REPROBE for key in schema_dict),
        list(schema_dict),
    )

    # 云端 -> 本地：走 local_ip 屏，探测成功并保存
    res = await flow.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    check("6-5 切本地进入 local_ip 屏", res["step_id"] == "local_ip", res["step_id"])
    check("6-6 选项屏也显示探测结果", "已探测到" in res["placeholders"]["found"], res["placeholders"])
    res = await flow.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.11", const.CONF_FID: "", "force": False})
    check("6-7 保存后结束流程", res["type"] == "create_entry", res["type"])
    check("6-8 条目改为本地控制", entry.data.get(const.CONF_CONTROL_MODE) == MODE_LOCAL, entry.data.get(const.CONF_CONTROL_MODE))
    check("6-9 条目写入 IP / fId", entry.data.get(const.CONF_DEVICE_IP) == "192.168.1.11" and entry.data.get(const.CONF_FID).startswith("3159f685"), entry.data)
    await asyncio.sleep(0)
    check("6-10 保存后触发重载", flow.hass.config_entries.reloads == ["entry-1"], flow.hass.config_entries.reloads)

    # 本地 -> 云端：一步保存，IP 保留
    entry2 = heater_entry(MODE_LOCAL)
    flow2 = cf.ConfigFlow.async_get_options_flow(entry2)
    flow2.hass = FakeHass3()
    res = await flow2.async_step_init({const.CONF_CONTROL_MODE: MODE_CLOUD})
    check("6-11 切回云端一步完成", res["type"] == "create_entry", res["type"])
    check("6-12 条目改回云端控制", entry2.data.get(const.CONF_CONTROL_MODE) == MODE_CLOUD, entry2.data.get(const.CONF_CONTROL_MODE))
    check("6-13 切云端保留 IP 备用", entry2.data.get(const.CONF_DEVICE_IP) == "192.168.1.11", entry2.data.get(const.CONF_DEVICE_IP))
    await asyncio.sleep(0)
    check("6-14 切云端也重载", flow2.hass.config_entries.reloads == ["entry-1"], flow2.hass.config_entries.reloads)

    # 云端 -> 本地：条目里已有 IP / fId，直接复用，不再进探测页
    res = await flow2.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    check(
        "6-14a 已有 IP 时切回本地不再探测",
        res["type"] == "create_entry",
        (res.get("type"), res.get("step_id")),
    )
    check(
        "6-14b 切回本地保留原 IP / fId",
        entry2.data.get(const.CONF_CONTROL_MODE) == MODE_LOCAL
        and entry2.data.get(const.CONF_DEVICE_IP) == "192.168.1.11"
        and entry2.data.get(const.CONF_FID).startswith("3159f685"),
        entry2.data,
    )
    await asyncio.sleep(0)
    check(
        "6-14c 切回本地也直接重载",
        flow2.hass.config_entries.reloads == ["entry-1", "entry-1"],
        flow2.hass.config_entries.reloads,
    )

    # 只有明确勾选「重新探测」才回到 local_ip，给 IP 变更留出口
    res = await flow2.async_step_init(
        {const.CONF_CONTROL_MODE: MODE_LOCAL, const.CONF_REPROBE: True}
    )
    check("6-14d 勾选重新探测才进 local_ip", res["step_id"] == "local_ip", res["step_id"])

    # 两台热水器：各自条目保存各自的 IP / fId，切换一台不能改到另一台
    entry3 = FakeEntry({
        **FAKE_ACCOUNT,
        const.CONF_DEVICE_ID: "bbbbbb222222",
        const.CONF_ALIAS: "主卫热水器",
        const.CONF_MODEL: HEATER[const.CONF_MODEL],
        const.CONF_SERIES: HEATER[const.CONF_SERIES],
        const.CONF_SW_VERSION: HEATER[const.CONF_SW_VERSION],
        const.CONF_DEVICE_TYPE: "热水器",
        const.CONF_IS_WATER_HEATER: True,
        const.CONF_CONTROL_MODE: MODE_LOCAL,
        const.CONF_DEVICE_IP: "192.168.1.12",
        const.CONF_FID: "b" * 32,
    })
    entry3.entry_id = "entry-3"
    flow_b = cf.ConfigFlow.async_get_options_flow(entry3)
    flow_b.hass = FakeHass3()
    await flow_b.async_step_init({const.CONF_CONTROL_MODE: MODE_CLOUD})
    await flow_b.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    check(
        "6-14e 第二台保持自己的 IP / fId",
        entry3.data.get(const.CONF_CONTROL_MODE) == MODE_LOCAL
        and entry3.data.get(const.CONF_DEVICE_IP) == "192.168.1.12"
        and entry3.data.get(const.CONF_FID) == "b" * 32,
        entry3.data,
    )
    check(
        "6-14f 切换第二台不影响第一台",
        entry2.data.get(const.CONF_DEVICE_IP) == "192.168.1.11"
        and entry2.data.get(const.CONF_FID).startswith("3159f685"),
        entry2.data,
    )

    # 多台探测且条目没有 IP 时，不能默认第一台，必须让用户明确填写
    old_discover = cf.discover_devices
    cf.discover_devices = lambda ip_hint="", timeout=6.0: [
        {"ip": "192.168.1.11", "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG},
        {"ip": "192.168.1.12", "fid": "b" * 32, "status": LONG},
    ]
    entry4 = heater_entry(MODE_CLOUD)
    flow_multi = cf.ConfigFlow.async_get_options_flow(entry4)
    flow_multi.hass = FakeHass3()
    res = await flow_multi.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    ip_marker = next(
        key for key in res["schema"].schema if getattr(key, "key", None) == const.CONF_DEVICE_IP
    )
    check(
        "6-14g 多台且无 IP 时不预填第一台",
        res["step_id"] == "local_ip" and not ip_marker.default,
        (res["step_id"], ip_marker.default),
    )
    check(
        "6-14h 多台探测提示从下拉框选择本台",
        "检测到多台热水器" in res["placeholders"]["found"]
        and "下拉框" in res["placeholders"]["found"],
        res["placeholders"]["found"],
    )
    multi_markers = {
        getattr(key, "key", None): key for key in res["schema"].schema
    }
    pick_marker = multi_markers.get(cf._PICKED_DEVICE)
    check(
        "6-14i 多台探测给出设备下拉框",
        pick_marker is not None,
        list(multi_markers),
    )
    check(
        "6-14j 多台且无 IP 时下拉框不预选第一台",
        pick_marker is not None and pick_marker.default == cf._PICK_MANUAL,
        getattr(pick_marker, "default", None),
    )
    selector = res["schema"].schema[pick_marker] if pick_marker is not None else None
    pick_options = list(selector[1].options) if selector else []
    check(
        "6-14k 下拉框列出手动填写和两台设备",
        len(pick_options) == 3
        and any(
            "192.168.1.11" in str(item.get("label", "")) for item in pick_options
        )
        and any(
            "192.168.1.12" in str(item.get("label", "")) for item in pick_options
        ),
        pick_options,
    )
    second_pick = next(
        (
            item["value"]
            for item in pick_options
            if "192.168.1.12" in str(item.get("label", ""))
        ),
        "",
    )
    res = await flow_multi.async_step_local_ip(
        {
            cf._PICKED_DEVICE: second_pick,
            const.CONF_DEVICE_IP: "",
            const.CONF_FID: "",
            "force": False,
        }
    )
    check(
        "6-14l 选中第二台后自动使用它的 IP / fId",
        res["type"] == "create_entry"
        and entry4.data.get(const.CONF_DEVICE_IP) == "192.168.1.12"
        and entry4.data.get(const.CONF_FID) == "b" * 32,
        (res.get("type"), entry4.data),
    )

    # 已有 IP 时重新探测：以本条目原 IP 为基准，默认选中同一台，不跳到第一台
    entry_ip = heater_entry(MODE_LOCAL)
    entry_ip.data[const.CONF_DEVICE_IP] = "192.168.1.12"
    entry_ip.data[const.CONF_FID] = "b" * 32
    flow_ip = cf.ConfigFlow.async_get_options_flow(entry_ip)
    flow_ip.hass = FakeHass3()
    res = await flow_ip.async_step_init(
        {const.CONF_CONTROL_MODE: MODE_LOCAL, const.CONF_REPROBE: True}
    )
    markers_ip = {getattr(key, "key", None): key for key in res["schema"].schema}
    ip_marker = markers_ip.get(const.CONF_DEVICE_IP)
    pick_marker = markers_ip.get(cf._PICKED_DEVICE)
    check(
        "6-14m 重新探测仍以本条目原 IP 为基准",
        res["step_id"] == "local_ip"
        and ip_marker is not None
        and ip_marker.default == "192.168.1.12"
        and pick_marker is not None
        and "192.168.1.12" in str(pick_marker.default),
        (
            res.get("step_id"),
            getattr(ip_marker, "default", None),
            getattr(pick_marker, "default", None),
        ),
    )
    cf.discover_devices = old_discover

    # 非热水器：只给云端选项
    hood_entry = FakeEntry({
        **FAKE_ACCOUNT,
        const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID],
        const.CONF_ALIAS: HOOD[const.CONF_ALIAS],
        const.CONF_MODEL: HOOD[const.CONF_MODEL],
        const.CONF_DEVICE_TYPE: "抽油烟机",
        const.CONF_IS_WATER_HEATER: False,
        const.CONF_CONTROL_MODE: MODE_CLOUD,
    })
    flow3 = cf.ConfigFlow.async_get_options_flow(hood_entry)
    flow3.hass = FakeHass3()
    res = await flow3.async_step_init()
    opts3 = res["schema"].schema[list(res["schema"].schema)[0]].container
    check("6-15 非热水器只给云端选项", set(opts3) == {MODE_CLOUD}, opts3)
    check("6-16 非热水器说明仅云端", "只能使用云端控制" in res["placeholders"]["heaters_only"], res["placeholders"])
    res = await flow3.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    check("6-17 非热水器强制本地被拦", res["errors"].get(const.CONF_CONTROL_MODE) == "local_water_heater_only", res["errors"])

    # 非热水器：配置页不再出现电源下标 / 开值 / 关值（1.4.2 起由档案实体接管）
    res = await flow3.async_step_init()
    markers3 = {m.key: m for m in res["schema"].schema}
    check(
        "6-24 非热水器配置页不再有电源映射字段",
        not ({const.CONF_POWER_INDEX, const.CONF_POWER_ON_VALUE, const.CONF_POWER_OFF_VALUE} & set(markers3)),
        list(markers3),
    )
    check("6-25 非热水器说明提到档案实体", "档案" in res["placeholders"]["power_help"], res["placeholders"]["power_help"])
    res = await flow3.async_step_init({const.CONF_CONTROL_MODE: MODE_CLOUD})
    check("6-26 非热水器只改控制方式也能保存", res["type"] == "create_entry", res["type"])
    check(
        "6-27 非热水器不再写入电源映射",
        not any(
            key in hood_entry.data
            for key in (
                const.CONF_POWER_INDEX,
                const.CONF_POWER_ON_VALUE,
                const.CONF_POWER_OFF_VALUE,
            )
        ),
        hood_entry.data,
    )
    await asyncio.sleep(0)
    check("6-29 非热水器保存后重载", flow3.hass.config_entries.reloads == ["entry-1"], flow3.hass.config_entries.reloads)

    # 旧条目 / 手改脏数据不能让选项页崩溃
    hood_bad = FakeEntry({
        **FAKE_ACCOUNT,
        const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID],
        const.CONF_ALIAS: HOOD[const.CONF_ALIAS],
        const.CONF_MODEL: HOOD[const.CONF_MODEL],
        const.CONF_DEVICE_TYPE: "抽油烟机",
        const.CONF_IS_WATER_HEATER: False,
        const.CONF_CONTROL_MODE: MODE_LOCAL,
        const.CONF_POWER_INDEX: "abc",
        const.CONF_POWER_ON_VALUE: "1.0",
        const.CONF_POWER_OFF_VALUE: None,
    })
    flow_bad = cf.ConfigFlow.async_get_options_flow(hood_bad)
    flow_bad.hass = FakeHass3()
    res = await flow_bad.async_step_init()
    markers_bad = {m.key: m for m in res["schema"].schema}
    check(
        "6-29b 脏电源字段不再影响选项页",
        res["step_id"] == "init"
        and not ({const.CONF_POWER_INDEX, const.CONF_POWER_ON_VALUE, const.CONF_POWER_OFF_VALUE} & set(markers_bad)),
        list(markers_bad),
    )
    mode_marker = list(res["schema"].schema)[0]
    check("6-29c 非热水器旧 local 模式回落到 cloud 默认", mode_marker.default == MODE_CLOUD, mode_marker.default)

    res = await flow3.async_step_init({const.CONF_CONTROL_MODE: MODE_CLOUD})
    check(
        "6-29d 非热水器不再校验开值/关值",
        res["type"] == "create_entry",
        res.get("errors"),
    )

    # 非法 IP / 无应答 / 强制保存
    entry4 = heater_entry(MODE_CLOUD)
    flow4 = cf.ConfigFlow.async_get_options_flow(entry4)
    flow4.hass = FakeHass3()
    await flow4.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    res = await flow4.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1", const.CONF_FID: "", "force": False})
    check("6-18 选项屏非法 IP 拦截", res["errors"].get(const.CONF_DEVICE_IP) == "invalid_ip", res["errors"])
    res = await flow4.async_step_local_ip({const.CONF_DEVICE_IP: "999.999.999.999", const.CONF_FID: "", "force": False})
    check("6-18b 每段超过 255 的 IP 也拦截", res["errors"].get(const.CONF_DEVICE_IP) == "invalid_ip", res["errors"])
    cf.probe_device = lambda ip, timeout=3.0: {"online": False, "fid": "", "status": [], "rtt": None}
    res = await flow4.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.50", const.CONF_FID: "", "force": False})
    check("6-19 选项屏无应答拦截", res["errors"].get("base") == "local_no_response", res["errors"])
    check("6-20 无应答提示写进说明", "没有应答" in res["placeholders"]["found"], res["placeholders"])
    res = await flow4.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.50", const.CONF_FID: "", "force": True})
    check("6-21 选项屏可强制保存", res["type"] == "create_entry" and entry4.data.get(const.CONF_DEVICE_IP) == "192.168.1.50", entry4.data.get(const.CONF_DEVICE_IP))

    # 本地页错误后仍能重新渲染
    entry5 = heater_entry(MODE_CLOUD)
    flow5 = cf.ConfigFlow.async_get_options_flow(entry5)
    flow5.hass = FakeHass3()
    await flow5.async_step_init({const.CONF_CONTROL_MODE: MODE_LOCAL})
    cf.probe_device = lambda ip, timeout=3.0: {"online": True, "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG, "rtt": 7}
    res = await flow5.async_step_local_ip({const.CONF_DEVICE_IP: "192.168.1.12", const.CONF_FID: "", "force": False})
    check("6-22 选项屏探测成功提示带应答耗时", "应答 7 ms" in flow5._probe_note, flow5._probe_note)
    check("6-23 选项屏 IP 改后写入条目", entry5.data.get(const.CONF_DEVICE_IP) == "192.168.1.12", entry5.data.get(const.CONF_DEVICE_IP))


# ================================================================ 7. 云端补充
device = ws.normalize_device({
    "DeviceId": "abc123",
    "Alias": "客厅烟机",
    "Product": {"Model": "CXW-1", "Type": "吸油烟机", "Ip": "192.168.1.66"},
    "isOnline": True,
    "Status": [0, 1, 2, 3],
})
check("7-1 云端设备 IP 提取", device.get(const.CONF_DEVICE_IP) == "192.168.1.66", device)
cstate = ws.VanwardWSClient.parse_state([0, 1, 2, 42, 0, 0, 42, 0, 48] + [0] * 27)
check("7-2 云端状态带 raw", cstate["raw"][3] == 42 and cstate["source"] == "cloud", cstate.get("raw"))
check("7-3 云端状态带 online", cstate["online"] is True)
cstate_off = ws.VanwardWSClient.parse_state([0] * 36, online=False)
check("7-4 云端状态可标记离线", cstate_off["online"] is False, cstate_off["online"])

# ================================================================ 8. 云端整包写状态（非热水器）
class FakeWS:
    def __init__(self):
        self.closed = False
        self.sent = []

    async def send_bytes(self, data):
        self.sent.append(data)


def new_ws_client():
    client = object.__new__(ws.VanwardWSClient)
    client._ws = None
    client._send_lock = asyncio.Lock()
    client._device_id = "abc123"
    client._model = "CXW-1"
    client._series = "J5"
    client._read_status = None
    client._dispatch_state = lambda: None
    return client


async def cloud_write_tests():
    client = new_ws_client()
    ok = await client.async_write_status([0, 1, 2])
    check("8-1 云端未连接时整包写入返回 False", ok is False, ok)
    ok = await client.async_set_status_index(1, 1)
    check("8-2 没收到状态时按下标写入被拒", ok is False, ok)

    fake = FakeWS()
    client._ws = fake
    client._read_status = [0, 0, 0]
    ok = await client.async_set_status_index(1, 9)
    op, payload, _text = ws.unpack_frame(fake.sent[0])
    check("8-3 按下标写入成功", ok is True, ok)
    check("8-4 走写状态操作码 0x04", op == ws.OP_UPDATE, op)
    check("8-5 只改目标下标，其余保持原样", payload["Status"] == [0, 9, 0], payload.get("Status"))
    check("8-6 负载带设备号", payload.get("Id") == "abc123", payload.get("Id"))
    check("8-7 写入后本地状态同步", client._read_status == [0, 9, 0], client._read_status)

    fake.sent.clear()
    ok = await client.async_write_status([0, 2, 3, 4])
    _op, payload, _t = ws.unpack_frame(fake.sent[0])
    check("8-8 整包写入原样下发", ok and payload["Status"] == [0, 2, 3, 4], payload.get("Status"))

    fake.sent.clear()
    client._read_status = [0, 1]
    ok = await client.async_set_status_index(5, 1)
    _op, payload, _t = ws.unpack_frame(fake.sent[0])
    check("8-9 下标超出原数组时自动补 0", ok and payload["Status"] == [0, 1, 0, 0, 0, 1], payload.get("Status"))
    ok = await client.async_set_status_index(99, 1)
    check("8-10 下标 99 超出范围被拒", ok is False, ok)
    ok = await client.async_write_status(["x"])
    check("8-11 非数字状态被拒", ok is False, ok)


# ================================================================ 9. 平台分流与通用服务
class FakeCall:
    def __init__(self, data):
        self.data = data


class FakeHassService:
    def __init__(self, entries):
        self.data = {const.DOMAIN: entries} if entries is not None else {}


class RecordingClient:
    def __init__(self):
        self.connected = True
        self._read_status = [0] * 10
        self.written = []
        self.indexed = []
        self.cache_flags = []

    @property
    def available(self):
        return self.connected

    async def async_write_status(self, status, *, update_cache=True):
        self.written.append(list(status))
        self.cache_flags.append(update_cache)
        return True

    async def async_set_status_index(self, index, value, *, update_cache=True):
        self.indexed.append((index, value))
        self.cache_flags.append(update_cache)
        return True


async def service_tests():
    check(
        "9-1 非热水器平台含 switch，热水器含 climate",
        core.Platform.SWITCH in core.platforms_for({const.CONF_IS_WATER_HEATER: False})
        and core.Platform.CLIMATE in core.platforms_for({const.CONF_IS_WATER_HEATER: True}),
        (core.platforms_for({const.CONF_IS_WATER_HEATER: False})),
    )
    check(
        "9-2 热水器平台不含非热水器用的 switch 之外差异",
        core.Platform.SENSOR in core.platforms_for({const.CONF_IS_WATER_HEATER: False}),
        core.platforms_for({const.CONF_IS_WATER_HEATER: False}),
    )

    # 没有条目时给中文报错
    hass = FakeHassService({})
    try:
        await core.async_handle_set_status(hass, FakeCall({"index": 1, "value": 1}))
        raised = False
    except core.HomeAssistantError:
        raised = True
    check("9-3 没有条目时服务报错", raised, raised)

    ws_client = RecordingClient()
    hass = FakeHassService({
        "entry-1": {
            "entry_data": {const.CONF_DEVICE_ID: "abc123", const.CONF_IS_WATER_HEATER: False},
            "ws_client": ws_client,
        }
    })
    await core.async_handle_set_status(hass, FakeCall({"index": 2, "value": 5}))
    check("9-4 服务按下标下发", ws_client.indexed == [(2, 5)], ws_client.indexed)

    await core.async_handle_set_status(hass, FakeCall({"status": [0] * 10}))
    check("9-5 服务支持整包数组", ws_client.written == [[0] * 10], ws_client.written)

    raised = False
    try:
        await core.async_handle_set_status(hass, FakeCall({"status": [0, 1, 2]}))
    except core.HomeAssistantError:
        raised = True
    check("9-5b 整包长度与设备不一致时拒绝", raised, raised)

    raised = False
    try:
        await core.async_handle_set_status(hass, FakeCall({"index": 99, "value": 1}))
    except core.HomeAssistantError:
        raised = True
    check("9-5c 下标越界时拒绝", raised, raised)

    await core.async_handle_set_status(hass, FakeCall({"device_id": "abc123", "index": 1, "value": 0}))
    check("9-6 服务按设备号匹配", ws_client.indexed[-1] == (1, 0), ws_client.indexed)
    check(
        "9-6b 非热水器服务下发保留本地缓存同步",
        ws_client.cache_flags and all(flag is True for flag in ws_client.cache_flags),
        ws_client.cache_flags,
    )

    # 显式指定热水器时直接拒绝：读数组和写数组下标不同，不能走通用服务
    heater_service_client = RecordingClient()
    hass_heater_service = FakeHassService({
        "entry-heater": {
            "entry_data": {
                const.CONF_DEVICE_ID: "heater1",
                const.CONF_IS_WATER_HEATER: True,
            },
            "ws_client": heater_service_client,
        }
    })
    raised = False
    try:
        await core.async_handle_set_status(
            hass_heater_service,
            FakeCall({"entry_id": "entry-heater", "index": 1, "value": 1}),
        )
    except core.HomeAssistantError:
        raised = True
    check(
        "9-6c 热水器通用服务被拒绝，避免写坏数组",
        raised
        and not heater_service_client.indexed
        and not heater_service_client.written,
        (raised, heater_service_client.indexed, heater_service_client.written),
    )

    # 不填目标时只动非热水器，避免误写热水器数组
    hood_client = RecordingClient()
    heater_client = RecordingClient()
    hass_mixed = FakeHassService({
        "entry-hood": {
            "entry_data": {const.CONF_DEVICE_ID: "hood1", const.CONF_IS_WATER_HEATER: False},
            "ws_client": hood_client,
        },
        "entry-heater": {
            "entry_data": {const.CONF_DEVICE_ID: "heater1", const.CONF_IS_WATER_HEATER: True},
            "ws_client": heater_client,
        },
    })
    await core.async_handle_set_status(hass_mixed, FakeCall({"index": 1, "value": 1}))
    check("9-11 不填目标只写非热水器", hood_client.indexed == [(1, 1)] and not heater_client.indexed,
          (hood_client.indexed, heater_client.indexed))
    try:
        await core.async_handle_set_status(
            FakeHassService({
                "entry-heater": {
                    "entry_data": {const.CONF_DEVICE_ID: "heater1", const.CONF_IS_WATER_HEATER: True},
                    "ws_client": heater_client,
                }
            }),
            FakeCall({"index": 1, "value": 1}),
        )
        raised = False
    except core.HomeAssistantError:
        raised = True
    check("9-12 只有热水器时提示用 climate 实体", raised, raised)

    for label, payload, why in (
        ("9-7 不存在的 entry_id 报错", {"entry_id": "nope", "index": 1, "value": 1}, "entry"),
        ("9-8 不存在的设备号报错", {"device_id": "zzz", "index": 1, "value": 1}, "device"),
        ("9-9 缺 index/value 报错", {"entry_id": "entry-1"}, "missing"),
    ):
        try:
            await core.async_handle_set_status(hass, FakeCall(payload))
            raised = False
        except core.HomeAssistantError:
            raised = True
        check(label, raised, why)

    # 本地模式的条目没有 ws_client
    hass_local = FakeHassService({
        "entry-1": {
            "entry_data": {const.CONF_DEVICE_ID: "abc123"},
            "ws_client": None,
        }
    })
    try:
        await core.async_handle_set_status(hass_local, FakeCall({"index": 1, "value": 1}))
        raised = False
    except core.HomeAssistantError:
        raised = True
    check("9-10 非云端设备下发时明确报错", raised, raised)


# ================================================================ 10. 无档案设备只读 / 档案实体
async def switch_tests():
    # 1.4.2：删掉「云端电源」通用开关，没有档案的品类只留云端状态传感器
    check(
        "10-1 已删除无档案通用云端电源开关",
        not hasattr(switch_mod, "VanwardCloudPowerSwitch"),
        [name for name in dir(switch_mod) if "CloudPower" in name],
    )
    check(
        "10-2 已删除烟机专用开关（改由档案实体接管）",
        not hasattr(switch_mod, "VanwardRangeHoodSwitch"),
        [name for name in dir(switch_mod) if "RangeHood" in name],
    )

    # 档案开关：烟机电源 / 照明按档案下标写入
    profiles = profile_mod.load_profiles()
    hood_entry = {
        const.CONF_DEVICE_TYPE: "吸油烟机",
        const.CONF_MODEL: "CXW-310-L13Q",
        const.CONF_SERIES: "310",
        const.CONF_DEVICE_ID: "hood1",
    }
    hood = profile_mod.match_profile(hood_entry, profiles)
    check("10-3 烟机命中 492 档案", hood is not None and hood.id == "range_hood_492", hood)

    written = []

    class HoodClient:
        available = True

        async def async_write_profile(self, profile, field, value):
            written.append((profile.id, field.key, value))
            return True

    data = {
        "ws_client": HoodClient(),
        "entry_data": hood_entry,
        "device_info": {},
    }
    light = profile_entities.ProfileSwitch(
        FakeHass3(), data, "hood1", hood, hood.field_by_key("light")
    )
    light.async_write_ha_state = lambda: None
    raw = [0] * 19
    raw[0], raw[1], raw[2], raw[5], raw[6], raw[8] = 0, 1, 0, 1, 2, 0
    light._handle_state_update({"raw": list(raw)})
    check("10-4 照明回读为关", light.is_on is False, light.is_on)
    check("10-5 开机后照明可用", light.available is True, light.available)
    await light.async_turn_on()
    check(
        "10-6 照明按档案字段下发（写 6 = 1）",
        written and written[-1] == ("range_hood_492", "light", 1),
        written,
    )
    raw[1] = 0
    light._handle_state_update({"raw": list(raw)})
    check("10-7 关机后照明置灰", light.available is False, light.available)

    # 云端未连接时不影响界面
    data3 = dict(data)
    data3["ws_client"] = None
    light3 = profile_entities.ProfileSwitch(
        FakeHass3(), data3, "hood1", hood, hood.field_by_key("light")
    )
    light3.async_write_ha_state = lambda: None
    raised = False
    try:
        await light3.async_turn_on()
    except core.HomeAssistantError:
        raised = True
    check("10-8 云端未连接时界面明确报错", raised, raised)
    check("10-9 云端客户端为空时实体不可用", light3.available is False, light3.available)

    # 热水器云端零冷水开关：单巡航 bit7 / 水增压 bit5，低 4 位模式不参与判断
    class CruiseClient:
        def __init__(self):
            self.connected = True
            self.calls = []

        @property
        def available(self):
            return self.connected

        async def async_set_single_cruise(self, on):
            self.calls.append(("single", on))
            return True

        async def async_set_boost(self, on):
            self.calls.append(("boost", on))
            return True

    cruise_client = CruiseClient()
    cruise_data = {"entry_data": {const.CONF_DEVICE_ID: "cruise123"}}
    single = switch_mod.VanwardFlagSwitch(
        FakeHass3(), cruise_client, None, {}, cruise_data["entry_data"],
        "entry-cruise", MODE_CLOUD, "单巡航", "single_cruise",
        local.FLAG_SINGLE_CRUISE, "mdi:sync",
    )
    boost = switch_mod.VanwardFlagSwitch(
        FakeHass3(), cruise_client, None, {}, cruise_data["entry_data"],
        "entry-cruise", MODE_CLOUD, "水增压", "boost",
        local.FLAG_BOOST, "mdi:water-booster",
    )
    single_writes = []
    single.async_write_ha_state = lambda: single_writes.append(True)
    boost.async_write_ha_state = lambda: None

    single._handle_state_update({"source": "cloud", "cruise_mode_code": 0x80, "power": True})
    check("10-9b 云端单巡航按 bit7 回读", single._attr_is_on is True, single._attr_is_on)
    single._handle_state_update({"source": "cloud", "cruise_mode_code": 0x00, "power": True})
    check("10-9c 云端单巡航 bit7 清 0 后关闭", single._attr_is_on is False, single._attr_is_on)
    before = len(single_writes)
    single._handle_state_update({"source": "cloud", "cruise_mode_code": 0x00, "power": True})
    check(
        "10-9c2 状态没变也刷新一次可用性",
        len(single_writes) == before + 1,
        (before, len(single_writes)),
    )
    boost._handle_state_update({"source": "cloud", "cruise_mode_code": 0xA0, "power": True})
    check("10-9d 云端水增压按 bit5 回读", boost._attr_is_on is True, boost._attr_is_on)
    boost._handle_state_update({"source": "cloud", "cruise_mode_code": 0x80, "power": True})
    check("10-9e 云端水增压 bit5 清 0 后关闭", boost._attr_is_on is False, boost._attr_is_on)

    await single.async_turn_on()
    await single.async_turn_off()
    await boost.async_turn_on()
    check(
        "10-9f 云端零冷水开关走各自方法",
        cruise_client.calls == [("single", True), ("single", False), ("boost", True)],
        cruise_client.calls,
    )

    # 热水器关机后：单巡航 / 水增压置灰且拒绝打开，不能再顺手开机
    single._handle_state_update({"source": "cloud", "cruise_mode_code": 0x00, "power": False})
    boost._handle_state_update({"source": "cloud", "cruise_mode_code": 0x00, "power": False})
    before_calls = list(cruise_client.calls)
    rejected = False
    try:
        await single.async_turn_on()
    except Exception:
        rejected = True
    check(
        "10-9g 热水器关闭时单巡航不可用",
        single.available is False,
        single.available,
    )
    check(
        "10-9h 热水器关闭时单巡航拒绝打开且不下发",
        rejected and cruise_client.calls == before_calls,
        cruise_client.calls,
    )
    rejected = False
    try:
        await boost.async_turn_on()
    except Exception:
        rejected = True
    check(
        "10-9i 热水器关闭时水增压拒绝打开且不下发",
        boost.available is False
        and rejected
        and cruise_client.calls == before_calls,
        (boost.available, cruise_client.calls),
    )

    # 水增压即使上一次留着重开状态，热水器关机后也不允许再操作（包括关闭）
    boost._handle_state_update(
        {"source": "cloud", "cruise_mode_code": 0x20, "power": True}
    )
    boost._handle_state_update(
        {"source": "cloud", "cruise_mode_code": 0x20, "power": False}
    )
    before_calls = list(cruise_client.calls)
    rejected = False
    try:
        await boost.async_turn_off()
    except Exception:
        rejected = True
    check(
        "10-9i2 水增压留开但热水器关闭时整体置灰且拒绝操作",
        boost._attr_is_on is True
        and boost.available is False
        and rejected
        and cruise_client.calls == before_calls,
        (boost._attr_is_on, boost.available, cruise_client.calls),
    )
    fresh = switch_mod.VanwardFlagSwitch(
        FakeHass3(), cruise_client, None, {}, cruise_data["entry_data"],
        "entry-fresh", MODE_CLOUD, "单巡航", "single_cruise",
        local.FLAG_SINGLE_CRUISE, "mdi:sync",
    )
    check(
        "10-9j 首帧未到时不显示可用，避免提前开机",
        fresh.available is False,
        fresh.available,
    )

    # 卫浴模式 / 38℃ / 42℃ 按钮：关机时置灰且拒绝执行
    class HeaterModeClient:
        def __init__(self):
            self.available = True
            self.calls = []

        async def async_set_temperature(self, value):
            self.calls.append(("temp", value))
            return True

        async def async_set_bath_mode(self, code):
            self.calls.append(("bath", code))
            return True

    power = state_mod.VanwardStateStore()
    power.set_power(False)
    heater_client = HeaterModeClient()
    entry_data = {const.CONF_DEVICE_ID: "mode123"}
    preset = button_mod.VanwardPresetButton(
        FakeHass3(), heater_client, None, None, power, {}, entry_data,
        "entry-mode", "38", MODE_CLOUD,
    )
    preset.async_write_ha_state = lambda: None
    check("10-9k 关机时 38℃ 按钮不可用", preset.available is False, preset.available)
    rejected = False
    try:
        await preset.async_press()
    except Exception:
        rejected = True
    check(
        "10-9l 关机时 38℃ 按钮拒绝执行",
        rejected and heater_client.calls == [],
        heater_client.calls,
    )
    power.set_power(True)
    check("10-9m 开机后 38℃ 按钮恢复可用", preset.available is True, preset.available)
    await preset.async_press()
    check(
        "10-9n 开机后 38℃ 按钮正常下发",
        heater_client.calls == [("temp", 38)],
        heater_client.calls,
    )

    bath = select_mod.VanwardBathModeSelect(
        FakeHass3(), heater_client, None, {}, entry_data, "entry-mode", MODE_CLOUD
    )
    bath.async_write_ha_state = lambda: None
    bath._handle_state_update({"power": False, "bath_mode": "普通"})
    check("10-9o 关机时卫浴模式不可用", bath.available is False, bath.available)
    before_calls = list(heater_client.calls)
    rejected = False
    try:
        await bath.async_select_option("洗漱")
    except Exception:
        rejected = True
    check(
        "10-9p 关机时卫浴模式拒绝切换",
        rejected and heater_client.calls == before_calls,
        heater_client.calls,
    )
    bath._handle_state_update({"power": True, "bath_mode": "普通"})
    check("10-9q 开机后卫浴模式恢复可用", bath.available is True, bath.available)
    await bath.async_select_option("洗漱")
    check(
        "10-9r 开机后卫浴模式正常下发",
        heater_client.calls[-1] == ("bath", 17),
        heater_client.calls,
    )

    # 云端控制 + 本地 UDP 补状态时，「控制通道」不能被 source=local 改成「本地控制」
    channel_data = {
        const.CONF_DEVICE_IP: "192.168.1.11",
        const.CONF_FID: "fid-1",
    }
    channel = sensor_mod.VanwardChannelSensor(
        FakeHass3(), "entry-channel", {}, channel_data, control_mode=MODE_CLOUD
    )
    channel.async_write_ha_state = lambda: None
    channel._handle_state_update({"source": "local"})
    check(
        "10-9s 云端模式下本地补状态不改控制通道",
        channel._attr_native_value == "云端控制"
        and channel.extra_state_attributes["state_source"] == "local"
        and channel.extra_state_attributes["local_state_supplement"] is True,
        channel.extra_state_attributes,
    )
    channel_local = sensor_mod.VanwardChannelSensor(
        FakeHass3(), "entry-channel-local", {}, channel_data, control_mode=MODE_LOCAL
    )
    channel_local.async_write_ha_state = lambda: None
    channel_local._handle_state_update({"source": "cloud"})
    check(
        "10-9t 本地模式下云端帧也不改控制通道",
        channel_local._attr_native_value == "本地控制"
        and channel_local.extra_state_attributes["control_mode"] == "local",
        channel_local.extra_state_attributes,
    )

    # 1.4.2：烟机控制已改为档案实体 + range_hood_command 整帧校验，
    # 旧的 VanwardRangeHoodSwitch / VanwardCloudPowerSwitch 已删除，
    # 具体组帧与置灰行为见 10-3…10-9 与 12-16…12-21。
    check(
        "10-10 烟机专用实体类已移除",
        not hasattr(switch_mod, "VanwardRangeHoodSwitch")
        and not hasattr(switch_mod, "VanwardCloudPowerSwitch"),
        [name for name in dir(switch_mod) if "Hood" in name or "Power" in name],
    )


# ================================================================ 11. 多设备隔离 / 可用性 / MQTT 唯一 ID
class RecordingMqtt:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload="", retain=False, qos=0):
        self.published.append((topic, payload))


async def scoping_tests():
    # 云端客户端：信号必须带条目 ID
    ws_client = object.__new__(ws.VanwardWSClient)
    ws_client._entry_id = "entry-a"
    ws_client._device_id = "dev1"
    check("11-1 云端信号带条目 ID", ws_client._signal == "state_entry-a", ws_client._signal)
    ws_client._entry_id = ""
    check("11-2 没有条目时退回设备号", ws_client._signal == "state_dev1", ws_client._signal)

    # 本地客户端：派发到本条目的信号
    sent = []
    dispatcher = sys.modules["homeassistant.helpers.dispatcher"]
    original_send = dispatcher.async_dispatcher_send
    dispatcher.async_dispatcher_send = lambda hass, signal, state: sent.append((signal, state))
    local_client = local.VanwardLocalClient(FakeHass2(), entry_id="entry-b")
    local_client._dispatch({"x": 1})
    dispatcher.async_dispatcher_send = original_send
    check("11-3 本地信号按条目隔离", bool(sent) and sent[0][0] == "state_entry-b", sent)

    # 可用性：启动即算可用（不因「还没收到第一帧」显示不可用）
    local_client._running = True
    local_client._sock = FakeSock()
    local_client._started_at = time.time()
    local_client.last_seen = 0
    check("11-4 刚启动没状态也显示可用", local_client.available is True, local_client.available)
    local_client._started_at = time.time() - 999
    check("11-4b 启动超时仍无首帧判离线", local_client.available is False, local_client.available)
    local_client._started_at = time.time()
    local_client.last_seen = time.time() - 999
    check("11-5 超时后判离线", local_client.available is False, local_client.available)
    local_client._running = False
    check("11-6 未启动不可用", local_client.available is False, local_client.available)

    # MQTT 发现：唯一 ID / 发现主题按设备号尾号区分
    old_sleep = time.sleep
    time.sleep = lambda *a, **k: None
    mqtt_a = RecordingMqtt()
    core._send_discovery_configs(
        mqtt_a, {**HEATER, const.CONF_DEVICE_ID: "aaaaaa111111"}
    )
    mqtt_b = RecordingMqtt()
    core._send_discovery_configs(
        mqtt_b, {**HEATER, const.CONF_DEVICE_ID: "bbbbbb222222"}
    )
    time.sleep = old_sleep

    def climate_of(recorder):
        for topic, payload in recorder.published:
            if topic.startswith("homeassistant/climate/"):
                return topic, json.loads(payload)
        return "", {}

    topic_a, config_a = climate_of(mqtt_a)
    topic_b, config_b = climate_of(mqtt_b)
    check(
        "11-7 MQTT 唯一 ID 带设备尾号",
        config_a.get("unique_id") == "wh100_111111"
        and config_b.get("unique_id") == "wh100_222222",
        (config_a.get("unique_id"), config_b.get("unique_id")),
    )
    check(
        "11-8 MQTT 发现主题也不冲突",
        topic_a != topic_b and "111111" in topic_a and "222222" in topic_b,
        (topic_a, topic_b),
    )

    # 状态 / 命令主题按设备区分：多台同时开 MQTT 不写同一组主题
    topics_a = const.mqtt_topics({**HEATER, const.CONF_DEVICE_ID: "aaaaaa111111"})
    topics_b = const.mqtt_topics({**HEATER, const.CONF_DEVICE_ID: "bbbbbb222222"})
    check(
        "11-9 状态主题按设备区分",
        all(
            topics_a[key] != topics_b[key] and "111111" in topics_a[key]
            for key in topics_a
        ),
        topics_a,
    )
    check(
        "11-10 气候发现里的状态/命令主题分开且带尾号",
        config_a.get("mode_command_topic") == topics_a["mode_cmd"]
        and config_a.get("temperature_command_topic") == topics_a["temp_cmd"]
        and config_a.get("mode_state_topic") == topics_a["mode_state"]
        and config_a.get("temperature_state_topic") == topics_a["temp_state"]
        and topics_a["mode_state"] != topics_a["mode_cmd"]
        and "111111" in config_a.get("mode_command_topic", "")
        and config_a.get("mode_command_topic") != config_b.get("mode_command_topic"),
        (config_a.get("mode_command_topic"), config_a.get("mode_state_topic")),
    )

    # 本地 / 云端状态都走同一个发布器：只写自己的状态主题，不碰命令主题
    publisher_a = RecordingMqtt()
    core.mqtt_state_publisher(publisher_a, topics_a)(
        {"switch": "打开", "power": True, "set_temp": 45, "current_temp": 41}
    )
    pub_topics = [topic for topic, _ in publisher_a.published]
    check(
        "11-11 状态发布只写状态主题，不碰命令主题",
        bool(pub_topics)
        and all("111111" in topic for topic in pub_topics)
        and not any("222222" in topic for topic in pub_topics)
        and topics_a["temp_state"] in pub_topics
        and topics_a["mode_state"] in pub_topics
        and topics_a["temp_cmd"] not in pub_topics
        and topics_a["mode_cmd"] not in pub_topics,
        pub_topics,
    )

    # 云端状态也走同一个发布器（之前云端控制时 MQTT 完全没有状态）
    cloud_pub = RecordingMqtt()
    core.mqtt_state_publisher(cloud_pub, topics_a)(
        {"power": True, "switch": "打开", "set_temp": 42, "current_temp": 40}
    )
    cloud_topics = [topic for topic, _ in cloud_pub.published]
    check(
        "11-11b 云端状态也会发到本设备 MQTT 主题",
        topics_a["mode_state"] in cloud_topics
        and topics_a["temp_state"] in cloud_topics
        and topics_a["sensor_dqsw"] in cloud_topics,
        cloud_topics,
    )

    # MQTT 客户端保存本设备主题（connect 时据此订阅，不再订阅旧固定主题）
    client_a = mqtt_mod.MQTTClient(
        FakeHass2(), "127.0.0.1", 1883, entry_id="entry-a", topics=topics_a
    )
    check(
        "11-12 MQTT 客户端按本设备主题订阅",
        client_a.topics["mode_cmd"] == topics_a["mode_cmd"]
        and client_a.topics["temp_cmd"] == topics_a["temp_cmd"],
        client_a.topics,
    )

    # retained 命令不能在重载 / 云端切本地时重放，否则旧 heat 会把热水器打开
    loop_calls = []
    client_a.hass = types.SimpleNamespace(
        loop=types.SimpleNamespace(
            call_soon_threadsafe=lambda *args: loop_calls.append(args)
        )
    )
    retained = types.SimpleNamespace(
        topic=topics_a["mode_cmd"], payload=b"heat", retain=True
    )
    client_a._on_message(None, None, retained)
    check("11-12a MQTT retained 命令被忽略", loop_calls == [], loop_calls)
    live = types.SimpleNamespace(
        topic=topics_a["mode_cmd"], payload=b"heat", retain=False
    )
    client_a._on_message(None, None, live)
    check(
        "11-12b MQTT 实时命令照常派发",
        len(loop_calls) == 1
        and loop_calls[0][2] == mqtt_mod.signal_command_received("entry-a"),
        loop_calls,
    )

    # 设备页的「MQTT 主题」诊断实体：完整主题清单
    topic_entity = sensor_mod.VanwardMqttTopicSensor(
        FakeHass2(),
        "entry-a",
        {},
        {
            **HEATER,
            const.CONF_DEVICE_ID: "aaaaaa111111",
            "host": "192.168.1.10",
            "port": 1883,
        },
        topics_a,
    )
    attrs = topic_entity.extra_state_attributes
    check(
        "11-13 MQTT 主题实体显示 broker 与尾号",
        topic_entity._attr_native_value == "192.168.1.10:1883"
        and attrs["topic_suffix"] == "111111",
        (topic_entity._attr_native_value, attrs.get("topic_suffix")),
    )
    check(
        "11-14 MQTT 主题实体列出命令与状态主题",
        attrs["temperature_command_topic"] == topics_a["temp_cmd"]
        and attrs["temperature_state_topic"] == topics_a["temp_state"]
        and attrs["mode_command_topic"] == topics_a["mode_cmd"]
        and attrs["mode_state_topic"] == topics_a["mode_state"]
        and len(attrs["sensor_state_topics"]) == 9
        and all(attrs["sensor_state_topics"].values()),
        attrs,
    )
    check(
        "11-15 MQTT 主题清单按中文名逐行列出完整主题",
        "实时水流量（状态）：homeassistant/sensor/wanghe_sensor_sscs_111111/state"
        in attrs["主题清单"]
        and "实时水流量（发现）：homeassistant/sensor/wanghe_sensor_sscs_111111/config"
        in attrs["主题清单"]
        and "目标温度（状态）：homeassistant/climate/wanghe_111111/state"
        in attrs["主题清单"]
        and len(attrs["主题清单"]) == 27,
        attrs["主题清单"],
    )


# ================================================================ 12. 设备档案
async def profile_tests():
    """1.4.0：档案加载 / 匹配 / 写数组重排 / 实体读写."""
    profiles = profile_mod.load_profiles()
    check("12-1 内置档案加载", len(profiles) >= 4, [item.id for item in profiles])

    boiler_entry = {
        const.CONF_DEVICE_TYPE: "燃气壁挂炉",
        const.CONF_SERIES: "B5",
        const.CONF_MODEL: "L1PB26",
    }
    dishwasher_entry = {const.CONF_DEVICE_TYPE: "洗碗机", const.CONF_SERIES: "BF05"}
    dishwasher_generic_entry = {const.CONF_DEVICE_TYPE: "洗碗机", const.CONF_SERIES: "WQP9"}
    dishwasher_unknown_entry = {const.CONF_DEVICE_TYPE: "洗碗机", const.CONF_SERIES: "ZZ9"}
    purifier_entry = {
        const.CONF_DEVICE_TYPE: "净水器",
        const.CONF_MODEL: "VRO-S503",
    }
    purifier_unknown_entry = {
        const.CONF_DEVICE_TYPE: "净水器",
        const.CONF_MODEL: "OTHER-9000",
    }
    unknown_entry = {const.CONF_DEVICE_TYPE: "电热水器"}

    boiler = profile_mod.match_profile(boiler_entry, profiles)
    dishwasher = profile_mod.match_profile(dishwasher_entry, profiles)
    dishwasher_generic = profile_mod.match_profile(dishwasher_generic_entry, profiles)
    dishwasher_unknown = profile_mod.match_profile(dishwasher_unknown_entry, profiles)
    purifier = profile_mod.match_profile(purifier_entry, profiles)
    purifier_unknown = profile_mod.match_profile(purifier_unknown_entry, profiles)
    check(
        "12-2 按品类 / 系列匹配档案",
        boiler is not None and boiler.id == "boiler_252"
        and dishwasher is not None and dishwasher.id == "dishwasher_511"
        and dishwasher_generic is not None and dishwasher_generic.id == "dishwasher_496"
        and dishwasher_unknown is None
        and purifier is not None and purifier.id == "purifier_483"
        and purifier_unknown is None,
        (
            boiler and boiler.id,
            dishwasher and dishwasher.id,
            dishwasher_generic and dishwasher_generic.id,
            dishwasher_unknown and dishwasher_unknown.id,
            purifier and purifier.id,
            purifier_unknown and purifier_unknown.id,
        ),
    )
    check(
        "12-3 未收录品类不硬套档案",
        profile_mod.match_profile(unknown_entry, profiles) is None,
    )
    check(
        "12-3b 未上报系列的锅炉不再被单字母系列误命中",
        profile_mod.match_profile(
            {const.CONF_DEVICE_TYPE: "燃气壁挂炉", const.CONF_MODEL: "L1PB26"},
            profiles,
        )
        is None,
    )

    # 壁挂炉回读数组 -> 15 项写数组
    read = [0] * 44
    read[0], read[1], read[5] = 0, 1, 1
    read[12], read[13], read[14], read[15] = 40, 41, 55, 50
    read[16], read[17], read[18] = 5, 3, 22
    read[26], read[35], read[36] = 1, 1, 38
    write = boiler.build_write(read)
    check(
        "12-4 壁挂炉写数组按 write_map 重排",
        write == [1, 40, 55, 0, 3, 1, 1, 0, 0, 0, 0, 0, 0, 1, 38],
        write,
    )
    check(
        "12-5 洗碗机写数组 7 项",
        dishwasher.build_write([0, 1, 3, 0, 0, 0, 0, 0, 2, 0, 0, 0, 1]) == [1, 3, 0, 0, 2, 0, 1],
        dishwasher.build_write([0, 1, 3, 0, 0, 0, 0, 0, 2, 0, 0, 0, 1]),
    )
    check(
        "12-6 净水器冲洗是按钮写 1",
        purifier.field_by_key("flush").platform == "button"
        and purifier.field_by_key("flush").write == 1,
        purifier.field_by_key("flush"),
    )

    # 档案下发：HTTP 优先，写数组只改目标位
    client = ws.VanwardWSClient(
        types.SimpleNamespace(),
        {const.CONF_DEVICE_ID: "dev1", const.CONF_SERIES: "252", const.CONF_MODEL: "L1"},
        entry_id="e1",
    )
    client._read_status = list(read)
    sent = []

    async def fake_http(status):
        sent.append(list(status))
        return True

    client.async_send_status_http = fake_http
    ok = await client.async_write_profile(boiler, boiler.field_by_key("bath_set_temp"), 45)
    check(
        "12-7 档案下发走 HTTP 且只改目标位",
        ok and len(sent) == 1 and len(sent[0]) == 15
        and sent[0][1] == 45 and sent[0][0] == 1 and sent[0][14] == 38,
        sent,
    )

    # HTTP 失败回退 websocket 整包
    client2 = ws.VanwardWSClient(
        types.SimpleNamespace(),
        {const.CONF_DEVICE_ID: "dev2", const.CONF_SERIES: "252"},
        entry_id="e2",
    )
    client2._read_status = list(read)
    sent2 = []

    async def fail_http(status):
        return False

    async def fake_ws(status, *, update_cache, http_fallback=True):
        sent2.append((list(status), update_cache, http_fallback))
        return True

    client2.async_send_status_http = fail_http
    client2._async_send_update = fake_ws
    ok2 = await client2.async_write_profile(boiler, boiler.field_by_key("heat_set_temp"), 60)
    check(
        "12-8 HTTP 失败回退 websocket 且不改缓存",
        ok2 and sent2 and sent2[0][1] is False and sent2[0][2] is False
        and sent2[0][0][2] == 60,
        sent2,
    )
    check(
        "12-9 越界写下标被拒绝",
        await client2.async_write_profile(
            boiler,
            types.SimpleNamespace(key="bad", write=99, read=1, valid_values=()),
            1,
        )
        is False,
    )
    # 1.4.2：回读缺项时拒绝整帧，不能把缺失位补 0 下发
    check(
        "12-9a 回读缺项拒绝整帧（不补 0）",
        boiler.build_write([0, 1, 2]) == [],
        boiler.build_write([0, 1, 2]),
    )

    # 实体：电源 / 下拉 / 数值 / 传感器
    data = {
        "ws_client": client,
        "entry_data": {**boiler_entry, const.CONF_DEVICE_ID: "dev1"},
        "device_info": {},
    }
    power = profile_entities.ProfileSwitch(
        types.SimpleNamespace(), data, "e1", boiler, boiler.field_by_key("power")
    )
    power.async_write_ha_state = lambda: None  # 桩里没有 HA Entity 基类
    power._handle_state_update({"raw": list(read)})
    check("12-10 档案电源开关回读", power.is_on is True, power.is_on)
    check(
        "12-11 电源沿用旧 unique_id 避免重复实体",
        power._attr_unique_id.endswith("_cloud_power"),
        power._attr_unique_id,
    )
    mode = profile_entities.ProfileSelect(
        types.SimpleNamespace(), data, "e1", boiler, boiler.field_by_key("heat_mode")
    )
    mode.async_write_ha_state = lambda: None
    mode._handle_state_update({"raw": list(read)})
    check("12-12 档案下拉回读成文案", mode.current_option == "自动", mode.current_option)
    temp = profile_entities.ProfileNumber(
        types.SimpleNamespace(), data, "e1", boiler, boiler.field_by_key("bath_set_temp")
    )
    temp.async_write_ha_state = lambda: None
    temp._handle_state_update({"raw": list(read)})
    check("12-13 档案数值回读", temp.native_value == 40, temp.native_value)
    gas = profile_entities.ProfileSensor(
        types.SimpleNamespace(), data, "e1", boiler, boiler.field_by_key("real_time_gas")
    )
    gas.async_write_ha_state = lambda: None
    gas._handle_state_update({"raw": list(read)})
    check("12-14 传感器倍率换算", gas.native_value == 0, gas.native_value)
    # __init__.py 里打印档案日志用到这些字段，漏导入会在加载条目时 NameError
    check(
        "12-15 入口模块导入了设备字段常量",
        all(
            hasattr(core, name)
            for name in ("CONF_SERIES", "CONF_MODEL", "CONF_DEVICE_TYPE", "CONF_ALIAS")
        ),
        [name for name in ("CONF_SERIES", "CONF_MODEL") if not hasattr(core, name)],
    )


    # 1.4.2：烟机整帧校验（照明 / 模式 / 风速 / 延时任一缺失或非法都拒绝整帧）
    hood = profile_mod.match_profile(
        {
            const.CONF_DEVICE_TYPE: "吸油烟机",
            const.CONF_MODEL: "CXW-310-L13Q",
            const.CONF_SERIES: "310",
        },
        profiles,
    )
    hood465 = profile_mod.match_profile(
        {const.CONF_DEVICE_TYPE: "吸油烟机", const.CONF_SERIES: "9999", const.CONF_MODEL: "CXW-200-X"},
        profiles,
    )
    check(
        "12-16 烟机按系列命中 492 / 默认 465 档案",
        hood is not None and hood.id == "range_hood_492"
        and hood465 is not None and hood465.id == "range_hood_465",
        (hood and hood.id, hood465 and hood465.id),
    )
    hood_read = [0] * 19
    hood_read[0], hood_read[1], hood_read[2], hood_read[3], hood_read[4] = 0, 1, 0, 0, 0
    hood_read[5], hood_read[6], hood_read[8] = 1, 2, 0
    hood_read[10], hood_read[11], hood_read[18] = 7, 8, 9
    hood_client = ws.VanwardWSClient(
        types.SimpleNamespace(),
        {const.CONF_DEVICE_ID: "hood1", const.CONF_SERIES: "310"},
        entry_id="hood1",
    )
    hood_client._read_status = list(hood_read)
    frame = hood_client.range_hood_command(hood)
    check(
        "12-17 烟机控制帧按档案重排（照明在写 6）",
        frame == [1, 0, 0, 0, 1, 2, 0, 7, 8, 9],
        frame,
    )
    frame2 = hood_client.range_hood_command(hood, light=1)
    check("12-18 只切照明不改风速", frame2[5] == 2 and frame2[6] == 1, frame2)
    hood_read[5] = 2  # 模式非法（2 从不下发，不在允许值内）
    hood_client._read_status = list(hood_read)
    check("12-19 模式非法时拒绝整帧", hood_client.range_hood_command(hood) == [])
    hood_read[5], hood_read[8] = 0, 100
    hood_client._read_status = list(hood_read)
    check("12-20 默认档案照明值为 100", hood_client.range_hood_command(hood465)[6] == 100)

    # 关机发全 0 完整数组
    hood_read[8] = 0
    hood_client._read_status = list(hood_read)
    sent_frames = []

    async def fake_send(status, *, update_cache=True, http_fallback=True):
        sent_frames.append(list(status))
        return True

    hood_client._async_send_update = fake_send
    ok_off = await hood_client.async_set_range_hood(hood, power=0)
    check(
        "12-21 烟机关机发全 0 数组",
        ok_off and sent_frames and set(sent_frames[-1]) == {0} and len(sent_frames[-1]) == 19,
        sent_frames,
    )

    # 1.5.0：value_map 写成 "0": "待机"，键是原始值、值是文案。
    # 以前读反了（文案当键）会让所有条目挤在 0 上，只留最后一条。
    work_state = dishwasher.field_by_key("work_state")
    check(
        "12-22 档案 value_map 按原始值映射文案",
        work_state.value_map == {0: "待机", 1: "运行", 2: "完成"},
        work_state.value_map,
    )
    state_sensor = profile_entities.ProfileSensor(
        types.SimpleNamespace(), data, "e1", dishwasher, work_state
    )
    state_sensor.async_write_ha_state = lambda: None
    dw_read = [0, 1, 3, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0]
    state_sensor._handle_state_update({"raw": list(dw_read)})
    check(
        "12-23 洗碗机工作状态回读成文案",
        state_sensor.native_value == "运行",
        state_sensor.native_value,
    )
    dw_read[6] = 0
    state_sensor._handle_state_update({"raw": list(dw_read)})
    check(
        "12-24 待机不再被最后一条文案覆盖",
        state_sensor.native_value == "待机",
        state_sensor.native_value,
    )
    dw_read[6] = 9
    state_sensor._handle_state_update({"raw": list(dw_read)})
    check(
        "12-25 未定义的回读值显示 未知(原值)",
        state_sensor.native_value == "未知(9)",
        state_sensor.native_value,
    )


# ================================================================ 13. 条目启动冒烟
class _FakeConfig:
    def path(self, *parts):
        return str(Path("C:/tmp") / Path(*parts))


class _FakeConfigEntries:
    def __init__(self):
        self.platform_calls = []

    async def async_forward_entry_setups(self, entry, platforms):
        self.platform_calls.append(list(platforms))
        return True


class _FakeSetupHass:
    def __init__(self):
        self.data = {}
        self.config = _FakeConfig()
        self.config_entries = _FakeConfigEntries()

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeEntry:
    entry_id = "hood-entry"
    title = "CXW-310-L13Q"
    version = 4
    data = {
        # 不填手机号：ws 不启动，冒烟测试只验证装配流程
        const.CONF_DEVICE_ID: "abcdef123456",
        const.CONF_ALIAS: "厨房烟机",
        const.CONF_DEVICE_TYPE: "吸油烟机",
        const.CONF_MODEL: "CXW-310-L13Q",
        const.CONF_SERIES: "310",
        const.CONF_IS_WATER_HEATER: False,
        const.CONF_CONTROL_MODE: const.CONTROL_MODE_CLOUD,
    }

    def async_on_unload(self, callback):
        return None


# ================================================================ 14. 账号级单连接 / 复用登录
class _FakeSessionWS:
    def __init__(self):
        self.closed = False
        self.sent = []

    async def send_bytes(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True


async def shared_account_tests():
    # 14-1 已有条目时，添加第二台设备不再要求输账号密码
    existing = FakeEntry({
        **FAKE_ACCOUNT,
        const.CONF_ACCOUNT_PASSWORD: "pwd",
        const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID],
        const.CONF_MODEL: HEATER[const.CONF_MODEL],
    })
    hass = _FakeHass([existing])
    flow = cf.ConfigFlow()
    flow.hass = hass
    res = await flow.async_step_user(None)
    check("14-1 已有账号时跳过登录屏", res["step_id"] == "device", res)
    options = list(res["schema"].schema.values())[0].container
    check(
        "14-2 已有设备从下拉框排除",
        HEATER[const.CONF_DEVICE_ID] not in options
        and len([key for key in options if not key.startswith("__")]) == 2
        and "__login_other_account__" in options,
        options,
    )

    # 14-3 只剩已添加的设备时回到账号选择，保留「使用其它账号」出口
    old_fetch = cf.async_fetch_devices
    async def only_heater(h, uuid, token, domain):
        return [dict(HEATER)]
    cf.async_fetch_devices = only_heater
    try:
        flow = cf.ConfigFlow()
        flow.hass = _FakeHass([existing])
        res = await flow.async_step_user(None)
    finally:
        cf.async_fetch_devices = old_fetch
    check(
        "14-3 没有新设备时回到账号选择",
        res["type"] == "form"
        and res["step_id"] == "account"
        and "__new_account__" in list(res["schema"].schema.values())[0].container,
        res,
    )

    # 14-4 账号会话：同一手机号永远返回同一个会话
    hass2 = _FakeHass()
    data = {
        **FAKE_ACCOUNT,
        const.CONF_ACCOUNT_PASSWORD: "pwd",
        const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID],
    }
    session = ws.async_get_account_session(hass2, data)
    session2 = ws.async_get_account_session(
        hass2, {**data, const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID]}
    )
    check("14-4 同一账号共用一个会话", session is session2, (session, session2))
    other = ws.async_get_account_session(
        hass2, {**data, const.CONF_MOBILE: "13900000000"}
    )
    check("14-5 不同账号分开连接", other is not session, other)

    # 14-6 一次登录，两台设备各自拿到自己的状态
    client_a = ws.VanwardWSClient(hass2, data, entry_id="e1")
    client_b = ws.VanwardWSClient(
        hass2,
        {**data, const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID]},
        entry_id="e2",
    )
    session.register(client_a)
    session.register(client_b)
    session._ws = _FakeSessionWS()
    sent = []
    original_send = ws.async_dispatcher_send
    ws.async_dispatcher_send = (
        lambda hass, signal, *args: sent.append((signal, args[0] if args else None))
    )
    try:
        login = ws.pack_frame(
            ws.OP_LOGIN,
            {
                "Code": 0,
                "Devices": [
                    {
                        "DeviceId": HEATER[const.CONF_DEVICE_ID],
                        "Alias": HEATER[const.CONF_ALIAS],
                        "Product": {
                            "Model": HEATER[const.CONF_MODEL],
                            "Series": HEATER[const.CONF_SERIES],
                            "Type": HEATER[const.CONF_DEVICE_TYPE],
                        },
                        "isOnline": True,
                        "Status": LONG,
                    },
                    {
                        "DeviceId": HOOD[const.CONF_DEVICE_ID],
                        "Alias": HOOD[const.CONF_ALIAS],
                        "Product": {
                            "Model": HOOD[const.CONF_MODEL],
                            "Series": HOOD[const.CONF_SERIES],
                            "Type": HOOD[const.CONF_DEVICE_TYPE],
                        },
                        "isOnline": True,
                        "Status": [0, 1, 3, 0, 0, 2, 2, 0, 0, 0],
                    },
                ],
            },
        )
        session._handle_frame(login)
    finally:
        ws.async_dispatcher_send = original_send

    check("14-6 登录成功标记会话可用", session.available is True and session.connected is True)
    check(
        "14-6b 登录成功通知两台设备刷新可用性",
        "conn_e1" in [item[0] for item in sent]
        and "conn_e2" in [item[0] for item in sent],
        sent,
    )
    check(
        "14-7 两台设备各自解析到自己的状态",
        ("state_e1" in [item[0] for item in sent])
        and ("state_e2" in [item[0] for item in sent]),
        sent,
    )
    check(
        "14-8 第二台设备没有另建连接/信号串台",
        client_b._ws is None
        and client_b._read_status == [0, 1, 3, 0, 0, 2, 2, 0, 0, 0],
        (client_b._ws, client_b._read_status),
    )

    # 14-9 第二条目控制借账号会话发出
    ok = await client_b.async_set_status_index(1, 5)
    op, payload, _text = ws.unpack_frame(session._ws.sent[-1])
    check(
        "14-9 第二台设备复用唯一连接下发",
        ok and op == ws.OP_UPDATE and payload.get("Id") == HOOD[const.CONF_DEVICE_ID],
        (ok, payload),
    )

    # 14-10 第二条目启动时不自己建连接
    called = []
    async def fake_start():
        called.append(True)
    original_start = session.async_start
    session.async_start = fake_start
    try:
        client_c = ws.VanwardWSClient(
            hass2, {**data, const.CONF_DEVICE_ID: "dev-c"}, entry_id="e3"
        )
        await client_c.async_start()
    finally:
        session.async_start = original_start
    check(
        "14-10 第二条目 async_start 只是加入会话",
        called and client_c._task is None and client_c._session is session,
        (called, client_c._task),
    )
    session.unregister(client_c)

    # 14-11 配置流程优先用会话缓存，完全不重新登录
    hass3 = _FakeHass([existing])
    cached = ws.async_get_account_session(hass3, data)
    cached._devices = [dict(HOOD), dict(HEATER)]
    async def fail_fetch(*args, **kwargs):
        raise AssertionError("不应重新拉设备")
    old_fetch2 = cf.async_fetch_devices
    cf.async_fetch_devices = fail_fetch
    try:
        flow = cf.ConfigFlow()
        flow.hass = hass3
        res = await flow.async_step_user(None)
    finally:
        cf.async_fetch_devices = old_fetch2
    check(
        "14-11 有会话缓存时不重新登录",
        res["step_id"] == "device"
        and len(
            [
                key
                for key in list(res["schema"].schema.values())[0].container
                if not key.startswith("__")
            ]
        )
        == 1,
        res,
    )

    # 14-12 设备列表里的“使用其它账号”入口会回到账密登录屏
    flow2 = cf.ConfigFlow()
    flow2.hass = _FakeHass([existing])
    await flow2.async_step_user(None)
    res2 = await flow2.async_step_device(
        {const.CONF_DEVICE_ID: "__login_other_account__"}
    )
    check(
        "14-12 选择其它账号回到登录屏",
        res2["step_id"] == "user" and flow2._force_login,
        res2,
    )


async def shared_setup_tests():
    """两条配置条目都启动后，只应存在一个账号会话（一次登录）."""
    hass = _FakeSetupHass()
    started = []

    async def fake_start(session):
        started.append(session)

    original = ws.VanwardAccountSession.async_start
    ws.VanwardAccountSession.async_start = fake_start
    try:
        def make_entry(entry_id, device_id, alias):
            return types.SimpleNamespace(
                entry_id=entry_id,
                title=alias,
                version=4,
                async_on_unload=lambda callback: None,
                data={
                    const.CONF_MOBILE: "13800000000",
                    const.CONF_ACCOUNT_PASSWORD: "pwd",
                    const.CONF_UUID: "uuid-1",
                    const.CONF_TOKEN: "token-1",
                    const.CONF_WS_DOMAIN: "rubyusercomet.vanward.com",
                    const.CONF_DEVICE_ID: device_id,
                    const.CONF_ALIAS: alias,
                    const.CONF_DEVICE_TYPE: "吸油烟机",
                    const.CONF_MODEL: "CXW-1",
                    const.CONF_SERIES: "J5",
                    const.CONF_IS_WATER_HEATER: False,
                    const.CONF_CONTROL_MODE: const.CONTROL_MODE_CLOUD,
                    const.CONF_POWER_INDEX: 1,
                    const.CONF_POWER_ON_VALUE: 1,
                    const.CONF_POWER_OFF_VALUE: 0,
                },
            )

        await core.async_setup_entry(hass, make_entry("hood-a", "aaaa1111", "烟机 A"))
        await core.async_setup_entry(hass, make_entry("hood-b", "bbbb2222", "烟机 B"))
    finally:
        ws.VanwardAccountSession.async_start = original

    store = hass.data.get(ws.ACCOUNT_SESSIONS_KEY, {})
    check("14-13 两条条目共用一个账号会话", len(store) == 1, list(store))
    session = next(iter(store.values()), None)
    check(
        "14-14 两个条目都挂在同一会话上",
        session is not None and len(session._members) == 2,
        getattr(session, "_members", None),
    )


async def setup_smoke_tests():
    """跑一遍 async_setup_entry，抓 NameError / 字段缺失这类只在启动时炸的问题."""
    hass = _FakeSetupHass()
    entry = _FakeEntry()
    ok = await core.async_setup_entry(hass, entry)
    check("13-1 烟机条目能完成启动", ok is True, ok)
    info = hass.data.get(const.DOMAIN, {}).get(entry.entry_id) or {}
    check(
        "13-2 烟机按系列命中烟机档案",
        getattr(info.get("profile"), "id", None) == "range_hood_492",
        getattr(info.get("profile"), "id", None),
    )
    check(
        "13-3 非热水器平台含 number / button / switch",
        bool(hass.config_entries.platform_calls)
        and {"switch", "number", "button", "select", "sensor"}
        <= set(hass.config_entries.platform_calls[-1]),
        hass.config_entries.platform_calls,
    )
    check(
        "13-4 档案缓存不混进条目表",
        isinstance(hass.data.get("vanward_profiles"), list)
        and "profiles" not in hass.data.get(const.DOMAIN, {}),
        list(hass.data),
    )

    # 壁挂炉条目：走档案分支
    boiler_entry = types.SimpleNamespace(
        entry_id="boiler-entry",
        title="壁挂炉",
        version=4,
        async_on_unload=lambda callback: None,
        data={
            const.CONF_DEVICE_ID: "boiler123456",
            const.CONF_ALIAS: "采暖炉",
            const.CONF_DEVICE_TYPE: "燃气壁挂炉",
            const.CONF_MODEL: "L1PB26",
            const.CONF_SERIES: "B5",
            const.CONF_IS_WATER_HEATER: False,
            const.CONF_CONTROL_MODE: const.CONTROL_MODE_CLOUD,
        },
    )
    ok2 = await core.async_setup_entry(hass, boiler_entry)
    info2 = hass.data.get(const.DOMAIN, {}).get(boiler_entry.entry_id) or {}
    check(
        "13-5 壁挂炉条目命中档案并完成启动",
        ok2 is True and getattr(info2.get("profile"), "id", None) == "boiler_252",
        info2.get("profile"),
    )
    check(
        "13-6 档案条目仍然保留云端状态 / 电源等平台",
        "switch" in (hass.config_entries.platform_calls[-1])
        and "number" in (hass.config_entries.platform_calls[-1]),
        hass.config_entries.platform_calls[-1],
    )

    # 1.4.1 账号条目：两台设备共用一条条目，平台只 forward 一次
    account = types.SimpleNamespace(
        entry_id="account-1",
        title="万和智能（13800000000）",
        version=5,
        async_on_unload=lambda callback: None,
        data={
            const.CONF_MOBILE: "13800000000",
            const.CONF_ACCOUNT_PASSWORD: "pwd",
            const.CONF_UUID: "uuid-1",
            const.CONF_TOKEN: "token-1",
            const.CONF_WS_DOMAIN: "rubyusercomet.vanward.com",
            const.CONF_DEVICES: [
                {
                    const.CONF_DEVICE_ID: "hood-a",
                    const.CONF_ALIAS: "烟机 A",
                    const.CONF_DEVICE_TYPE: "吸油烟机",
                    const.CONF_MODEL: "CXW-1",
                    const.CONF_IS_WATER_HEATER: False,
                    const.CONF_CONTROL_MODE: const.CONTROL_MODE_CLOUD,
                },
                {
                    const.CONF_DEVICE_ID: "hood-b",
                    const.CONF_ALIAS: "烟机 B",
                    const.CONF_DEVICE_TYPE: "吸油烟机",
                    const.CONF_MODEL: "CXW-2",
                    const.CONF_IS_WATER_HEATER: False,
                    const.CONF_CONTROL_MODE: const.CONTROL_MODE_CLOUD,
                },
            ],
        },
    )
    original_start = ws.VanwardAccountSession.async_start
    before_calls = len(hass.config_entries.platform_calls)

    async def fake_account_start(session):
        return None

    ws.VanwardAccountSession.async_start = fake_account_start
    try:
        ok3 = await core.async_setup_entry(hass, account)
    finally:
        ws.VanwardAccountSession.async_start = original_start
    bucket = hass.data.get(const.DOMAIN, {})
    meta = bucket.get("account-1:__account__") or {}
    check(
        "13-7 账号条目装配两台设备",
        ok3 is True
        and len(meta.get("device_keys") or []) == 2
        and "account-1" in bucket
        and "account-1:hood-b" in bucket,
        meta,
    )
    check(
        "13-8 账号条目只 forward 一次平台",
        len(hass.config_entries.platform_calls) == before_calls + 1
        and hass.config_entries.platform_calls[-1],
        hass.config_entries.platform_calls,
    )


async def account_entry_tests():
    """1.4.1：一个账号条目下挂多台设备，追加而不是新建条目."""
    # 首次添加：标题是账号，设备列表只放 1 台
    flow = new_flow()
    await flow.async_step_user({const.CONF_MOBILE: "13800000000", PWD: "pwd"})
    res = await flow.async_step_device(
        {const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_CLOUD}
    )
    check(
        "15-1 新账号条目标题为「万和智能（手机号）」",
        res["type"] == "create_entry" and res["title"] == "万和智能（13800000000）",
        res,
    )
    check(
        "15-2 新条目写入 devices 列表",
        len(res["data"].get(const.CONF_DEVICES) or []) == 1
        and res["data"][const.CONF_DEVICES][0][const.CONF_DEVICE_ID] == HOOD[const.CONF_DEVICE_ID],
        res["data"].get(const.CONF_DEVICES),
    )

    # 已有账号条目：第二台设备追加进同一 data["devices"]
    first = {
        **HEATER,
        const.CONF_IS_WATER_HEATER: True,
        const.CONF_CONTROL_MODE: MODE_CLOUD,
    }
    entry = FakeEntry({**FAKE_ACCOUNT, **first, const.CONF_DEVICES: [first]})
    flow = cf.ConfigFlow()
    flow.hass = _FakeHass([entry])
    await flow.async_step_user(None)
    # 模拟复用会话时刷新了 token：追加设备必须把新凭据写回账号条目
    flow._account[const.CONF_TOKEN] = "refreshed-token"
    res = await flow.async_step_device(
        {const.CONF_DEVICE_ID: HOOD[const.CONF_DEVICE_ID], const.CONF_CONTROL_MODE: MODE_CLOUD}
    )
    devices = entry.data.get(const.CONF_DEVICES) or []
    check(
        "15-3 第二台设备追加到原账号条目",
        res["type"] == "abort" and res["reason"] == "device_added" and len(devices) == 2,
        (res, devices),
    )
    check(
        "15-4 追加后第一台配置不变",
        devices[0].get(const.CONF_DEVICE_ID) == HEATER[const.CONF_DEVICE_ID]
        and devices[0].get(const.CONF_DEVICE_IP) == HEATER[const.CONF_DEVICE_IP],
        devices[0] if devices else None,
    )
    check(
        "15-4b 追加设备把刷新后的账号凭据写回条目",
        entry.data.get(const.CONF_TOKEN) == "refreshed-token",
        entry.data.get(const.CONF_TOKEN),
    )

    # 配置页多设备：先选设备，再只改选中的那台
    hood = {
        **HOOD,
        const.CONF_IS_WATER_HEATER: False,
        const.CONF_CONTROL_MODE: MODE_CLOUD,
        const.CONF_POWER_INDEX: 1,
        const.CONF_POWER_ON_VALUE: 1,
        const.CONF_POWER_OFF_VALUE: 0,
    }
    multi = FakeEntry({**FAKE_ACCOUNT, **first, const.CONF_DEVICES: [first, hood]})
    flow = cf.ConfigFlow.async_get_options_flow(multi)
    flow.hass = FakeHass3()
    res = await flow.async_step_init()
    check("15-5 多设备配置先进入设备选择", res["step_id"] == "select_device", res["step_id"])
    res = await flow.async_step_select_device({"device_index": "1"})
    check(
        "15-6 选中第二台后进入它的配置页",
        res["step_id"] == "init" and "厨房烟机" in res["placeholders"]["device"],
        res.get("placeholders"),
    )
    res = await flow.async_step_init({const.CONF_CONTROL_MODE: MODE_CLOUD})
    saved = multi.data.get(const.CONF_DEVICES) or []
    check(
        "15-7 保存只改第二台，第一台 IP 不受影响",
        res["type"] == "create_entry"
        and saved[0].get(const.CONF_DEVICE_IP) == HEATER[const.CONF_DEVICE_IP]
        and saved[1].get(const.CONF_POWER_INDEX) == 1,
        saved,
    )

    # 设备卡片名称后带型号
    info = core.build_device_info(
        {
            const.CONF_DEVICE_ID: HEATER[const.CONF_DEVICE_ID],
            const.CONF_ALIAS: HEATER[const.CONF_ALIAS],
            const.CONF_DEVICE_TYPE: HEATER[const.CONF_DEVICE_TYPE],
            const.CONF_MODEL: HEATER[const.CONF_MODEL],
        }
    )
    check(
        "15-8 设备名称后显示型号",
        info.get("name") == f"{HEATER[const.CONF_ALIAS]}（{HEATER[const.CONF_MODEL]}）",
        info.get("name"),
    )
    # 1.5.0：只登记 (vanward, device_id)，不再借 MQTT 集成的命名空间，
    # 否则本设备的实体被并进 MQTT 自己管理的那张设备卡
    check(
        "15-9 设备标识只登记本集命名空间",
        info.get("identifiers") == {(const.DOMAIN, HEATER[const.CONF_DEVICE_ID])},
        info.get("identifiers"),
    )


# ================================================================ 16. 登录帧防护 / 账号失败重试
async def auth_guard_tests():
    class GuardHass:
        def __init__(self):
            self.data = {}
            self.config_entries = types.SimpleNamespace(async_entries=lambda domain: [])

        def async_create_task(self, coro):
            coro.close()
            return None

    sess = ws.VanwardAccountSession(
        GuardHass(), "13800000000", {const.CONF_MOBILE: "13800000000"}
    )
    sess._ws = None
    sess._handle_frame(ws.pack_frame(ws.OP_LOGIN, {}))
    check("16-1 空二进制登录帧不算登录成功", sess._login_ok is False, sess._login_ok)
    sess._handle_frame(ws.pack_frame(ws.OP_LOGIN, {"Code": 0, "Devices": []}))
    check("16-2 非空登录帧正常登录", sess._login_ok is True, sess._login_ok)

    notified = []

    async def fake_refresh():
        raise ws.VanwardAuthError("密码错误")

    async def fake_notify(err):
        notified.append(str(err))

    sess2 = ws.VanwardAccountSession(
        GuardHass(), "13900000000", {const.CONF_MOBILE: "13900000000"}
    )
    sess2._async_refresh_token = fake_refresh
    sess2._async_notify_auth_failure = fake_notify
    for _ in range(ws.AUTH_MAX_RETRIES):
        try:
            await sess2._async_session()
        except ws.VanwardError:
            pass
    check(
        "16-3 连续 3 次登录失败后停连并只提示一次",
        sess2._stop is True and len(notified) == 1 and sess2._auth_fail_count == 3,
        (sess2._stop, notified, sess2._auth_fail_count),
    )

    # 1.5.0：entry.async_start_reauth(hass) 是回调、返回 None，
    # 塞进 async_create_task 会抛 TypeError 并把停连标记一起跳过
    reauth_calls: list = []
    task_calls: list = []

    class ReauthEntry:
        data = {const.CONF_MOBILE: "13700000000"}

        def async_start_reauth(self, hass):
            reauth_calls.append((hass, self))

    reauth_entry = ReauthEntry()

    class ReauthHass:
        def __init__(self):
            self.data = {}
            self.config_entries = types.SimpleNamespace(
                async_entries=lambda domain: [reauth_entry]
            )

        def async_create_task(self, coro):
            task_calls.append(coro)
            coro.close()
            return None

    reauth_hass = ReauthHass()
    sess3 = ws.VanwardAccountSession(
        reauth_hass, "13700000000", {const.CONF_MOBILE: "13700000000"}
    )
    sess3._stop = False
    sess3._auth_fail_count = ws.AUTH_MAX_RETRIES
    await sess3._async_notify_auth_failure(ws.VanwardAuthError("密码错误"))
    check(
        "16-4 拉起 reauth 直接回调、不塞任务",
        reauth_calls == [(reauth_hass, reauth_entry)] and not task_calls,
        (reauth_calls, task_calls),
    )
    check("16-5 发通知前已置停连标记", sess3._stop is True, sess3._stop)

    # 1.5.0：重新认证页的密码框要和添加向导一样掩码，不能明文
    flow = cf.ConfigFlow()
    flow.hass = reauth_hass
    flow._reauth_mobile = "13700000000"
    form = await flow.async_step_reauth_confirm()
    pairs = list(form["schema"].schema.items())
    check(
        "16-6 重新认证密码框用密码选择器",
        form["step_id"] == "reauth_confirm"
        and len(pairs) == 1
        and pairs[0][0].key == PWD
        and pairs[0][1] == ("text_selector", {"type": "password"}),
        (form["step_id"], pairs),
    )


# ================================================================ 17. 管理员服务注册
async def admin_service_tests():
    """async_setup 必须用 helpers.service 的模块级函数注册管理员服务.

    1.4.2 曾误写成 ``hass.services.async_register_admin_service``，
    HA 的 ServiceRegistry 没有这个方法，整个集成 setup 直接 AttributeError。
    """
    calls = ADMIN_SERVICE_CALLS
    calls.clear()

    class FakeServices:
        def has_service(self, domain, service):
            return False

    class FakeConfig:
        def path(self, *parts):
            return str(ROOT)

    class FakeSetupHass:
        def __init__(self):
            self.data = {}
            self.services = FakeServices()
            self.config = FakeConfig()

        async def async_add_executor_job(self, func, *args):
            return func(*args)

    ok = await core.async_setup(FakeSetupHass(), {})
    schema = calls[0][3] if calls else None
    required = (
        [item.key for item in schema.schema if isinstance(item, Required)]
        if schema is not None
        else []
    )
    check(
        "17-1 async_setup 通过模块级函数注册管理员服务",
        ok is True
        and len(calls) == 1
        and calls[0][0] == const.DOMAIN
        and calls[0][1] == const.SERVICE_SET_STATUS
        and schema is not None
        and required == [const.CONF_DEVICE_ID],
        (calls, required),
    )


# ================================================================ 18. 全量审计修复
async def audit_fix_tests():
    """1.5.0 审计：烟机缺档案、档案非法值、重新认证统一走 _schedule_reload."""
    profiles = profile_mod.load_profiles()
    dishwasher = profile_mod.match_profile(
        {const.CONF_DEVICE_TYPE: "洗碗机", const.CONF_SERIES: "BF05"}, profiles
    )

    # 18-1：烟机控制默认 profile=None，以前会在 field_by_key 抛 AttributeError
    hood_client = ws.VanwardWSClient(
        types.SimpleNamespace(), {const.CONF_DEVICE_ID: "hood1"}, entry_id="h1"
    )
    hood_client._read_status = [2, 0, 0, 0, 0, 2, 0, 0, 0, 0]
    try:
        off = await hood_client.async_set_range_hood(None, power=0)
        on = await hood_client.async_set_range_hood(None, power=1)
        speed = await hood_client.async_set_range_hood(None, speed=2)
        error = ""
    except AttributeError as err:  # noqa: BLE001 - 回归点：以前就是这里炸
        off = on = speed = None
        error = str(err)
    check(
        "18-1 烟机缺档案时拒绝下发且不再抛 AttributeError",
        error == "" and off is False and on is False and speed is False,
        (error, off, on, speed),
    )

    # 18-2：档案整包下发前要校验 valid_values，非法值不能写到设备
    write_client = ws.VanwardWSClient(
        types.SimpleNamespace(), {const.CONF_DEVICE_ID: "d1"}, entry_id="d1"
    )
    write_client._read_status = [0, 1, 3, 0, 0, 0, 0, 0, 2, 0, 0, 0, 1]
    sent = []

    async def fake_http(status):
        sent.append(list(status))
        return True

    write_client.async_send_status_http = fake_http
    delay_field = types.SimpleNamespace(
        key="delay_hours",
        write=4,
        read=8,
        valid_values=(0, 1, 2, 3, 4),
        off_value=0,
    )
    bad = await write_client.async_write_profile(dishwasher, delay_field, 9)
    good = await write_client.async_write_profile(dishwasher, delay_field, 2)
    check(
        "18-2 档案 valid_values 非法值拒绝、合法值照常下发",
        bad is False and good is True and len(sent) == 1 and sent[0][4] == 2,
        (bad, good, sent),
    )

    # 18-3：重新认证成功后统一走 _schedule_reload，不再裸塞 async_reload 任务
    class ReauthEntryData:
        entry_id = "e-reauth"
        title = "万和智能（13700000000）"
        data = {const.CONF_MOBILE: "13700000000"}

    entry_obj = ReauthEntryData()
    reloaded, updated = [], []

    class ReauthReloadHass:
        def __init__(self):
            self.data = {}
            self.config_entries = types.SimpleNamespace(
                async_entries=lambda domain: [entry_obj],
                async_update_entry=lambda entry, **kwargs: updated.append(
                    (entry, kwargs)
                ),
            )

        def async_create_task(self, coro):
            coro.close()
            return None

    async def fake_login(hass, mobile, password):
        return {
            const.CONF_UUID: "uuid-new",
            const.CONF_TOKEN: "token-new",
            const.CONF_WS_DOMAIN: "domain-new",
        }

    original_login = cf.async_login
    original_schedule = cf._schedule_reload
    cf.async_login = fake_login
    cf._schedule_reload = lambda hass, entry_id: reloaded.append(entry_id)
    try:
        flow = cf.ConfigFlow()
        flow.hass = ReauthReloadHass()
        flow._reauth_mobile = "13700000000"
        result = await flow.async_step_reauth_confirm({PWD: "pw"})
    finally:
        cf.async_login = original_login
        cf._schedule_reload = original_schedule
    check(
        "18-3 重新认证成功后走 _schedule_reload 重载条目",
        result.get("type") == "abort"
        and result.get("reason") == "reauth_successful"
        and reloaded == ["e-reauth"]
        and len(updated) == 1,
        (result, reloaded, updated),
    )


# ================================================================ 汇总
async def main():
    await flow_tests()
    await client_tests()
    await options_tests()
    await cloud_write_tests()
    await service_tests()
    await switch_tests()
    await scoping_tests()
    await profile_tests()
    await auth_guard_tests()
    await shared_account_tests()
    await shared_setup_tests()
    await setup_smoke_tests()
    await account_entry_tests()
    await admin_service_tests()
    await audit_fix_tests()


asyncio.run(main())

print("\n".join(("PASS  " + x) for x in PASS))
if FAIL:
    print("\n".join(("FAIL  " + x) for x in FAIL))
print(f"\n合计 {len(PASS) + len(FAIL)} 项：通过 {len(PASS)}，失败 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
