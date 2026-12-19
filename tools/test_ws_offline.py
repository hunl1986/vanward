"""离线自测：只用桩模块验证 vanward_ws 的帧格式与状态换算（不连 HA / 不连网）."""
import importlib.util
import json
import struct
import sys
import types
from pathlib import Path

ROOT = Path(r"G:\智能家居集成\万和热水器集成\custom_components\vanward_water_heater")

def mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m

# ---- 桩：homeassistant 与 aiohttp
mod("homeassistant")
mod("homeassistant.const", CONF_PASSWORD="password")
mod("homeassistant.core", HomeAssistant=object)
mod("homeassistant.helpers")
mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: None)
mod("homeassistant.helpers.dispatcher", async_dispatcher_send=lambda *a, **k: None)

class _Fake:
    def __init__(self, *a, **k):
        pass

class WSMsgType:
    BINARY = 2
    CLOSED = 8
    CLOSING = 9
    ERROR = 1

mod(
    "aiohttp",
    ClientTimeout=_Fake,
    ClientSession=_Fake,
    ClientWebSocketResponse=_Fake,
    ClientError=type("ClientError", (Exception,), {}),
    ClientSSLError=type("ClientSSLError", (Exception,), {}),
    ClientConnectorCertificateError=type("ClientConnectorCertificateError", (Exception,), {}),
    WSMsgType=WSMsgType,
)

# ---- 桩：包内 mqtt_client（真实模块会 import paho）
pkg = types.ModuleType("vw")
pkg.__path__ = [str(ROOT)]
sys.modules["vw"] = pkg
mod("vw.mqtt_client", signal_state_update=lambda entry_id: f"state_{entry_id}",
    signal_command_received=lambda entry_id: f"cmd_{entry_id}")

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

const = load("vw.const", ROOT / "const.py")
ws = load("vw.vanward_ws", ROOT / "vanward_ws.py")

# ---- 1) 帧格式
hb = ws.pack_frame(0x0A)
assert hb == b"\x0a\x00\x00\x00\x00", hb
frame = ws.pack_frame(0x00, {"Id": "u", "Token": "t"})
assert frame[0] == 0
assert struct.unpack(">i", frame[1:5])[0] == len(frame) - 5
op, payload, _ = ws.unpack_frame(frame)
assert op == 0 and payload == {"Id": "u", "Token": "t"}, (op, payload)

# ---- 2) 登录响应解析（照抄论坛里的样例）
status = [0, 1, 4, 0, 15, 0, 45, 24, 0, 0, 0, 0, 24, 9, 7, 9, 0, 0, 0, 38, 0, 0, 0, 0, 23, 0, 7, 16, 12, 24, 0, 0, 0, 0, 0, 0]
login_body = {
    "Code": 0,
    "Msg": "登录成功",
    "Devices": [
        {
            "Alias": "厨房热水器",
            "DeviceId": "e1f9a12c32bd479c931089662346e4e0",
            "Version": "1.4.3",
            "isOnline": True,
            "Product": {"Model": "JSLQ27-LS5W16", "Series": "LS5", "Type": "燃气热水器"},
            "Status": status,
        },
        {
            "Alias": "卫生间",
            "DeviceId": "aaaabbbbcccc",
            "isOnline": False,
            "Product": {"Model": "JSQ30-16", "Series": "LS6"},
            "Status": [],
        },
    ],
}
raw = ws.pack_frame(0x00, login_body)
op, payload, _ = ws.unpack_frame(raw)
devices = [ws.normalize_device(item) for item in payload["Devices"]]
assert len(devices) == 2
assert devices[0][const.CONF_MODEL] == "JSLQ27-LS5W16"
assert devices[0][const.CONF_SERIES] == "LS5"
assert devices[0][const.CONF_ALIAS] == "厨房热水器"
assert devices[0]["online"] is True and devices[1]["online"] is False

# ---- 2b) 兼容其它写法：字段名不同 / 包在 data 里 / 多次下发去重
alt = {
    "Code": 0,
    "data": {
        "DeviceList": [
            {
                "deviceId": "id-1",
                "DeviceName": "油烟机",
                "Product": {"Model": "CXW-260-J516", "catagoryName": "吸油烟机"},
                "IsOnline": 1,
                "status": [],
            },
            {"id": "id-2", "Name": "壁挂炉", "ProductType": "壁挂炉"},
        ]
    },
}
items = ws._extract_device_items(alt)
assert len(items) == 2, items
alt0 = ws.normalize_device(items[0])
alt1 = ws.normalize_device(items[1])
assert alt0[const.CONF_DEVICE_ID] == "id-1", alt0
assert alt0[const.CONF_ALIAS] == "油烟机", alt0
assert alt0[const.CONF_DEVICE_TYPE] == "吸油烟机", alt0
assert alt0["online"] is True
assert alt1[const.CONF_DEVICE_ID] == "id-2" and alt1[const.CONF_DEVICE_TYPE] == "壁挂炉", alt1
assert len(ws._dedupe_devices([alt0, alt0, alt1])) == 2
assert ws._extract_device_items({"Code": 0}) == []
assert ws._extract_device_items("nope") == []
print("设备列表兼容性通过：", [d[const.CONF_DEVICE_TYPE] for d in ws._dedupe_devices([alt0, alt1])])

# ---- 3) 状态换算
state = ws.VanwardWSClient.parse_state(status)
assert state["switch"] == "打开", state
assert state["set_temp"] == 45, state
assert state["cruise_mode"] == "关闭", state
assert state["real_time_water"] == 0.0, state
assert state["total_water"] == 0.7, state

client = ws.VanwardWSClient.__new__(ws.VanwardWSClient)
write = client._build_write_status(status)
assert write == [1, 4, 45, 0, 15, 0, 38, 0, 0, 0, 0, 0], write

# 巡航模式解码：bit5 水增压 + 低 4 位 = 2 点动
cruise_status = list(status)
cruise_status[18] = 0x22
assert ws.VanwardWSClient.parse_state(cruise_status)["cruise_mode"] == "水增压 点动"

# ---- 4) 状态推送帧
push = ws.pack_frame(0x22, {"Id": "dev", "Status": status})
op, payload, _ = ws.unpack_frame(push)
assert op == 0x22 and payload["Status"][6] == 45

print("全部离线自测通过")
print("写状态示例：", json.dumps(write))
print("实体状态示例：", json.dumps(state, ensure_ascii=False))

# ---- 5) 服务端返回纯文本（token 无效时实测为 Error 1102）
bad = ws.pack_frame(0x00, None)
bad = bad[:5] + b"Error 1102"
bad = bad[:1] + len(b"Error 1102").to_bytes(4, "big") + b"Error 1102"
op, payload, text = ws.unpack_frame(bad)
assert op == 0 and payload == {} and text == "Error 1102", (op, payload, text)
print("非 JSON 帧解析通过：", text)
