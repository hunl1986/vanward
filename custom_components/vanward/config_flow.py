"""Config flow for Vanward Water Heater integration.

添加集成四屏（按设备品类动态跳屏）：

1. ``user``      ：万和账号的手机号 + 密码（登录成功才进入下一屏）；
2. ``device``    ：列出账号下**全部**设备（别名 / 类型 / 型号 / 在线状态），
                   由用户手动选择，并在最底部选择控制通道（云端 / 本地）；
3. ``local_ip``  ：仅「热水器 + 本地控制」时出现。自动监听 7799 广播并探测设备，
                   把探测结果列成下拉框；选中本台后自动使用它的 IP / fId，
                   也可以手动填写；
4. ``mqtt``      ：MQTT 服务器设置（原来的界面），留空跳过；仅热水器需要。

1.4.1 起一个配置条目对应一个手机号（标题 ``万和智能（手机号）``），
设备列表保存在 ``data["devices"]``；再次添加同一账号的设备时追加到原条目，
不再新建同标题条目。

非热水器设备（油烟机、灶具、净水器等）只走云端：不做本地控制，
添加后由实体把云端状态数组原样展示出来。

另外提供选项流程（集成条目上的「配置」按钮）：随时在云端 / 本地之间切换。
已有 IP / fId 时切本地直接复用并重载；只有首次配置、IP 为空，或用户勾选
「重新探测」时才进探测页，且仍以本条目原来的 IP 为基准。
"""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import time
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv

from .const import (
    CONF_ACCOUNT_PASSWORD,
    CONF_ALIAS,
    CONF_CONTROL_MODE,
    CONF_DEVICE_ID,
    CONF_DEVICE_IP,
    CONF_DEVICE_TYPE,
    CONF_DEVICES,
    CONF_FID,
    CONF_IS_WATER_HEATER,
    CONF_MODEL,
    CONF_MOBILE,
    CONF_MQTT_TLS,
    CONF_REPROBE,
    CONF_SERIES,
    CONF_SW_VERSION,
    CONF_TOKEN,
    CONF_UUID,
    CONF_WS_DOMAIN,
    CONTROL_MODE_CLOUD,
    CONTROL_MODE_LOCAL,
    DOMAIN,
    mask_mobile,
)

from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from .vanward_local import discover_devices, probe_device
from .vanward_ws import (
    VanwardAuthError,
    VanwardConnectionError,
    VanwardError,
    VanwardNoDeviceError,
    async_fetch_devices,
    async_find_account_session,
    async_login,
)

_LOGGER = logging.getLogger(__name__)

_ACCOUNT_KEYS = (
    CONF_MOBILE,
    CONF_ACCOUNT_PASSWORD,
    CONF_UUID,
    CONF_TOKEN,
    CONF_WS_DOMAIN,
)


def _entry_devices(entry_data: dict[str, Any]) -> list[dict[str, Any]]:
    """读取条目下的设备列表，旧单设备条目包装成 1 台."""
    devices = entry_data.get(CONF_DEVICES)
    if isinstance(devices, list) and devices:
        return [dict(item) for item in devices if isinstance(item, dict)]
    legacy = {
        key: value
        for key, value in entry_data.items()
        if key not in _ACCOUNT_KEYS and key != CONF_DEVICES
    }
    return [legacy] if legacy.get(CONF_DEVICE_ID) else []


def _account_device_count(info: dict[str, Any]) -> int:
    """账号下实际设备数（同一账号可能还有 1.4.0 的多条旧条目）."""
    total = 0
    for entry in info.get("entries") or []:
        total += len(_entry_devices(getattr(entry, "data", {}) or {}))
    if total:
        return total
    return len(_entry_devices(info.get("entry_data") or {}))


async def _async_reload_entry(hass, entry_id: str) -> None:
    """后台重载条目；失败只记日志，避免产生未处理 task 异常."""
    try:
        await hass.config_entries.async_reload(entry_id)
    except Exception:  # noqa: BLE001 - 重载失败不应打断配置流程
        _LOGGER.exception("条目重载失败：%s", entry_id)


def _schedule_reload(hass, entry_id: str) -> None:
    hass.async_create_task(_async_reload_entry(hass, entry_id))

_MOBILE_RE = re.compile(r"^1\d{10}$")
_IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

# 设备品类识别：先看服务端给的类型，再退回别名 / 型号关键词
_KIND_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("热水器",), "热水器"),
    (("油烟机", "烟机", "CXW"), "抽油烟机"),
    (("集成灶",), "集成灶"),
    (("灶",), "燃气灶"),
    (("净水",), "净水器"),
    (("洗碗",), "洗碗机"),
    (("消毒柜",), "消毒柜"),
    (("壁挂炉", "采暖"), "壁挂炉"),
    (("蒸烤", "烤箱"), "蒸烤箱"),
    (("冰箱",), "冰箱"),
    (("空调",), "空调"),
)


def device_kind(device: dict[str, Any]) -> str:
    """判断设备品类（用于下拉框文字与是否走本地控制）."""
    text = " ".join(
        str(device.get(key) or "")
        for key in (CONF_DEVICE_TYPE, CONF_ALIAS, CONF_MODEL)
    )
    for keywords, kind in _KIND_RULES:
        if any(keyword in text for keyword in keywords):
            return kind
    # 类型为空且别名 / 型号也看不出品类：不能猜成热水器，否则未知设备
    # 会拿到 climate 和全套热水器控制。交给调用方按只读设备处理。
    if not str(device.get(CONF_DEVICE_TYPE) or "").strip():
        return "未知设备"
    return str(device.get(CONF_DEVICE_TYPE) or "").strip() or "其他设备"


def is_water_heater(device: dict[str, Any]) -> bool:
    """是否热水器（只有热水器才建 climate / 支持本地控制）."""
    return device_kind(device) == "热水器"


def _device_label(device: dict[str, Any]) -> str:
    """下拉框文字：别名 · 品类 · 型号 · 在线状态 · DeviceId 尾号."""
    alias = str(device.get(CONF_ALIAS) or "").strip() or "未命名设备"
    model = str(device.get(CONF_MODEL) or "").strip() or "未知型号"
    online = "在线" if device.get("online") else "离线"
    tail = str(device.get(CONF_DEVICE_ID) or "")[-6:]
    return f"{alias}｜{device_kind(device)}｜{model}｜{online}｜…{tail}"


def _mask_log_text(text: str) -> str:
    """日志用：把文本里的 11 位手机号统一打码，避免标题泄露完整账号."""
    return re.sub(
        r"(?<!\d)1[3-9]\d{9}(?!\d)",
        lambda match: mask_mobile(match.group(0)),
        str(text or ""),
    )


