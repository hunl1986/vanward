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

    def async_abort(self, reason):
        return {"type": "abort", "reason": reason}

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


Platform = types.SimpleNamespace(CLIMATE="climate", SENSOR="sensor", BUTTON="button", SELECT="select", SWITCH="switch")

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
mod(
    "homeassistant.helpers.entity",
    EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"),
)
mod(
    "homeassistant.helpers.selector",
    TextSelector=lambda config=None: ("text_selector", config),
    TextSelectorConfig=lambda **kwargs: kwargs,
    TextSelectorType=types.SimpleNamespace(PASSWORD="password", TEXT="text"),
)
mod("homeassistant.config_entries", ConfigFlow=_FakeConfigFlowBase, ConfigEntry=object,
    OptionsFlow=_FakeOptionsFlowBase)
mod("homeassistant.components")
mod("homeassistant.components.switch", SwitchEntity=object)
mod(
    "homeassistant.components.sensor",
    SensorEntity=object,
    SensorDeviceClass=types.SimpleNamespace(
        TEMPERATURE="temperature", VOLUME="volume", GAS="gas"
    ),
    SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"),
)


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
mqtt_mod = load("vw.mqtt_client_real", ROOT / "mqtt_client.py")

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


class _FakeHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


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
        "4-15a 非热水器带电源默认映射（下标 1 / 开 1 / 关 0）",
        res["data"].get(const.CONF_POWER_INDEX) == 1
        and res["data"].get(const.CONF_POWER_ON_VALUE) == 1
        and res["data"].get(const.CONF_POWER_OFF_VALUE) == 0,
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
    ip_marker = list(res["schema"].schema)[0]
    fid_marker = list(res["schema"].schema)[1]
    check("4-22 IP 预填探测值", ip_marker.default == "192.168.1.11", ip_marker.default)
    check("4-23 fId 预填探测值", fid_marker.default.startswith("3159f685"), fid_marker.default)
    force_marker = list(res["schema"].schema)[2]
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
    client._publish_mqtt = lambda state: None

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

    # 认领规则：fId 未知但知道 IP 时，别的设备的广播不能认领（多设备防串台）
    snooper = local.VanwardLocalClient(FakeHass2(), device_ip="192.168.1.11", fid="")
    snooper._dispatch = lambda state: None
    snooper._publish_mqtt = lambda state: None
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
    known._publish_mqtt = lambda state: None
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
    cf.probe_device = lambda ip, timeout=3.0: {"online": True, "fid": "3159f685ea51417286c47a77fc4e9557", "status": LONG, "rtt": 9}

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

    # 非热水器：电源下标 / 开值 / 关值可改并落库
    res = await flow3.async_step_init()
    markers3 = {m.key: m for m in res["schema"].schema}
    check(
        "6-24 非热水器配置页有电源下标与开/关值",
        {const.CONF_POWER_INDEX, const.CONF_POWER_ON_VALUE, const.CONF_POWER_OFF_VALUE} <= set(markers3),
        list(markers3),
    )
    check(
        "6-25 电源字段默认 1 / 1 / 0",
        (markers3[const.CONF_POWER_INDEX].default,
         markers3[const.CONF_POWER_ON_VALUE].default,
         markers3[const.CONF_POWER_OFF_VALUE].default) == (1, 1, 0),
        [markers3[k].default for k in (const.CONF_POWER_INDEX, const.CONF_POWER_ON_VALUE, const.CONF_POWER_OFF_VALUE)],
    )
    check("6-26 非热水器配置页有中文说明", "整包状态回传" in res["placeholders"]["power_help"], res["placeholders"]["power_help"])
    res = await flow3.async_step_init({
        const.CONF_CONTROL_MODE: MODE_CLOUD,
        const.CONF_POWER_INDEX: 3,
        const.CONF_POWER_ON_VALUE: 2,
        const.CONF_POWER_OFF_VALUE: 1,
    })
    check("6-27 非热水器电源映射保存", res["type"] == "create_entry", res["type"])
    check(
        "6-28 电源映射写入条目",
        (hood_entry.data.get(const.CONF_POWER_INDEX),
         hood_entry.data.get(const.CONF_POWER_ON_VALUE),
         hood_entry.data.get(const.CONF_POWER_OFF_VALUE)) == (3, 2, 1),
        hood_entry.data,
    )
    await asyncio.sleep(0)
    check("6-29 非热水器保存后重载", flow3.hass.config_entries.reloads == ["entry-1"], flow3.hass.config_entries.reloads)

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
        self.written = []
        self.indexed = []

    async def async_write_status(self, status):
        self.written.append(list(status))
        return True

    async def async_set_status_index(self, index, value):
        self.indexed.append((index, value))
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

    await core.async_handle_set_status(hass, FakeCall({"status": [0, 1, 2]}))
    check("9-5 服务支持整包数组", ws_client.written == [[0, 1, 2]], ws_client.written)

    await core.async_handle_set_status(hass, FakeCall({"device_id": "abc123", "index": 1, "value": 0}))
    check("9-6 服务按设备号匹配", ws_client.indexed[-1] == (1, 0), ws_client.indexed)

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


