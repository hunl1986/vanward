"""离线自测：只用桩模块验证 vanward_ws 的帧格式与状态换算（不连 HA / 不连网）."""
import asyncio
import importlib.util
import json
import struct
import sys
import types
from pathlib import Path

ROOT = Path(r"G:\智能家居集成\万和集成\custom_components\vanward")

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
    TEXT = 1
    CLOSED = 8
    CLOSING = 9
    ERROR = 3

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
    signal_connection_update=lambda entry_id: f"conn_{entry_id}",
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
assert state["current_temp"] == 24, state
assert state["inlet_temp"] == 24, state
assert state["fan_rpm"] == 9, state
assert state["bath_mode_code"] == 4, state
assert state["cruise_mode"] == "关闭", state
assert state["real_time_water"] == 0.0, state
assert state["hot_labor"] == 0.0, state
flow_status = list(status)
flow_status[25] = 25
assert ws.VanwardWSClient.parse_state(flow_status)["real_time_water"] == 25, flow_status
assert state["total_water"] == 0.7, state
assert ws.OFFLINE_GRACE_SECONDS == 120

client = ws.VanwardWSClient.__new__(ws.VanwardWSClient)
write = client._build_write_status(status)
assert write == [1, 4, 45, 0, 15, 0, 38, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0], write

# 写数组第 9 位是预约 Status[23]，不能再被固定清零
appoint_status = list(status)
appoint_status[23] = 1
appoint_write = client._build_write_status(appoint_status)
assert appoint_write[9] == 1, appoint_write

# TEXT 帧：纯文本错误返回 None，JSON 登录帧还原成内部帧
class _Msg:
    def __init__(self, kind, data):
        self.type = kind
        self.data = data


assert ws.frame_bytes(_Msg(ws.aiohttp.WSMsgType.TEXT, "Error 1102")) is None
text_login = ws.frame_bytes(
    _Msg(ws.aiohttp.WSMsgType.TEXT, '{"Code":0,"Devices":[]}')
)
assert text_login is not None and ws.unpack_frame(text_login)[0] == 0x00
# 带 Code 的状态推送仍是状态帧，不能被误判成登录响应
text_status = ws.frame_bytes(
    _Msg(
        ws.aiohttp.WSMsgType.TEXT,
        '{"Code":0,"Id":"aaa","Status":[1,2,3]}',
    )
)
assert text_status is not None and ws.unpack_frame(text_status)[0] == 0x22

# 在线字段兼容字符串 "false" / 0，不能 bool("false") 成 True
assert ws.normalize_device({"DeviceId": "d1", "isOnline": "false"})["online"] is False
assert ws.normalize_device({"DeviceId": "d1", "isOnline": "0"})["online"] is False
assert ws.normalize_device({"DeviceId": "d1", "isOnline": 1})["online"] is True

# Domain 可能是字符串 / 对象 / 带协议端口路径，统一清洗成主机名
assert ws._normalize_domain("rubyusercomet.vanward.com") == "rubyusercomet.vanward.com"
assert ws._normalize_domain("wss://rubyusercomet.vanward.com:2301/ws") == "rubyusercomet.vanward.com"
assert ws._normalize_domain({"Domain": "rubyusercomet.vanward.com"}) == "rubyusercomet.vanward.com"
assert ws._normalize_domain("") == ws.WS_DEFAULT_DOMAIN
assert ws._code_ok("0") and ws._code_ok(200) and not ws._code_ok("1102")

# 巡航模式解码：bit7 单巡航 / bit5 水增压，低 4 位是零冷水模式
cruise_status = list(status)
cruise_status[18] = 0x22
boost_state = ws.VanwardWSClient.parse_state(cruise_status)
assert boost_state["cruise_mode"] == "水增压 点动", boost_state
assert boost_state["single_cruise"] is False and boost_state["water_boost"] is True, boost_state

cruise_status[18] = 0x80
single_state = ws.VanwardWSClient.parse_state(cruise_status)
assert single_state["cruise_mode"] == "单巡航", single_state
assert single_state["single_cruise"] is True and single_state["water_boost"] is False, single_state
assert single_state["zero_cold_mode"] == 0, single_state

cruise_status[18] = 0xA2
both_state = ws.VanwardWSClient.parse_state(cruise_status)
assert both_state["single_cruise"] is True and both_state["water_boost"] is True, both_state
assert both_state["zero_cold_mode"] == 2, both_state