def _user_schema(mobile: str = "") -> vol.Schema:
    """第 1 屏表单；出错重显时保留已填的手机号."""
    return vol.Schema(
        {
            vol.Required(CONF_MOBILE, default=mobile): str,
            vol.Required(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
    )


def _account_schema(accounts: dict[str, dict[str, Any]]) -> vol.Schema:
    """已有多个万和账号时，让用户选一个复用登录信息."""
    options = {
        mobile: f"{mobile}（已添加 {_account_device_count(info)} 台设备）"
        for mobile, info in accounts.items()
    }
    options["__new_account__"] = "➕ 使用其它万和账号登录"
    return vol.Schema({vol.Required("account"): vol.In(options)})


def _device_schema(
    devices: list[dict[str, Any]], mode: str = "", allow_new_account: bool = False
) -> vol.Schema:
    """第 2 屏：设备下拉 + 底部控制通道选择（不给默认设备，必须手动选）."""
    options = {
        str(device.get(CONF_DEVICE_ID)): _device_label(device)
        for device in devices
        if device.get(CONF_DEVICE_ID)
    }
    if allow_new_account:
        # 已有账号默认复用登录；想添加另一个万和账号时从这里回登录屏
        options["__login_other_account__"] = "➕ 使用其它万和账号登录"
    return vol.Schema(
        {
            vol.Required(CONF_DEVICE_ID): vol.In(options),
            vol.Optional(CONF_CONTROL_MODE, default=mode or CONTROL_MODE_CLOUD): vol.In(
                {
                    CONTROL_MODE_CLOUD: "云端控制（走万和云，可远程，约 1 秒刷新）",
                    CONTROL_MODE_LOCAL: "本地控制（局域网 UDP 7799，需已绑定浴控器，约 0.5 秒响应）",
                }
            ),
        }
    )


_PICKED_DEVICE = "picked_device"
_PICK_MANUAL = "__manual__"


def _pick_value(item: dict[str, Any]) -> str:
    """把探测到的一台设备编码成下拉框的值（IP + fId）."""
    ip = str(item.get("ip") or "").strip()
    fid = str(item.get("fid") or "").strip()
    return f"{ip}|{fid}"


def _parse_pick(value: str) -> tuple[str, str]:
    """解析下拉框的值，返回 (IP, fId)；手填或空值返回空串."""
    text = str(value or "")
    if not text or text == _PICK_MANUAL:
        return "", ""
    ip, _, fid = text.partition("|")
    return ip.strip(), fid.strip()


def _pick_options(scan: list[dict[str, Any]]) -> list[SelectOptionDict]:
    """探测结果下拉选项：先给「手动填写」，再逐台列出 IP / fId."""
    options = [
        SelectOptionDict(value=_PICK_MANUAL, label="手动填写 IP（不选探测结果）")
    ]
    for item in scan:
        ip = str(item.get("ip") or "").strip()
        if not ip:
            continue
        fid = str(item.get("fid") or "").strip()
        label = ip if not fid else f"{ip}（fId …{fid[-6:]}）"
        options.append(SelectOptionDict(value=_pick_value(item), label=label))
    return options


def _pick_default(scan: list[dict[str, Any]], ip: str) -> str:
    """下拉框默认值：优先选与当前 IP 相符的那台，绝不默认第一台."""
    ip = str(ip or "").strip()
    if ip:
        for item in scan:
            if str(item.get("ip") or "").strip() == ip:
                return _pick_value(item)
        # 条目原来的 IP 这次没探到：仍保留原 IP 输入框，下拉框不替用户换设备
        return _PICK_MANUAL
    if len(scan) == 1:
        return _pick_value(scan[0])
    return _PICK_MANUAL


def _resolve_local_input(
    user_input: dict[str, Any], default_ip: str = "", default_fid: str = ""
) -> tuple[str, str, str]:
    """从表单取出 IP / fId；明确选了探测结果时以该设备为准.

    如果用户把 IP 输入框改成了探测结果之外的值，则按手动填写处理，
    避免「下拉框默认选中某台」导致手改的 IP 被覆盖。
    """
    picked = str(user_input.get(_PICKED_DEVICE) or "").strip()
    typed_ip = str(user_input.get(CONF_DEVICE_IP) or "").strip()
    typed_fid = str(user_input.get(CONF_FID) or "").strip()
    if picked and picked != _PICK_MANUAL:
        pick_ip, pick_fid = _parse_pick(picked)
        # 页面本来没有默认值时，输入框里显示的就是下拉框选中的值；
        # 只有用户把它改成了别的值才算手动修改。不能因为 default_ip 为空
        # 就忽略用户手填的 IP / fId。
        changed_ip = bool(
            typed_ip and typed_ip != pick_ip and typed_ip != default_ip
        )
        changed_fid = bool(
            typed_fid and typed_fid != pick_fid and typed_fid != default_fid
        )
        if changed_ip:
            # 手改 IP 但没改 fId 时，原来的 fId 属于另一台设备，继续带上会让
            # 本地客户端按错 fId 过滤、永远收不到状态；留空让运行时重新识别。
            return typed_ip, typed_fid if changed_fid else "", _PICK_MANUAL
        if changed_fid:
            return typed_ip, typed_fid, _PICK_MANUAL
        return pick_ip, pick_fid, picked
    return typed_ip, typed_fid, _PICK_MANUAL


def _local_schema(
    ip: str = "",
    fid: str = "",
    scan: list[dict[str, Any]] | None = None,
    picked: str = _PICK_MANUAL,
) -> vol.Schema:
    """本地控制页：探测结果下拉选择 + IP / fId（选中设备时自动填写）."""
    fields: dict[Any, Any] = {}
    if scan:
        options = _pick_options(scan)
        valid = {option["value"] for option in options}
        fields[
            vol.Required(
                _PICKED_DEVICE, default=picked if picked in valid else _PICK_MANUAL
            )
        ] = SelectSelector(SelectSelectorConfig(options=options))
    fields[vol.Required(CONF_DEVICE_IP, default=ip)] = str
    fields[vol.Optional(CONF_FID, default=fid)] = str
    fields[vol.Optional("force", default=True)] = bool
    return vol.Schema(fields)


def _mqtt_schema(last: dict[str, Any] | None = None) -> vol.Schema:
    """第 4 屏表单；出错重显时保留刚才填过的值."""
    last = last or {}
    return vol.Schema(
        {
            vol.Optional(CONF_HOST, default=str(last.get(CONF_HOST, ""))): str,
            vol.Optional(CONF_PORT, default=last.get(CONF_PORT, 1883)): cv.port,
            vol.Optional(
                CONF_USERNAME, default=str(last.get(CONF_USERNAME, ""))
            ): str,
            vol.Optional(
                CONF_PASSWORD, default=str(last.get(CONF_PASSWORD, ""))
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional(
                CONF_NAME, default=str(last.get(CONF_NAME, "万和热水器"))
            ): str,
            vol.Optional(
                CONF_MQTT_TLS, default=bool(last.get(CONF_MQTT_TLS, False))
            ): bool,
        }
    )


class MqttConnectError(HomeAssistantError):
    """MQTT 连不上."""


async def _async_check_local(
    hass: HomeAssistant, ip: str, fid: str, force: bool
) -> tuple[str, str, str]:
    """校验本地控制的 IP 并探测，返回 (fid, 错误键, 中文提示).

    错误键为空表示通过；``invalid_ip`` 指字段错误，``local_no_response`` 指整体错误。
    """
    ip = ip.strip()
    if not _IPV4_RE.match(ip):
        return fid, "invalid_ip", f"⚠️ {ip} 不是合法的 IPv4 地址（应形如 192.168.1.11）。"
    try:
        ipaddress.IPv4Address(ip)
    except ValueError:
        # 正则只保证「四段数字」，999.999.999.999 这类还要按八位组范围再校验
        return fid, "invalid_ip", f"⚠️ {ip} 不是合法的 IPv4 地址（每段应为 0~255）。"
    try:
        probe = await hass.async_add_executor_job(probe_device, ip)
    except Exception as err:  # noqa: BLE001 - 探测失败按无应答处理
        _LOGGER.warning("探测 %s 失败：%s", ip, err)
        probe = {"online": False}

    if probe.get("online"):
        # 以刚刚探测到的设备为准：条目里旧的 fId 可能来自换过机 / 换过 IP 的另一台，
        # 继续沿用会让本地客户端按错 fId 过滤、永远收不到状态。
        probe_fid = str(probe.get("fid") or "")
        if probe_fid:
            fid = probe_fid
        elif not fid:
            fid = ""
        rtt = probe.get("rtt")
        rtt_text = f"，应答 {rtt} ms" if rtt is not None else ""
        tail = f"，fId …{fid[-8:]}" if fid else "，fId 待广播识别"
        return fid, "", f"✅ 刚才探测 {ip} 有应答{rtt_text}{tail}。"
    if force:
        return fid, "", f"⚠️ {ip} 没有应答，已按「无应答也保存」继续；启动后会持续监听广播。"
    return fid, "local_no_response", f"⚠️ 刚才探测 {ip} 没有应答（查询已重试 3 次）。"


async def _async_validate_mqtt(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """测试 MQTT 连接（在线程池里跑，不阻塞事件循环）."""
    import paho.mqtt.client as mqtt

    result = {"connected": False, "error": ""}

    def test_connection() -> None:
        client = None
        loop_started = False
        try:
            client_id = f"ha_vanward_test_{int(time.time() * 1000)}"
            try:
                client = mqtt.Client(
                    mqtt.CallbackAPIVersion.VERSION1,
                    client_id=client_id,
                    clean_session=True,
                )
            except AttributeError:  # 旧版 paho 没有 CallbackAPIVersion
                client = mqtt.Client(client_id=client_id, clean_session=True)

            def on_connect(client, userdata, flags, rc):
                if rc == 0:
                    result["connected"] = True
                else:
                    result["error"] = f"连接返回码: {rc}（0 成功 / 4 用户名密码错误 / 5 未授权）"

            def on_disconnect(client, userdata, rc):
                # 连接过程中被服务器断开时，别让界面空等 5 秒才报「未知连接错误」
                if not result["connected"] and not result["error"]:
                    result["error"] = f"连接被服务器断开（返回码 {rc}）"

            client.on_connect = on_connect
            client.on_disconnect = on_disconnect

            username = str(data.get(CONF_USERNAME, "") or "").strip()
            # 密码不能 strip：首尾空格也是密码的一部分
            password = str(data.get(CONF_PASSWORD, "") or "")
            if username:
                client.username_pw_set(username, password if password else None)
            if data.get(CONF_MQTT_TLS):
                # 远程 broker 建议开启；默认用系统 CA，端口通常为 8883
                client.tls_set()

            client.connect_async(data[CONF_HOST], data[CONF_PORT], keepalive=5)
            client.loop_start()
            loop_started = True

            start = time.time()
            while time.time() - start < 5:
                if result["connected"] or result["error"]:
                    break
                time.sleep(0.1)

            if not result["connected"] and not result["error"]:
                result["error"] = "连接超时（5 秒内没有完成 MQTT 握手）"
        except socket.gaierror:
            result["error"] = "无法解析主机地址，请检查 IP 是否正确"
        except ConnectionRefusedError:
            result["error"] = "连接被拒绝，请检查端口和 MQTT 服务器是否运行"
        except TimeoutError:
            result["error"] = "连接超时，请检查 IP 地址和网络连接"
        except OSError as err:
            result["error"] = f"网络错误: {err}"
        except Exception as err:  # noqa: BLE001 - 统一报给前端
            result["error"] = f"连接错误: {err}"
        finally:
            # 无论在哪一步失败，都先断开再停网络线程，避免线程泄漏
            if client is not None:
                try:
                    client.disconnect()
                except Exception:  # noqa: BLE001 - 断开失败不影响判断
                    pass
                if loop_started:
                    try:
                        client.loop_stop()
                    except Exception:  # noqa: BLE001
                        pass

    await hass.async_add_executor_job(test_connection)

    if not result["connected"]:
        raise MqttConnectError(result["error"] or "未知连接错误")


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Vanward Water Heater."""

    VERSION = 5

    def __init__(self) -> None:
        """初始化向导缓存."""
        super().__init__()
        self._account: dict[str, Any] = {}
        self._devices: list[dict[str, Any]] = []
        self._device: dict[str, Any] = {}
        self._control_mode = CONTROL_MODE_CLOUD
        self._login_error = ""
        self._force_login = False
        self._mqtt_error = ""
        self._scan: list[dict[str, Any]] | None = None
        self._probe_note = ""
        self._ambiguous_scan = False
        self._existing_entry = None
        self._reauth_mobile = ""

    # -------------------------------------------------------------- 重新认证（凭据失效）
    async def async_step_reauth(
        self, entry_data: dict[str, Any] | None = None
    ) -> FlowResult:
        """账号密码失效时重新输入密码，不改变「添加集成」的四屏流程."""
        data = dict(entry_data or {})
        self._reauth_mobile = str(data.get(CONF_MOBILE) or "").strip()
        if not self._reauth_mobile:
            # 老条目可能只有 uuid，退回用 uuid 找账号
            uuid = str(data.get(CONF_UUID) or "")
            for entry in self.hass.config_entries.async_entries(DOMAIN):
                if str(entry.data.get(CONF_UUID) or "") == uuid:
                    self._reauth_mobile = str(
                        entry.data.get(CONF_MOBILE) or ""
                    ).strip()
                    break
        self.context["title_placeholders"] = {
            "name": mask_mobile(self._reauth_mobile) or self._reauth_mobile
        }
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """只要求重新输入密码；成功后更新同一手机号下的所有条目."""
        errors: dict[str, str] = {}
        mobile = self._reauth_mobile
        if user_input is not None:
            password = str(user_input.get(CONF_PASSWORD) or "")
            if not mobile:
                return self.async_abort(reason="reauth_failed")
            if not password:
                errors[CONF_PASSWORD] = "invalid_password"
            else:
                try:
                    account = await async_login(self.hass, mobile, password)
                except VanwardAuthError as err:
                    errors["base"] = "invalid_auth"
                    self._login_error = str(err)
                except VanwardConnectionError as err:
                    errors["base"] = "cannot_connect"
                    self._login_error = str(err)
                except VanwardError as err:
                    errors["base"] = "cannot_connect"
                    self._login_error = str(err)
                except Exception as err:  # noqa: BLE001 - 不把异常抛给前端
                    _LOGGER.exception("万和重新认证失败")
                    errors["base"] = "unknown"
                    self._login_error = str(err)
                else:
                    entries = [
                        entry
                        for entry in self.hass.config_entries.async_entries(DOMAIN)
                        if str(entry.data.get(CONF_MOBILE) or "") == mobile
                    ]
                    for entry in entries:
                        self.hass.config_entries.async_update_entry(
                            entry,
                            data={
                                **entry.data,
                                CONF_MOBILE: mobile,
                                CONF_ACCOUNT_PASSWORD: password,
                                CONF_UUID: account.get(CONF_UUID, entry.data.get(CONF_UUID)),
                                CONF_TOKEN: account.get(CONF_TOKEN, entry.data.get(CONF_TOKEN)),
                                CONF_WS_DOMAIN: account.get(
                                    CONF_WS_DOMAIN, entry.data.get(CONF_WS_DOMAIN)
                                ),
                            },
                        )
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(entry.entry_id)
                        )
                    return self.async_abort(reason="reauth_successful")
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "mobile": mask_mobile(mobile) or mobile,
                "error_msg": self._login_error,
            },
        )

    # -------------------------------------------------------------- 第 1 屏：登录
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """手机号 + 密码登录，成功后列出全部设备.

        已经有云端条目时不再要求输入账号密码：直接复用第一条条目的登录信息
        （以及正在运行的账号会话缓存），只列出还没添加的设备。
        """
        errors: dict[str, str] = {}
        self._login_error = ""

        if user_input is None and not self._force_login:
            accounts = self._existing_accounts()
            if accounts:
                if len(accounts) == 1:
                    return await self._async_reuse_account(
                        next(iter(accounts.values()))
                    )
                return self.async_show_form(
                    step_id="account",
                    data_schema=_account_schema(accounts),
                )
        if user_input is not None:
            mobile = str(user_input.get(CONF_MOBILE, "")).strip()
            password = str(user_input.get(CONF_PASSWORD, ""))

            if not _MOBILE_RE.match(mobile):
                errors[CONF_MOBILE] = "invalid_mobile"
            elif not password:
                errors[CONF_PASSWORD] = "invalid_password"
            else:
                try:
                    account = await async_login(self.hass, mobile, password)
                    devices = await async_fetch_devices(
                        self.hass,
                        account[CONF_UUID],
                        account[CONF_TOKEN],
                        account.get(CONF_WS_DOMAIN, ""),
                    )
                except VanwardAuthError as err:
                    errors["base"] = "invalid_auth"
                    self._login_error = str(err)
                except VanwardNoDeviceError as err:
                    errors["base"] = "no_device"
                    self._login_error = str(err)
                except VanwardConnectionError as err:
                    errors["base"] = "cannot_connect"
                    self._login_error = str(err)
                except VanwardError as err:
                    errors["base"] = "cannot_connect"
                    self._login_error = str(err)
                except Exception as err:  # noqa: BLE001 - 不把异常抛给前端
                    _LOGGER.exception("登录万和云失败")
                    errors["base"] = "unknown"
                    self._login_error = str(err)
                else:
                    self._account = {**account, CONF_ACCOUNT_PASSWORD: password}
                    self._devices = list(devices)
                    self._existing_entry = self._entry_for_mobile(mobile)
                    configured = self._configured_device_ids()
                    self._devices = [
                        device
                        for device in self._devices
                        if str(device.get(CONF_DEVICE_ID) or "") not in configured
                    ]
                    if not self._devices:
                        # 与 README 一致：账号下没有新设备就回到账号选择页，
                        # 仍然可以在那里选「➕ 使用其它万和账号登录」。
                        return await self.async_step_account()
                    _LOGGER.info(
                        "万和账号 %s 登录成功：云端共 %s 台设备（热水器 %s 台），待添加 %s 台",
                        mask_mobile(mobile),
                        len(devices),
                        sum(1 for device in devices if is_water_heater(device)),
                        len(self._devices),
                    )
                    self._scan = None
                    return await self.async_step_device()

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(
                str((user_input or {}).get(CONF_MOBILE, "")).strip()
            ),
            errors=errors,
            description_placeholders={"error_msg": self._login_error},
        )

    # -------------------------------------------------------------- 复用已有账号
    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """已有多个万和账号时，选一个直接复用，不再输密码."""
        accounts = self._existing_accounts()
        if user_input is not None:
            selected = str(user_input.get("account") or "")
            if selected == "__new_account__":
                self._force_login = True
                return await self.async_step_user()
            info = accounts.get(selected)
            if info is not None:
                return await self._async_reuse_account(info)
        return self.async_show_form(
            step_id="account",
            data_schema=_account_schema(accounts),
        )

    def _existing_accounts(self) -> dict[str, dict[str, Any]]:
        """收集已有账号条目（手机号 -> 条目数据）."""
        accounts: dict[str, dict[str, Any]] = {}
        entries = getattr(self.hass, "config_entries", None)
        if entries is None or not hasattr(entries, "async_entries"):
            return accounts
        for entry in entries.async_entries(DOMAIN):
            data = entry.data
            mobile = str(data.get(CONF_MOBILE) or "").strip()
            if not mobile:
                continue
            info = accounts.setdefault(
                mobile, {"entry_data": dict(data), "entries": [], "entry": entry}
            )
            # 同一账号多条条目时，后来的条目可能补过密码 / token / uuid；
            # 用非空值覆盖，避免拿到第一条缺凭据的旧数据导致复用登录失败。
            for key in (CONF_ACCOUNT_PASSWORD, CONF_UUID, CONF_TOKEN, CONF_WS_DOMAIN):
                if data.get(key):
                    info["entry_data"][key] = data[key]
            info["entries"].append(entry)
        return accounts

    def _entry_for_mobile(self, mobile: str):
        """按手机号找已有账号条目，用于把新设备追加进去."""
        entries = getattr(self.hass, "config_entries", None)
        if entries is None or not hasattr(entries, "async_entries"):
            return None
        for entry in entries.async_entries(DOMAIN):
            if str(entry.data.get(CONF_MOBILE) or "").strip() == mobile:
                return entry
        return None

    def _configured_device_ids(self) -> set[str]:
        """已经添加过的设备号，设备列表里要排除掉，避免重复."""
        entries = getattr(self.hass, "config_entries", None)
        if entries is None or not hasattr(entries, "async_entries"):
            return set()
        configured: set[str] = set()
        for entry in entries.async_entries(DOMAIN):
            for device in _entry_devices(entry.data):
                device_id = str(device.get(CONF_DEVICE_ID) or "")
                if device_id:
                    configured.add(device_id)
        return configured

    async def _async_reuse_account(self, info: dict[str, Any]) -> FlowResult:
        """用已有条目的登录信息拉设备列表，跳过账号密码屏."""
        entry_data = info["entry_data"]
        self._existing_entry = info.get("entry")
        mobile = str(entry_data.get(CONF_MOBILE) or "")
        password = str(entry_data.get(CONF_ACCOUNT_PASSWORD) or "")
        devices: list[dict[str, Any]] = []
        error_key = "cannot_connect"
        error_text = ""

        # 优先用正在运行的账号会话缓存：完全不重新登录，不会把现有连接踢掉
        session = async_find_account_session(
            self.hass, mobile, str(entry_data.get(CONF_UUID) or "")
        )
        if session is not None:
            devices = session.devices
            if not devices:
                devices = await session.async_wait_devices(15)
            if devices:
                _LOGGER.info(
                    "复用账号 %s 的在线会话，直接读取 %s 台设备（不重新登录）",
                    mask_mobile(mobile),
                    len(devices),
                )
                # 会话里的 token / 域名可能已经刷新；新条目要拿最新凭据，
                # 否则后加入的条目在第一条被删除后无法自动续期。
                if not password:
                    password = getattr(session, "password", "") or ""
                entry_data = {
                    **entry_data,
                    CONF_ACCOUNT_PASSWORD: password or entry_data.get(CONF_ACCOUNT_PASSWORD, ""),
                    CONF_UUID: getattr(session, "uuid", "") or entry_data.get(CONF_UUID, ""),
                    CONF_TOKEN: getattr(session, "token", "") or entry_data.get(CONF_TOKEN, ""),
                    CONF_WS_DOMAIN: getattr(session, "domain", "")
                    or entry_data.get(CONF_WS_DOMAIN, ""),
                }
            else:
                # 会话已经在跑，绝不能再登录一次：那会把现有连接踢掉。
                # 回到账号选择屏，仍然保留「使用其它万和账号登录」出口。
                _LOGGER.info(
                    "账号 %s 的会话还没拿到设备列表，回到账号选择",
                    mask_mobile(mobile),
                )
                return self.async_show_form(
                    step_id="account",
                    data_schema=_account_schema(self._existing_accounts()),
                    errors={"base": "account_not_ready"},
                )

        if not devices and entry_data.get(CONF_UUID) and entry_data.get(CONF_TOKEN):
            # 会话还没起来（例如刚重启）：先用条目里的 token 拉一次，不新建登录
            try:
                devices = await async_fetch_devices(
                    self.hass,
                    str(entry_data.get(CONF_UUID) or ""),
                    str(entry_data.get(CONF_TOKEN) or ""),
                    str(entry_data.get(CONF_WS_DOMAIN) or ""),
                )
            except VanwardError as err:
                _LOGGER.debug("用已有 token 拉设备失败：%s", err)
            else:
                _LOGGER.info("复用账号 %s 的 token 读取设备列表", mask_mobile(mobile))

        if not devices and password:
            # 最后兜底：账号密码登录（会让现有连接重连一次，但只发生在这里）
            try:
                account = await async_login(self.hass, mobile, password)
                devices = await async_fetch_devices(
                    self.hass,
                    account[CONF_UUID],
                    account[CONF_TOKEN],
                    account.get(CONF_WS_DOMAIN, ""),
                )
                entry_data = {**entry_data, **account}
            except VanwardAuthError as err:
                error_key, error_text = "invalid_auth", str(err)
            except VanwardNoDeviceError as err:
                error_key, error_text = "no_device", str(err)
            except VanwardConnectionError as err:
                error_key, error_text = "cannot_connect", str(err)
            except VanwardError as err:
                error_key, error_text = "cannot_connect", str(err)
            except Exception as err:  # noqa: BLE001 - 不把异常抛给前端
                _LOGGER.exception("复用万和账号失败")
                error_key, error_text = "unknown", str(err)

        if not devices and not password:
            error_key = "invalid_password"
            error_text = "这个条目没有保存账号密码，请手动登录一次"

        if not devices:
            self._login_error = error_text
            return self.async_show_form(
                step_id="user",
                data_schema=_user_schema(mobile),
                errors={"base": error_key},
                description_placeholders={"error_msg": error_text},
            )

        configured = self._configured_device_ids()
        new_devices = [
            device
            for device in devices
            if str(device.get(CONF_DEVICE_ID) or "") not in configured
        ]
        if not new_devices:
            # 这个账号下没有新设备：不要直接中止，否则只有一个账号时
            # 用户永远到不了「使用其它万和账号登录」。
            _LOGGER.info("账号 %s 没有未添加的设备，回到账号选择", mask_mobile(mobile))
            return self.async_show_form(
                step_id="account",
                data_schema=_account_schema(self._existing_accounts()),
            )

        self._account = {
            CONF_MOBILE: mobile,
            CONF_ACCOUNT_PASSWORD: password,
            CONF_UUID: str(entry_data.get(CONF_UUID) or ""),
            CONF_TOKEN: str(entry_data.get(CONF_TOKEN) or ""),
            CONF_WS_DOMAIN: str(entry_data.get(CONF_WS_DOMAIN) or ""),
        }
        self._devices = new_devices
        self._scan = None
        _LOGGER.info(
            "复用账号 %s（条目已有 %s 台设备）：待添加 %s 台",
            mask_mobile(mobile),
            len(_entry_devices(entry_data)),
            len(new_devices),
        )
        return await self.async_step_device()

    # -------------------------------------------------------------- 第 2 屏：选设备 + 控制通道
    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """列出全部设备（不再只显示热水器），底部选择云端 / 本地控制."""
        if not self._devices:
            return await self.async_step_user()

        errors: dict[str, str] = {}

        if user_input is not None:
            device_id = str(user_input.get(CONF_DEVICE_ID, ""))
            if device_id == "__login_other_account__":
                # 用户想加另一个万和账号：回登录屏，这次不自动复用
                self._force_login = True
                self._devices = []
                return await self.async_step_user()
            mode = str(user_input.get(CONF_CONTROL_MODE) or CONTROL_MODE_CLOUD)
            device = next(
                (
                    item
                    for item in self._devices
                    if str(item.get(CONF_DEVICE_ID) or "") == device_id
                ),
                None,
            )
            if device is None:
                return await self.async_step_device()
            if mode not in (CONTROL_MODE_CLOUD, CONTROL_MODE_LOCAL):
                mode = CONTROL_MODE_CLOUD
            if mode == CONTROL_MODE_LOCAL and not is_water_heater(device):
                errors[CONF_CONTROL_MODE] = "local_water_heater_only"

            if not errors:
                if self._existing_entry is not None:
                    # 追加到已有账号条目：不能再用设备号做 unique_id，
                    # 否则 HA 会在进入创建前就以「已配置」中止。
                    if device_id in self._configured_device_ids():
                        errors["base"] = "device_exists"
                else:
                    # 一个手机号只允许一个账号条目
                    await self.async_set_unique_id(
                        f"account:{self._account.get(CONF_MOBILE, '')}"
                    )
                    self._abort_if_unique_id_configured()

            if not errors:
                self._device = device
                self._control_mode = mode
                _LOGGER.info(
                    "已选择设备：%s（%s 控制）",
                    _device_label(device),
                    "本地" if mode == CONTROL_MODE_LOCAL else "云端",
                )
                if mode == CONTROL_MODE_LOCAL:
                    return await self.async_step_local_ip()
                if is_water_heater(device):
                    return await self.async_step_mqtt()
                # 非热水器只做云端状态展示，不需要 MQTT
                return self._async_create_entry({})

        return self.async_show_form(
            step_id="device",
            data_schema=_device_schema(
                self._devices,
                str((user_input or {}).get(CONF_CONTROL_MODE) or ""),
                allow_new_account=bool(self._existing_accounts()),
            ),
            errors=errors,
            description_placeholders={
                "count": str(len(self._devices)),
                "heaters": str(
                    sum(1 for device in self._devices if is_water_heater(device))
                ),
                "account": str(self._account.get(CONF_MOBILE, "")),
            },
        )

    # -------------------------------------------------------------- 第 3 屏：本地 IP
    async def async_step_local_ip(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """热水器 + 本地控制：自动探测局域网 IP / fId，让用户确认."""
        errors: dict[str, str] = {}

        guess_ip = str(self._device.get(CONF_DEVICE_IP) or "").strip()
        if self._scan is None:
            self._scan = await self._async_scan(guess_ip)
            self._probe_note = self._build_probe_note(guess_ip, self._scan)

        # 没有已保存 IP、局域网又有多台热水器时，不能默认拿第一台：
        # 那样第二台条目可能被填成第一台的 IP，两台配置就串了。
        ambiguous = bool(self._scan and len(self._scan) > 1 and not guess_ip)
        self._ambiguous_scan = ambiguous
        guess_fid = ""
        if not ambiguous:
            for item in self._scan or []:
                if not guess_ip:
                    guess_ip = str(item.get("ip") or "")
                if item.get("fid") and (not guess_ip or item.get("ip") == guess_ip):
                    guess_fid = str(item["fid"])

        picked = _pick_default(self._scan or [], guess_ip)
        display_ip, display_fid = guess_ip, guess_fid
        if user_input is not None:
            ip, fid, picked = _resolve_local_input(
                user_input, display_ip, display_fid
            )
            # 选中探测结果时，页面上的 IP / fId 自动用该台设备的值
            display_ip, display_fid = ip, fid
            if not ip:
                errors[CONF_DEVICE_IP] = "select_or_ip"
                self._probe_note = "⚠️ 请先从下拉框选择这台热水器，或手动填写它的 IP。"
            else:
                force = bool(user_input.get("force", True))
                fid, error, note = await _async_check_local(self.hass, ip, fid, force)
                self._probe_note = note
                if error == "invalid_ip":
                    errors[CONF_DEVICE_IP] = error
                elif error:
                    errors["base"] = error
                else:
                    self._device[CONF_DEVICE_IP] = ip
                    self._device[CONF_FID] = fid
                    _LOGGER.info("本地控制确认：%s（fId %s）", ip, fid or "待识别")
                    return await self.async_step_mqtt()

        # 用户已经明确选了某台时，就不再显示「无法判断哪台」的警告
        self._ambiguous_scan = ambiguous and picked == _PICK_MANUAL
        return self.async_show_form(
            step_id="local_ip",
            data_schema=_local_schema(
                display_ip,
                display_fid,
                self._scan,
                picked,
            ),
            errors=errors,
            description_placeholders={
                "device": _device_label(self._device) if self._device else "",
                "found": self._describe_scan(),
            },
        )

    async def _async_scan(self, ip_hint: str = "") -> list[dict[str, Any]]:
        """主动广播查询 + 被动监听 6 秒，返回局域网里的热水器."""
        found: list[dict[str, Any]] = []
        try:
            found = await self.hass.async_add_executor_job(
                discover_devices, ip_hint, 6.0
            )
        except Exception as err:  # noqa: BLE001 - 探测失败不阻塞流程
            _LOGGER.warning("探测局域网热水器失败：%s", err)
        _LOGGER.info("本地探测到 %s 台设备：%s", len(found), found)
        return found

    def _build_probe_note(self, guess_ip: str, found: list[dict[str, Any]]) -> str:
        """首屏就把「这个 IP 到底有没有探到」说清楚."""
        return _probe_note_for(guess_ip, found)

    def _describe_scan(self) -> str:
        """把探测结果写成中文，显示在表单里."""
        text = _describe_found(self._scan, self._probe_note)
        if self._ambiguous_scan:
            text += (
                "\n\n⚠️ 检测到多台热水器，无法判断哪台属于当前条目。"
                "请在上方下拉框选择这台热水器（选中后会自动使用它的 IP / fId），"
                "也可以手动填写 IP。不要选另一台，否则两台条目会指向同一台设备。"
            )
        return text

    # -------------------------------------------------------------- 第 4 屏：MQTT
    async def async_step_mqtt(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """MQTT 服务器设置（留空跳过），验证通过后创建条目."""
        errors: dict[str, str] = {}
        self._mqtt_error = ""

        if user_input is not None:
            host = str(user_input.get(CONF_HOST, "") or "").strip()
            mqtt_data: dict[str, Any] = {}
            if host:
                normalized = dict(user_input)
                normalized[CONF_HOST] = host
                normalized[CONF_USERNAME] = str(
                    user_input.get(CONF_USERNAME, "") or ""
                ).strip()
                try:
                    await _async_validate_mqtt(self.hass, normalized)
                except MqttConnectError as err:
                    errors["base"] = "mqtt_cannot_connect"
                    self._mqtt_error = str(err)
                else:
                    mqtt_data = normalized
            if not errors:
                return self._async_create_entry(mqtt_data)

        return self.async_show_form(
            step_id="mqtt",
            data_schema=_mqtt_schema(user_input),
            errors=errors,
            description_placeholders={
                "device": _device_label(self._device) if self._device else "",
                "error_msg": self._mqtt_error,
            },
        )

    # -------------------------------------------------------------- 创建条目
    def _async_create_entry(self, mqtt_data: dict[str, Any]) -> FlowResult:
        """把设备写进账号条目；已有账号则追加，不新建条目."""
        device = self._device
        water_heater = is_water_heater(device)
        mode = self._control_mode
        if not water_heater:
            mode = CONTROL_MODE_CLOUD

        device_data: dict[str, Any] = {
            CONF_DEVICE_ID: device.get(CONF_DEVICE_ID, ""),
            CONF_ALIAS: device.get(CONF_ALIAS, ""),
            CONF_MODEL: device.get(CONF_MODEL, ""),
            CONF_SERIES: device.get(CONF_SERIES, ""),
            CONF_SW_VERSION: device.get(CONF_SW_VERSION, ""),
            CONF_DEVICE_TYPE: device_kind(device),
            CONF_IS_WATER_HEATER: water_heater,
            CONF_CONTROL_MODE: mode,
            CONF_DEVICE_IP: str(device.get(CONF_DEVICE_IP) or ""),
            CONF_FID: str(device.get(CONF_FID) or ""),
            **mqtt_data,
        }

        label = (
            str(device.get(CONF_ALIAS) or "").strip()
            or str(device.get(CONF_MODEL) or "").strip()
            or str(device_kind(device) or "").strip()
            or "万和设备"
        )

        if self._existing_entry is not None:
            entry = self._existing_entry
            data = dict(entry.data)
            # 登录 / 复用账号时可能刷新过 token、uuid 或 ws_domain，
            # 追加设备要把新凭据一起写回，否则旧凭据过期后整条账号都连不上。
            data.update(
                {
                    key: value
                    for key, value in self._account.items()
                    if key in _ACCOUNT_KEYS and value not in (None, "")
                }
            )
            devices = _entry_devices(data)
            if any(
                str(item.get(CONF_DEVICE_ID) or "")
                == str(device_data.get(CONF_DEVICE_ID) or "")
                for item in devices
            ):
                return self.async_abort(reason="device_exists")
            devices.append(device_data)
            data[CONF_DEVICES] = devices
            self.hass.config_entries.async_update_entry(entry, data=data, version=5)
            _schedule_reload(self.hass, entry.entry_id)
            _LOGGER.info(
                "设备已追加到账号条目 %s：%s｜%s",
                _mask_log_text(entry.title),
                label,
                "本地控制" if mode == CONTROL_MODE_LOCAL else "云端控制",
            )
            return self.async_abort(
                reason="device_added", description_placeholders={"device": label}
            )

        data = {
            **self._account,
            **device_data,
            # 顶层保留第一台设备的镜像，兼容旧代码 / 旧测试
            CONF_DEVICES: [device_data],
        }
        title = f"万和智能（{self._account.get(CONF_MOBILE, '')}）"
        _LOGGER.info(
            "账号条目创建完成：%s｜%s｜%s｜%s",
            _mask_log_text(title),
            label,
            "本地控制" if mode == CONTROL_MODE_LOCAL else "云端控制",
            f"MQTT {mqtt_data.get(CONF_HOST)}:{mqtt_data.get(CONF_PORT)}"
            if mqtt_data.get(CONF_HOST)
            else "未启用 MQTT",
        )
        return self.async_create_entry(title=title, data=data)

    @staticmethod
    def async_get_options_flow(config_entry) -> "VanwardOptionsFlow":
        """集成条目上的「配置」按钮：随时切换云端 / 本地控制."""
        return VanwardOptionsFlow(config_entry)


class VanwardOptionsFlow(config_entries.OptionsFlow):
    """选项流程：切换控制通道，本地时可重新探测并改 IP / fId."""

    def __init__(self, entry=None) -> None:
        """兼容新旧 HA：新版本由框架注入 config_entry."""
        super().__init__()
        self._entry_fallback = entry
        self._scan: list[dict[str, Any]] | None = None
        self._probe_note = ""
        self._ambiguous_scan = False
        self._selected_index: int | None = None

    @property
    def entry(self):
        """当前配置条目."""
        return getattr(self, "config_entry", None) or self._entry_fallback

    def _devices(self) -> list[dict[str, Any]]:
        """账号条目下的全部设备."""
        entry = self.entry
        if entry is None:
            return []
        return _entry_devices(entry.data)

    def _device_index(self) -> int:
        """当前正在编辑的设备下标."""
        devices = self._devices()
        if self._selected_index is None or not (0 <= self._selected_index < len(devices)):
            return 0
        return self._selected_index

    def _device_data(self) -> dict[str, Any]:
        """当前正在编辑的设备数据."""
        devices = self._devices()
        return dict(devices[self._device_index()]) if devices else {}

    async def async_step_select_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """账号下有多台设备时先选一台再配置."""
        devices = self._devices()
        if not devices:
            return self.async_abort(reason="device_missing")
        if user_input is not None:
            try:
                index = int(user_input.get("device_index", 0))
            except (TypeError, ValueError):
                index = 0
            if 0 <= index < len(devices):
                self._selected_index = index
                return await self.async_step_init()
        choices = {
            str(index): _entry_label(device)
            for index, device in enumerate(devices)
        }
        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema(
                {vol.Required("device_index", default="0"): vol.In(choices)}
            ),
            description_placeholders={"count": str(len(devices))},
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """第 1 步：选云端 / 本地."""
        if not self._devices():
            return self.async_abort(reason="device_missing")
        if len(self._devices()) > 1 and self._selected_index is None:
            return await self.async_step_select_device()
        data = self._device_data()
        is_wh = bool(data.get(CONF_IS_WATER_HEATER, is_water_heater(data)))
        current = str(data.get(CONF_CONTROL_MODE) or CONTROL_MODE_CLOUD)
        if not is_wh and current != CONTROL_MODE_CLOUD:
            # 非热水器只有云端选项，默认值必须落在可选项里。
            current = CONTROL_MODE_CLOUD
        errors: dict[str, str] = {}

        if user_input is not None:
            mode = str(user_input.get(CONF_CONTROL_MODE) or CONTROL_MODE_CLOUD)
            reprobe = bool(user_input.get(CONF_REPROBE, False))
            if mode not in (CONTROL_MODE_CLOUD, CONTROL_MODE_LOCAL):
                mode = CONTROL_MODE_CLOUD
            if mode == CONTROL_MODE_LOCAL and not is_wh:
                errors[CONF_CONTROL_MODE] = "local_water_heater_only"
            if not errors:
                if mode == CONTROL_MODE_LOCAL:
                    # 条目里已经保存过 IP / fId 时直接复用，不再重新探测。
                    # 本地 -> 云端会保留这两个字段，所以云端 -> 本地切回来
                    # 不应该再让用户确认一遍；只有从没配置过 IP，或用户明确
                    # 勾选「重新探测」时才进探测页。
                    saved_ip = str(data.get(CONF_DEVICE_IP) or "").strip()
                    if saved_ip and not reprobe:
                        return self._async_save(
                            mode,
                            saved_ip,
                            str(data.get(CONF_FID) or ""),
                        )
                    return await self.async_step_local_ip()
                return self._async_save(
                    mode,
                    str(data.get(CONF_DEVICE_IP) or ""),
                    str(data.get(CONF_FID) or ""),
                )

        options = {
            CONTROL_MODE_CLOUD: "云端控制（走万和云，可远程，约 1 秒刷新）",
        }
        if is_wh:
            options[CONTROL_MODE_LOCAL] = (
                "本地控制（局域网 UDP 7799，需已绑定浴控器，约 0.5 秒响应）"
            )
        fields = {
            vol.Required(CONF_CONTROL_MODE, default=current): vol.In(options),
        }
        if is_wh:
            fields[vol.Optional(CONF_REPROBE, default=False)] = bool
        schema = vol.Schema(fields)
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "device": _entry_label(data),
                "current": "本地控制" if current == CONTROL_MODE_LOCAL else "云端控制",
                "ip": str(data.get(CONF_DEVICE_IP) or "未填写"),
                "heaters_only": "" if is_wh else "\n这台设备不是热水器，只能使用云端控制。",
                "power_help": ""
                if is_wh
                else "\n\n只有已实机验证的型号才会由档案自动生成电源、风速、照明等可写实体；未验证的品类 / 型号只显示只读状态传感器，不会创建电源、风速、照明实体，也不需要再填电源下标。\n确需排障时，可先用「云端状态」属性查看 status_N，再用管理员服务 vanward.set_status 按下标下发（必须填 device_id）。",
            },
        )

    async def async_step_local_ip(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """第 2 步（仅本地）：重新探测并确认热水器 IP."""
        data = self._device_data()
        errors: dict[str, str] = {}

        guess_ip = str(data.get(CONF_DEVICE_IP) or "").strip()
        if self._scan is None:
            self._scan = await self._async_scan(guess_ip)
            self._probe_note = _probe_note_for(guess_ip, self._scan)

        # 条目没有 IP、又探测到多台时，不能默认第一台，否则会把另一台配进来。
        ambiguous = bool(self._scan and len(self._scan) > 1 and not guess_ip)
        self._ambiguous_scan = ambiguous
        guess_fid = str(data.get(CONF_FID) or "")
        if not ambiguous:
            for item in self._scan or []:
                if not guess_ip:
                    guess_ip = str(item.get("ip") or "")
                if item.get("fid") and (not guess_ip or item.get("ip") == guess_ip):
                    guess_fid = str(item["fid"])

        picked = _pick_default(self._scan or [], guess_ip)
        display_ip, display_fid = guess_ip, guess_fid
        if user_input is not None:
            ip, fid, picked = _resolve_local_input(
                user_input, display_ip, display_fid
            )
            display_ip, display_fid = ip, fid
            if not ip:
                errors[CONF_DEVICE_IP] = "select_or_ip"
                self._probe_note = "⚠️ 请先从下拉框选择这台热水器，或手动填写它的 IP。"
            else:
                force = bool(user_input.get("force", True))
                fid, error, note = await _async_check_local(self.hass, ip, fid, force)
                self._probe_note = note
                if error == "invalid_ip":
                    errors[CONF_DEVICE_IP] = error
                elif error:
                    errors["base"] = error
                else:
                    return self._async_save(CONTROL_MODE_LOCAL, ip, fid)

        found_text = _describe_found(self._scan, self._probe_note)
        if ambiguous and picked == _PICK_MANUAL:
            found_text += (
                "\n\n⚠️ 检测到多台热水器，无法判断哪台属于当前条目。"
                "请在上方下拉框选择这台热水器（选中后会自动使用它的 IP / fId），"
                "也可以手动填写 IP。不要选另一台，否则两台条目会指向同一台设备。"
            )
        elif guess_ip and self._scan and len(self._scan) > 1 and display_ip == guess_ip:
            found_text += (
                f"\n\n已按本条目原来的 IP {guess_ip} 预填，"
                "下拉框也默认选中它，不会自动跳到另一台。"
            )
        return self.async_show_form(
            step_id="local_ip",
            data_schema=_local_schema(
                display_ip,
                display_fid,
                self._scan,
                picked,
            ),
            errors=errors,
            description_placeholders={
                "device": _entry_label(data),
                "found": found_text,
            },
        )

    async def _async_scan(self, ip_hint: str = "") -> list[dict[str, Any]]:
        """主动广播查询 + 被动监听，返回局域网里的热水器."""
        found: list[dict[str, Any]] = []
        try:
            found = await self.hass.async_add_executor_job(
                discover_devices, ip_hint, 6.0
            )
        except Exception as err:  # noqa: BLE001 - 探测失败不阻塞流程
            _LOGGER.warning("探测局域网热水器失败：%s", err)
        return found

    def _async_save(
        self,
        mode: str,
        ip: str,
        fid: str,
    ) -> FlowResult:
        """写回选中设备并安排条目重载."""
        entry = self.entry
        index = self._device_index()
        data = dict(entry.data)
        devices = _entry_devices(data)
        if not devices:
            return self.async_abort(reason="device_missing")

        device = dict(devices[index])
        device[CONF_CONTROL_MODE] = mode
        device[CONF_DEVICE_IP] = ip or ""
        device[CONF_FID] = fid or ""
        devices[index] = device
        data[CONF_DEVICES] = devices
        if index == 0:
            # 顶层字段是第一台设备的镜像，保持同步
            data[CONF_CONTROL_MODE] = mode
            data[CONF_DEVICE_IP] = ip or ""
            data[CONF_FID] = fid or ""
        self.hass.config_entries.async_update_entry(entry, data=data)
        _LOGGER.info(
            "控制方式已更新：%s｜%s｜%s｜IP %s",
            _mask_log_text(entry.title),
            _entry_label(device),
            "本地控制" if mode == CONTROL_MODE_LOCAL else "云端控制",
            ip or "未填写",
        )
        _schedule_reload(self.hass, entry.entry_id)
        return self.async_create_entry(title="", data={})


def _entry_label(data: dict[str, Any]) -> str:
    """选项界面里显示设备：别名｜品类｜型号."""
    alias = str(data.get(CONF_ALIAS) or "").strip() or "未命名设备"
    kind = str(data.get(CONF_DEVICE_TYPE) or "").strip() or "未知类型"
    model = str(data.get(CONF_MODEL) or "").strip() or "未知型号"
    return f"{alias}｜{kind}｜{model}"


def _safe_int(value: Any, default: int, low: int, high: int) -> int:
    """把可能缺失 / 脏的配置值转成整数，失败时用默认值并收进区间."""
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(low, min(high, number))


def _clamp(value: Any, low: int, high: int) -> int:
    """把用户填的下标 / 值收进合法区间，避免脏数据下发到云端."""
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return low
    return max(low, min(high, number))


def _probe_note_for(guess_ip: str, found: list[dict[str, Any]]) -> str:
    """首屏提示：这个 IP 有没有探到."""
    if not guess_ip:
        return ""
    hit = next((item for item in found if item.get("ip") == guess_ip), None)
    if hit is None:
        return f"⚠️ {guess_ip} 暂未探测到应答，请核对 IP 后提交（提交时会重试 3 次）。"
    fid = str(hit.get("fid") or "")
    tail = f"，fId …{fid[-8:]}" if fid else ""
    return f"✅ {guess_ip} 已探测到{tail}。"


def _describe_found(found: list[dict[str, Any]] | None, note: str) -> str:
    """探测结果的中文描述（配置流程与选项流程共用）."""
    lines: list[str] = []
    if not found:
        lines.append("⚠️ 未探测到热水器：局域网里没有收到 7799 应答或广播。")
        lines.append(
            "请确认浴控器已绑定、HA 与热水器在同一网段；"
            "也可以直接填热水器 IP 后提交（会再探测 3 次）。"
        )
    else:
        lines.append(f"✅ 已探测到 {len(found)} 台设备：")
        for item in found:
            fid = str(item.get("fid") or "")
            suffix = f"，fId …{fid[-8:]}" if fid else "，fId 未知"
            lines.append(f"• {item.get('ip')}{suffix}")
        lines.append(
            "可在上方下拉框选择本台热水器，选中后会自动使用它的 IP / fId；"
            "也可以手动填写 IP。"
        )
    if note:
        lines.extend(["", note])
    return "\n".join(lines)