# ================================================================ 10. 非热水器「云端电源」开关
async def switch_tests():
    ws_client = RecordingClient()
    data = {
        "entry_data": {
            const.CONF_DEVICE_ID: "abc123",
            const.CONF_IS_WATER_HEATER: False,
            const.CONF_POWER_INDEX: 1,
            const.CONF_POWER_ON_VALUE: 1,
            const.CONF_POWER_OFF_VALUE: 0,
        },
        "ws_client": ws_client,
        "device_info": {},
    }
    entity = switch_mod.VanwardCloudPowerSwitch(FakeHass3(), data)
    entity.async_write_ha_state = lambda: None
    check("10-1 电源开关默认状态未知", entity._attr_is_on is None, entity._attr_is_on)
    check("10-1a 云端连接时实体可用", entity.available is True, entity.available)
    ws_client.connected = False
    check("10-1b 云端断开时实体不可用", entity.available is False, entity.available)
    ws_client.connected = True
    entity._handle_state_update({"raw": [0, 1, 2]})
    check("10-2 从状态数组读出开机", entity._attr_is_on is True, entity._attr_is_on)
    entity._handle_state_update({"raw": [0, 0, 2]})
    check("10-3 从状态数组读出关机", entity._attr_is_on is False, entity._attr_is_on)
    await entity.async_turn_on()
    check("10-4 打开写下标 1 = 1", ws_client.indexed[-1] == (1, 1), ws_client.indexed)
    await entity.async_turn_off()
    check("10-5 关闭写下标 1 = 0", ws_client.indexed[-1] == (1, 0), ws_client.indexed)
    check("10-6 属性暴露下标与开/关值",
          entity.extra_state_attributes.get("状态下标") == 1
          and entity.extra_state_attributes.get("开值") == 1,
          entity.extra_state_attributes)

    # 自定义下标 / 开值 / 关值
    data2 = dict(data)
    data2["entry_data"] = {
        **data["entry_data"],
        const.CONF_POWER_INDEX: 3,
        const.CONF_POWER_ON_VALUE: 2,
        const.CONF_POWER_OFF_VALUE: 7,
    }
    entity2 = switch_mod.VanwardCloudPowerSwitch(FakeHass3(), data2)
    entity2.async_write_ha_state = lambda: None
    entity2._handle_state_update({"raw": [0, 0, 0, 2]})
    check("10-7 自定义下标读开值", entity2._attr_is_on is True, entity2._attr_is_on)
    await entity2.async_turn_off()
    check("10-8 自定义关值下发", ws_client.indexed[-1] == (3, 7), ws_client.indexed)

    # 云端未连接时不影响界面
    data3 = dict(data)
    data3["ws_client"] = None
    entity3 = switch_mod.VanwardCloudPowerSwitch(FakeHass3(), data3)
    entity3.async_write_ha_state = lambda: None
    await entity3.async_turn_on()
    check("10-9 云端未连接时不抛异常", entity3._attr_is_on is None, entity3._attr_is_on)
    check("10-9a 云端客户端为空时实体不可用", entity3.available is False, entity3.available)

    # 烟机：10 项短控制帧（网页实测格式）
    hood_ws = object.__new__(ws.VanwardWSClient)
    hood_ws._read_status = [0, 1, 1, 0, 0, 2, 4, 0, 1] + [0] * 18
    check(
        "10-10 烟机控制帧按回读值组装",
        hood_ws.range_hood_command() == [1, 1, 0, 0, 2, 4, 1, 0, 0, 0],
        hood_ws.range_hood_command(),
    )
    check(
        "10-11 烟机控制帧可改模式与风速",
        hood_ws.range_hood_command(mode=3, speed=5)[4:6] == [3, 5],
        hood_ws.range_hood_command(mode=3, speed=5),
    )

    sent = []

    async def fake_send(values, update_cache):
        sent.append((list(values), update_cache))
        return True

    hood_ws._async_send_update = fake_send
    hood_ws._read_status = [0, 0] + [0] * 25
    await hood_ws.async_set_range_hood_power(True)
    check(
        "10-12 烟机开机发短帧且不改缓存",
        sent[-1] == ([1, 0, 0, 0, 1, 2, 0, 0, 0, 0], False),
        sent[-1],
    )
    await hood_ws.async_set_range_hood_power(False)
    check(
        "10-13 烟机关机发全 0 完整数组",
        sent[-1] == ([0] * 27, True),
        sent[-1],
    )

    # 关机门禁：没显式开机时，其它功能必须先开机
    before = len(sent)
    ok = await hood_ws.async_set_range_hood(light=1)
    check(
        "10-13a 烟机关机时照明被拒",
        ok is False and len(sent) == before,
        (ok, len(sent), before),
    )
    ok = await hood_ws.async_set_range_hood(power=1)
    check(
        "10-13b 烟机关机时允许开机",
        ok is True and sent[-1][0][0] == 1,
        (ok, sent[-1] if sent else None),
    )
    hood_ws._read_status = [0, 1] + [0] * 25
    ok = await hood_ws.async_set_range_hood(light=0)
    check(
        "10-13c 烟机开机时允许改照明",
        ok is True and sent[-1][0][1] == 0,
        (ok, sent[-1] if sent else None),
    )

    # 烟机实体：电源走专用方法，照明/延时读 raw 下标
    class HoodClient:
        def __init__(self):
            self.connected = True
            self.calls = []

        async def async_set_range_hood_power(self, on):
            self.calls.append(("power", on))
            return True

        async def async_set_range_hood(self, **changes):
            self.calls.append(("hood", changes))
            return True

    hood_client = HoodClient()
    hood_data = {
        "entry_data": {
            const.CONF_DEVICE_ID: "hood123",
            const.CONF_IS_WATER_HEATER: False,
            const.CONF_DEVICE_TYPE: "烟机",
            const.CONF_MODEL: "CXW-310-L13Q",
        },
        "ws_client": hood_client,
        "device_info": {},
    }
    hood_power = switch_mod.VanwardCloudPowerSwitch(FakeHass3(), hood_data)
    hood_power.async_write_ha_state = lambda: None
    await hood_power.async_turn_on()
    check("10-14 烟机电源走专用开机帧", hood_client.calls[-1] == ("power", True), hood_client.calls)
    light = switch_mod.VanwardRangeHoodSwitch(
        FakeHass3(), hood_data, "entry-hood",
        name="照明", suffix="hood_light",
        index=const.RANGE_HOOD_LIGHT_INDEX, field="light", icon="mdi:lightbulb",
    )
    light.async_write_ha_state = lambda: None
    light._handle_state_update({"raw": [0, 1, 1, 0, 0, 2, 4]})
    check("10-15 烟机照明从 raw[2] 回读", light._attr_is_on is True, light._attr_is_on)
    await light.async_turn_off()
    check("10-16 烟机照明发短控制帧", hood_client.calls[-1] == ("hood", {"light": 0}), hood_client.calls)
    check("10-16a 烟机实体连接时可用", light.available is True, light.available)
    hood_client.connected = False
    check("10-16b 烟机实体断开时不可用", light.available is False, light.available)
    hood_client.connected = True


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
    local_client.last_seen = 0
    check("11-4 刚启动没状态也显示可用", local_client.available is True, local_client.available)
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

    # 本地客户端发布状态：只写自己的主题
    publisher_a = RecordingMqtt()
    local_a = local.VanwardLocalClient(
        FakeHass2(), entry_id="entry-a", mqtt_publisher=publisher_a.publish,
        topics=topics_a,
    )
    local_a._publish_mqtt(
        {"switch": "打开", "power": True, "set_temp": 45, "current_temp": 41}
    )
    pub_topics = [topic for topic, _ in publisher_a.published]
    check(
        "11-11 本地状态发布只写状态主题，不碰命令主题",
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
        "实时产水（状态）：homeassistant/sensor/wanghe_sensor_sscs_111111/state"
        in attrs["主题清单"]
        and "实时产水（发现）：homeassistant/sensor/wanghe_sensor_sscs_111111/config"
        in attrs["主题清单"]
        and "目标温度（状态）：homeassistant/climate/wanghe_111111/state"
        in attrs["主题清单"]
        and len(attrs["主题清单"]) == 27,
        attrs["主题清单"],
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


asyncio.run(main())

print("\n".join(("PASS  " + x) for x in PASS))
if FAIL:
    print("\n".join(("FAIL  " + x) for x in FAIL))
print(f"\n合计 {len(PASS) + len(FAIL)} 项：通过 {len(PASS)}，失败 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
