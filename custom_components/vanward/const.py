"""万和热水器集成的常量（不依赖 Home Assistant，便于单独校验）."""
from __future__ import annotations

from typing import Final

DOMAIN: Final = "vanward"

# ---------------------------------------------------------------- 云端接口
# 账号登录（手机号 + 明文密码）
LOGIN_URL: Final = "https://rubyapi.vanward.com/api/user/login"
# token 续期（ws 连上之后旧 token 失效，重连前用它换新 token）
AUTO_LOGIN_URL: Final = "https://rubyapi.vanward.com/api/user/autoLogin"
# HTTP 整包控制：App 原样提交 uuid / token / deviceId / command=Status 数组，
# 无签名、无额外字段；档案设备的控制优先走这里，失败再回退 websocket。
SEND_CMD_URL: Final = "https://rubyapi.vanward.com/api/user/sendCtrlCommandToDevice"
# 控制页接口：返回该产品的 H5 控制页地址（档案生成器用）
CTRL_PAGE_URL: Final = "https://rubyapi.vanward.com/api/user/getProductCtrlPage"
# 账号下已绑定设备（HTTP 版，档案生成器用；运行时不依赖它）
BIND_DEVICES_URL: Final = "https://rubyapi.vanward.com/api/user/getUserBindDevices"
# websocket 设备通道（域名由登录响应的 Domain 字段给出）
WS_PORT: Final = 2301
WS_PATH: Final = "/ws"
WS_DEFAULT_DOMAIN: Final = "rubyusercomet.vanward.com"

# websocket 操作码（5 字节头：1 字节操作码 + 大端 int32 负载长度）
OP_LOGIN: Final = 0x00          # 登录，payload {"Id": uuid, "Token": token}
OP_UPDATE: Final = 0x04         # 写设备状态
OP_HEARTBEAT: Final = 0x0A      # 心跳（空负载）
OP_STATUS_REPORT: Final = 0x22  # 设备状态推送
OP_DEVICE_HEARTBEAT: Final = 0x23  # 设备心跳

# 心跳间隔（服务端空闲 60 秒会断开，留点余量）
HEARTBEAT_INTERVAL: Final = 45

# ---------------------------------------------------------------- 配置项
# 账号与设备信息（添加集成时自动获得，用户不需要手填）
CONF_MOBILE: Final = "mobile"
# 万和账号密码单独存，避免和 MQTT 的 password 字段撞名
CONF_ACCOUNT_PASSWORD: Final = "account_password"
CONF_UUID: Final = "uuid"
CONF_TOKEN: Final = "token"
CONF_WS_DOMAIN: Final = "ws_domain"
CONF_DEVICE_ID: Final = "device_id"
CONF_ALIAS: Final = "alias"
CONF_MODEL: Final = "model"
CONF_SERIES: Final = "series"
CONF_SW_VERSION: Final = "sw_version"
CONF_DEVICE_TYPE: Final = "device_type"
# 产品编号（档案生成器用它换控制页地址，运行时只做诊断）
CONF_PRODUCT_ID: Final = "product_id"
# 一个账号条目下的设备列表；每个元素是一台设备自己的配置
CONF_DEVICES: Final = "devices"
# 设备是否热水器（非热水器只做云端状态展示）
CONF_IS_WATER_HEATER: Final = "is_water_heater"

# ---------------------------------------------------------------- 控制通道
# 第 2 屏底部选择：云端（万和云 ws）或本地（局域网 UDP 7799）
CONF_CONTROL_MODE: Final = "control_mode"
CONTROL_MODE_CLOUD: Final = "cloud"
CONTROL_MODE_LOCAL: Final = "local"
# 本地控制需要热水器 IP；fId 可留空，运行时从广播里自动学到
CONF_DEVICE_IP: Final = "device_ip"
CONF_FID: Final = "fid"
# 配置页可选：已有 IP 时默认复用，勾选后才重新探测
CONF_REPROBE: Final = "reprobe"

# 非热水器的云端控制：电源在状态数组里的下标与开 / 关值（可在「配置」里改）
CONF_POWER_INDEX: Final = "power_index"
CONF_POWER_ON_VALUE: Final = "power_on_value"
CONF_POWER_OFF_VALUE: Final = "power_off_value"
DEFAULT_POWER_INDEX: Final = 1
DEFAULT_POWER_ON_VALUE: Final = 1
DEFAULT_POWER_OFF_VALUE: Final = 0
# 通用云端写状态服务名
SERVICE_SET_STATUS: Final = "set_status"

# MQTT 是否启用 TLS（远程 broker 建议开启，默认 8883 端口）
CONF_MQTT_TLS: Final = "mqtt_tls"

# 旧版（voiceControl 签名）配置字段，仅用于兼容老配置条目
CONF_USER_ID: Final = "user_id"
CONF_NAMESPACE: Final = "namespace"
CONF_COMMANDS: Final = "commands"