# App 的 clickCruise / clickPressure 都会清 E享 bit4，保留其余标志与低 4 位
assert ws._set_cloud_cruise_flag(0x02, ws._CLOUD_FLAG_SINGLE_CRUISE, True) == 0x82
assert ws._set_cloud_cruise_flag(0x92, ws._CLOUD_FLAG_SINGLE_CRUISE, True) == 0x82
assert ws._set_cloud_cruise_flag(0x82, ws._CLOUD_FLAG_SINGLE_CRUISE, False) == 0x02
assert ws._set_cloud_cruise_flag(0x82, ws._CLOUD_FLAG_BOOST, True) == 0xA2
assert ws._set_cloud_cruise_flag(0xA2, ws._CLOUD_FLAG_BOOST, False) == 0x82
assert ws._set_cloud_cruise_flag(0x32, ws._CLOUD_FLAG_BOOST, False) == 0x02
# 旧版误写进低 4 位的模式 7 要在下一次零冷水操作时归一化，不能继续带给设备
assert ws._set_cloud_cruise_flag(0x07, ws._CLOUD_FLAG_SINGLE_CRUISE, True) == 0x80
assert ws._set_cloud_cruise_flag(0x27, ws._CLOUD_FLAG_BOOST, False) == 0x00
assert ws._set_cloud_cruise_flag(0x87, ws._CLOUD_FLAG_SINGLE_CRUISE, False) == 0x00


async def _cloud_cruise_write_test() -> None:
    client = ws.VanwardWSClient.__new__(ws.VanwardWSClient)
    client._write_status = [0] * 19
    client._write_status[5] = 0x02
    sent: list[tuple[int, int]] = []

    async def fake_write(index: int, value: int) -> bool:
        sent.append((index, value))
        return True

    client._async_write = fake_write
    assert await client.async_set_single_cruise(True)
    assert sent[-1] == (5, 0x82), sent
    client._write_status[5] = 0x82
    assert await client.async_set_single_cruise(False)
    assert sent[-1] == (5, 0x02), sent
    client._write_status[5] = 0x82
    assert await client.async_set_boost(True)
    assert sent[-1] == (5, 0xA2), sent
    client._write_status[5] = 0xA2
    assert await client.async_set_boost(False)
    assert sent[-1] == (5, 0x82), sent
    client._write_status[5] = 0x00
    assert await client.async_trigger_cruise()
    assert sent[-1] == (5, 0x80), sent

    empty = ws.VanwardWSClient.__new__(ws.VanwardWSClient)
    empty._write_status = None
    assert await empty.async_set_single_cruise(True) is False
    assert await empty.async_set_boost(True) is False


asyncio.run(_cloud_cruise_write_test())

# ---- 4) 状态推送帧
push = ws.pack_frame(0x22, {"Id": "dev", "Status": status})
op, payload, _ = ws.unpack_frame(push)
assert op == 0x22 and payload["Status"][6] == 45

# 浮点串 / 空值不能把整帧状态带偏
assert ws._status_list(["1.0", 2.9, None, "x"]) == [1, 2, 0, 0], ws._status_list(
    ["1.0", 2.9, None, "x"]
)
# 登录 / 设备列表接口直接返回单台设备对象时也要认出来
single = {"Id": "dev", "Alias": "热水器", "Status": [0, 1]}
assert ws._device_items(single) == [single], ws._device_items(single)
assert ws._device_items({"Data": single}) == [single], ws._device_items({"Data": single})
print("状态列表与单设备兜底通过")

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

# ---- 6) 断线宽限：短暂抖动不立刻判离线，避免在线/离线反复跳
import asyncio
import time


class _FakeHass:
    def __init__(self):
        self.tasks = []

    def async_create_task(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


async def grace_tests():
    client = ws.VanwardWSClient.__new__(ws.VanwardWSClient)
    client.hass = _FakeHass()
    client._ws = None
    client._login_ok = False
    client._last_ok = 0.0
    client._online = True
    client._stop = False
    client._offline_task = None
    client._retry_delay = 80
    client._fail_count = 5
    dispatched = []
    notified = []
    client._dispatch_state = lambda: dispatched.append(True)
    client._notify_connection = lambda: notified.append(True)

    assert client.available is False, "没成功登录过不应算可用"

    client._mark_login_ok()
    assert client.available is True, "刚断线仍应在宽限期内"
    assert notified, "登录成功必须通知实体刷新 available"
    assert client._retry_delay == 10 and client._fail_count == 0

    client._last_ok = time.monotonic() - ws.OFFLINE_GRACE_SECONDS - 1
    assert client.available is False, "超过宽限期应不可用"

    # 断线排一个延迟离线任务，期间重连成功要撤销
    client._mark_login_ok()
    client._schedule_offline()
    assert client._offline_task is not None
    client._mark_login_ok()
    assert client._offline_task is None, "重连后应撤销离线任务"

    # 真断线超过宽限期：置离线并推一次状态（把宽限期调小，别真等两分钟）
    saved_grace = ws.OFFLINE_GRACE_SECONDS
    ws.OFFLINE_GRACE_SECONDS = 0.01
    try:
        client._last_ok = time.monotonic() - 1
        await client._async_mark_offline_after_grace()
    finally:
        ws.OFFLINE_GRACE_SECONDS = saved_grace
    assert client._online is False and dispatched, (client._online, dispatched)


asyncio.run(grace_tests())
print("断线宽限自测通过")