# ---------------------------------------------------------------- 本地通道
# UDP 监听端口（接收热水器状态广播）
UDP_PORT: Final = 7799
# 控制帧连发次数与间隔（复刻浴控器行为：3 次 × 约 0.5 秒）
LOCAL_SEND_REPEAT: Final = 3
LOCAL_SEND_INTERVAL: Final = 0.45
# 超过这个时间没收到广播就认为设备离线
LOCAL_OFFLINE_TIMEOUT: Final = 60
# 主动查询间隔：还没收到状态、或状态过期时，每隔这么久发一次 0x00 查询
LOCAL_POLL_INTERVAL: Final = 3.0
# 开机后等待多久再下发改温（关机态固件会忽略写入）
LOCAL_POWER_ON_DELAY: Final = 1.2

# ---------------------------------------------------------------- 卫浴模式
BATH_MODES: Final = {
    1: "普通",
    3: "浴缸",
    17: "洗漱",
    24: "儿童浴",
    27: "冷热浴",
}
BATH_MODE_BY_NAME: Final = {name: code for code, name in BATH_MODES.items()}

# MQTT 主题（旧版固定主题，仅用于升级时清理旧的 retain 发现配置）
TOPIC_TEMP_CMD: Final = "homeassistant/climate/wanghe/set"
TOPIC_MODE_CMD: Final = "homeassistant/climate/wanghe_heat/set"
TOPIC_SWITCH_38: Final = "homeassistant/switch/wanghe_switch_38/set"
TOPIC_SWITCH_42: Final = "homeassistant/switch/wanghe_switch_42/set"

# ---------------------------------------------------------------- 按设备区分的 MQTT 主题
# 多台热水器同时开 MQTT 时，主题必须带设备号尾号，否则会写到同一组主题互相覆盖。
MQTT_SENSOR_KEYS: Final = (
    "kgzt",
    "sdwd",
    "jswd",
    "dqsw",
    "xhzt",
    "sscs",
    "zhsl",
    "sshq",
    "zhql",
)

# 主题说明书里的中文名，和 MQTT_SENSOR_KEYS 一一对应
MQTT_SENSOR_NAMES: Final = {
    "kgzt": "开关状态",
    "sdwd": "设定温度",
    "jswd": "进水温度",
    "dqsw": "当前水温",
    "xhzt": "巡航状态",
    "sscs": "实时水流量",
    "zhsl": "总耗水量",
    "sshq": "实时耗气",
    "zhql": "总耗气量",
}


def is_range_hood(entry_data: dict) -> bool:
    """是否烟机（品类名或型号前缀判断）."""
    text = " ".join(
        str(entry_data.get(key) or "")
        for key in (CONF_DEVICE_TYPE, CONF_MODEL, CONF_SERIES)
    ).upper()
    return any(word in text for word in ("烟机", "油烟机", "CXW"))


# 烟机控制帧字段（实测 CXW-310-L13Q）：控制帧 [0]=1 开 / 2 关，[1] 照明，
# [4] 模式，[5] 风速 1~6，[6] 延时关机；回读 Status 下标为 1/2/5/6/8。
RANGE_HOOD_MODES: Final = {1: "普通", 2: "爆炒", 3: "巡航增压"}
RANGE_HOOD_MODE_BY_NAME: Final = {name: code for code, name in RANGE_HOOD_MODES.items()}
RANGE_HOOD_SPEEDS: Final = tuple(f"{level}档" for level in range(1, 7))
RANGE_HOOD_LIGHT_INDEX: Final = 2
RANGE_HOOD_MODE_INDEX: Final = 5
RANGE_HOOD_SPEED_INDEX: Final = 6
RANGE_HOOD_DELAY_INDEX: Final = 8


def mqtt_tail(entry_data: dict) -> str:
    """设备区分段：DeviceId 末 6 位（没有就退回 default）."""
    device_id = str(entry_data.get(CONF_DEVICE_ID) or "").strip()
    return device_id[-6:] or "default"


def mqtt_topics(entry_data: dict) -> dict[str, str]:
    """某台设备的全部 MQTT 主题（命令 / 状态），各设备互不相同."""
    tail = mqtt_tail(entry_data)
    topics = {
        "temp_cmd": f"homeassistant/climate/wanghe_{tail}/set",
        "temp_state": f"homeassistant/climate/wanghe_{tail}/state",
        "mode_cmd": f"homeassistant/climate/wanghe_heat_{tail}/set",
        "mode_state": f"homeassistant/climate/wanghe_heat_{tail}/state",
        "switch_38": f"homeassistant/switch/wanghe_switch_38_{tail}/set",
        "switch_42": f"homeassistant/switch/wanghe_switch_42_{tail}/set",
    }
    for key in MQTT_SENSOR_KEYS:
        topics[f"sensor_{key}"] = (
            f"homeassistant/sensor/wanghe_sensor_{key}_{tail}/state"
        )
    return topics


def mask_mobile(mobile: str) -> str:
    """日志里隐藏手机号中间四位，避免把账号隐私写进 HA 日志."""
    text = str(mobile or "").strip()
    if len(text) >= 7:
        return f"{text[:3]}****{text[-4:]}"
    return "***" if text else "未知账号"