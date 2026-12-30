"""设备档案（profile）：用数据描述「某个品类怎么读写 Status 数组」.

万和云所有品类都靠一整包 ``Status`` 数组控制：App 把回读的 Status 按下标
重排成一份「写数组」，改其中一位后整包发回。不同品类 / 系列的写数组长度与
下标含义都不一样，与其为每个品类写一套 platform，不如用 JSON 档案描述：

* ``write_map``：写数组第 i 位取自回读 Status 的哪一位（``null`` 表示常量 0）；
* ``fields``：每个可控 / 可读字段占写数组或回读数组的哪一位。

档案放在 ``profiles/*.json``（内置）与 ``<HA 配置目录>/vanward_profiles/*.json``
（用户覆盖，同 id 覆盖内置），新增品类只需要加一个 JSON 文件。

本模块只依赖标准库，方便离线测试。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

_LOGGER = logging.getLogger(__name__)

BUILTIN_PROFILE_DIR = Path(__file__).with_name("profiles")
CUSTOM_PROFILE_DIR_NAME = "vanward_profiles"

# 字段可以落在这些平台
SUPPORTED_PLATFORMS = ("switch", "select", "number", "sensor", "button")


def _as_int(value: Any, default: int = 0) -> int:
    """尽量把值转成整数，转不了就用默认值."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _status_int(value: Any) -> int | None:
    """回读值转整数；云端偶尔给 "1.0" 这种浮点串，转不了返回 None."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _as_index(value: Any) -> int | None:
    """把 JSON 里可能写成字符串的下标转成 int；空值保持 None."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as err:
        raise ValueError(f"状态下标 {value!r} 不是整数") from err


def _as_float(value: Any, default: float | None = None) -> float | None:
    """把 JSON 里的 min / max / step / scale 统一转成 float.

    档案写错类型时在「加载档案」阶段就报清晰错误，避免平台装载时
    ``float(None)`` 让整个集成进入 SETUP_ERROR。
    """
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError) as err:
        raise ValueError(f"数值 {value!r} 不是数字") from err


def _as_bool(value: Any, default: bool = True) -> bool:
    """兼容 JSON 里的 true / "false" / 0 等写法."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "否")
    return bool(value)


def _normalize(text: Any) -> str:
    """去掉空白与大小写差异，便于品类名匹配."""
    return "".join(str(text or "").split()).upper()


def _variant_tokens(values: Iterable[str]) -> set[str]:
    """把 "L26SE/L26SEG" 这类合并写法拆成多个候选值.

    App 里 260 系列既有 "L26SE" 也有 "L26SE/L26SEG" 的写法，
    设备上报的系列只可能是其中一种，拆开比对才不会漏。
    """
    tokens: set[str] = set()
    for item in values:
        text = _normalize(item)
        if not text:
            continue
        tokens.add(text)
        if "/" in text:
            tokens.update(part for part in text.split("/") if part)
    return tokens


@dataclass(frozen=True)
class ProfileField:
    """档案里的一个字段（一个实体）."""

    key: str
    name: str
    platform: str
    # 控制：写到写数组的哪一位
    write: int | None = None
    # 回读：读回读数组的哪一位
    read: int | None = None
    on_value: int = 1
    off_value: int = 0
    press_value: int = 1
    # select：显示名 -> 下发值（保持 JSON 里的顺序）
    options: dict[str, int] = field(default_factory=dict)
    minimum: float | None = None
    maximum: float | None = None
    step: float = 1
    # 回读值换算：real = raw * scale
    scale: float = 1
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    icon: str | None = None
    precision: int | None = None
    # sensor：原始值 -> 文本（例如 0 待机 / 1 运行）
    value_map: dict[int, str] = field(default_factory=dict)
    enabled_default: bool = True
    # 依赖设备开机：设备关机或电源位未知时，实体置灰并拒绝动作
    requires_power: bool = False
    # 只接受这些值（烟机模式 / 风速 / 照明等），回读越界就拒绝整帧
    valid_values: tuple[int, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProfileField":
        """从 JSON 字典构造字段，字段名写错时尽早报错."""
        platform = str(raw.get("platform") or "").strip()
        if platform not in SUPPORTED_PLATFORMS:
            raise ValueError(f"字段 {raw.get('key')} 的平台 {platform!r} 不支持")
        key = str(raw.get("key") or "").strip()
        if not key:
            raise ValueError(f"字段缺少 key：{raw}")
        name = str(raw.get("name") or key).strip()
        raw_options = raw.get("options") or {}
        if not isinstance(raw_options, dict):
            raise ValueError(f"字段 {key} 的 options 必须是对象")
        raw_value_map = raw.get("value_map") or {}
        if not isinstance(raw_value_map, dict):
            raise ValueError(f"字段 {key} 的 value_map 必须是对象")
        options = {
            str(label): _as_int(value)
            for label, value in raw_options.items()
        }
        value_map = {
            _as_int(raw_value): str(label)
            for raw_value, label in raw_value_map.items()
        }
        minimum = _as_float(raw.get("min"))
        maximum = _as_float(raw.get("max"))
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError(f"字段 {key} 的 min 大于 max")
        step = _as_float(raw.get("step"), 1.0)
        if step is None:
            step = 1.0
        if step <= 0:
            raise ValueError(f"字段 {key} 的 step 必须大于 0")
        scale = _as_float(raw.get("scale"), 1.0)
        if scale is None or scale <= 0:
            raise ValueError(f"字段 {key} 的 scale 必须大于 0")
        write = _as_index(raw.get("write"))
        read = _as_index(raw.get("read"))
        raw_valid = raw.get("valid_values") or ()
        if isinstance(raw_valid, str) or not isinstance(raw_valid, (list, tuple)):
            raise ValueError(f"字段 {key} 的 valid_values 必须是数组")
        valid_values = tuple(_as_int(item) for item in raw_valid)
        if write is not None and write < 0:
            raise ValueError(f"字段 {key} 的写下标不能为负数")
        if read is not None and read < 0:
            raise ValueError(f"字段 {key} 的回读下标不能为负数")
        return cls(
            key=key,
            name=name,
            platform=platform,
            write=write,
            read=read,
            on_value=_as_int(raw.get("on_value", 1), 1),
            off_value=_as_int(raw.get("off_value", 0), 0),
            press_value=_as_int(raw.get("press_value", 1), 1),
            options=options,
            minimum=minimum,
            maximum=maximum,
            step=step,
            # scale 必须大于 0，否则实体换算和写回都会失真
            scale=scale,
            unit=raw.get("unit"),
            device_class=raw.get("device_class"),
            state_class=raw.get("state_class"),
            icon=raw.get("icon"),
            precision=_as_index(raw.get("precision")),
            value_map=value_map,
            enabled_default=_as_bool(raw.get("enabled_default"), True),
            requires_power=_as_bool(raw.get("requires_power"), False),
            valid_values=valid_values,
        )


@dataclass(frozen=True)
class DeviceProfile:
    """一个品类的读写档案."""

    id: str
    name: str
    types: tuple[str, ...] = ()
    series: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    exclude_series: tuple[str, ...] = ()
    # 是否允许用型号里的片段兜底识别系列。壁挂炉的单字母 / 短系列
    # （L / H / PB2）会出现在 L1PB26 这类任意型号里，必须关掉，只认
    # 设备上报的 Product.Series。
    series_from_model: bool = True
    write_map: tuple[int | None, ...] = ()
    fields: tuple[ProfileField, ...] = ()
    # 特殊控制帧：目前只有烟机（range_hood）需要按整帧校验后组帧下发
    command: str = ""
    # 关机必须发全 0 完整状态数组（烟机实测，短帧关机码不生效）
    power_off_full_zero: bool = False
    # 开机时回读缺失 / 为 0 的字段用这些安全值代替（例如烟机风速 0 → 2），
    # 只在「从关机态开机」时使用，避免切换照明等操作顺手改风速。
    on_defaults: dict[str, int] = field(default_factory=dict)
    # 同分档案的优先级：数字大的优先，避免依赖文件名顺序
    priority: int = 0
    # 是否已在真机验证过写入。未验证的档案只允许创建 sensor，
    # 所有写实体、写数组和烟机组帧都会被拒绝，避免把 APK 里抄来的
    # 布局直接下发给真实设备。
    verified: bool = False
    # 用户覆盖档案可以写 "disabled": true 停用某个内置档案
    disabled: bool = False
    note: str = ""
    source: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DeviceProfile":
        """从 JSON 字典构造档案."""
        profile_id = str(raw.get("id") or "").strip()
        if not profile_id:
            raise ValueError("档案缺少 id")
        raw_map = raw.get("write_map") or ()
        if not isinstance(raw_map, (list, tuple)):
            raise ValueError(f"档案 {profile_id} 的 write_map 必须是数组")
        write_map = tuple(
            _as_index(item) for item in raw_map
        )
        for index, item in enumerate(write_map):
            if item is not None and item < 0:
                raise ValueError(f"档案 {profile_id} 的 write_map[{index}] 不能为负数")
        raw_fields = raw.get("fields") or ()
        if not isinstance(raw_fields, (list, tuple)):
            raise ValueError(f"档案 {profile_id} 的 fields 必须是数组")
        fields = tuple(ProfileField.from_dict(item) for item in raw_fields)
        seen: set[str] = set()
        for item in fields:
            if item.key in seen:
                raise ValueError(f"档案 {profile_id} 的字段 {item.key} 重复")
            seen.add(item.key)

        def str_tuple(key: str) -> tuple[str, ...]:
            """字符串按单个值处理，避免 "types": "烟机" 被拆成一个个汉字."""
            value = raw.get(key) or ()
            if isinstance(value, str):
                return (value,)
            if not isinstance(value, (list, tuple)):
                raise ValueError(f"档案 {profile_id} 的 {key} 必须是数组")
            return tuple(str(item) for item in value)

        raw_on_defaults = raw.get("on_defaults") or {}
        if not isinstance(raw_on_defaults, dict):
            raise ValueError(f"档案 {profile_id} 的 on_defaults 必须是对象")
        on_defaults = {
            str(key): _as_int(value)
            for key, value in raw_on_defaults.items()
        }

        return cls(
            id=profile_id,
            name=str(raw.get("name") or profile_id),
            types=str_tuple("types"),
            series=str_tuple("series"),
            models=str_tuple("models"),
            exclude_series=str_tuple("exclude_series"),
            series_from_model=_as_bool(raw.get("series_from_model"), True),
            write_map=write_map,
            fields=fields,
            command=str(raw.get("command") or "").strip(),
            power_off_full_zero=_as_bool(raw.get("power_off_full_zero"), False),
            on_defaults=on_defaults,
            priority=_as_int(raw.get("priority", 0), 0),
            verified=_as_bool(raw.get("verified"), False),
            disabled=_as_bool(raw.get("disabled"), False),
            note=str(raw.get("note") or ""),
            source=str(raw.get("source") or ""),
        )

    # ------------------------------------------------------------ 匹配

    def matches(self, entry_data: dict[str, Any]) -> bool:
        """按设备类型 / 系列 / 型号判断档案是否适用于这台设备."""
        from .const import CONF_ALIAS, CONF_DEVICE_TYPE, CONF_MODEL, CONF_SERIES

        device_type = _normalize(entry_data.get(CONF_DEVICE_TYPE))
        model = _normalize(entry_data.get(CONF_MODEL))
        series = _normalize(entry_data.get(CONF_SERIES))
        alias = _normalize(entry_data.get(CONF_ALIAS))
        haystack = " ".join((device_type, model, series, alias))

        if self.types and not any(
            _normalize(word) in haystack for word in self.types
        ):
            return False

        def series_hit(values: tuple[str, ...], allow_model: bool = True) -> bool:
            """系列命中：设备上报的系列完全一致，或型号里含该系列.

            云端有些设备不上报 ``Series``，但型号里带系列（``CXW-310-L13Q``、
            ``CXW-200-L26TF``）。只对 3 个字符以上的系列做型号包含比对，
            避免壁挂炉单字母系列（S / L / H）在任意型号里误命中；1~2 个
            字符的系列必须与设备上报的 Series 完全一致。
            ``allow_model=False`` 的档案（壁挂炉）完全不看型号片段，只认
            设备上报的 Product.Series，防止 ``L1PB26`` 里的 ``PB2`` 被误判。
            """
            tokens = _variant_tokens(values)
            if not tokens:
                return False
            if series and series in tokens:
                return True
            if allow_model and model:
                parts = {part for part in re.split(r"[^0-9A-Z]+", model) if part}
                for token in tokens:
                    if len(token) < 3:
                        continue
                    if token in parts:
                        return True
                    # 长系列（310 / L26SE / BF05）允许出现在型号中间：
                    # CXW-310-L13Q、CXW-200-L26TF 这类型号只带系列不带分隔。
                    if token in model:
                        return True
            return False

        if self.exclude_series and series_hit(
            self.exclude_series, self.series_from_model
        ):
            return False
        # 系列 / 型号是「进一步限定」：档案里写了就必须对上。
        # 同时写 series 和 models 时按「或」处理：这类档案通常是一份协议
        # 覆盖多个系列 / 型号（例如净水器 483），设备只上报其中一种。
        series_ok = (
            series_hit(self.series, self.series_from_model) if self.series else False
        )
        model_ok = (
            bool(model) and model in _variant_tokens(self.models)
        ) if self.models else False
        if self.series and self.models:
            if not (series_ok or model_ok):
                return False
        elif self.series and not series_ok:
            return False
        elif self.models and not model_ok:
            return False
        return True

    def score(self, entry_data: dict[str, Any]) -> int:
        """越具体的档案分越高（系列 / 型号精确匹配优先于只看品类）."""
        points = self.priority
        if self.series:
            points += 4
        if self.models:
            points += 4
        if self.types:
            points += 1
        return points

    # ------------------------------------------------------------ 读写

    def build_write(
        self,
        read: Iterable[Any],
        skip_valid_keys: Iterable[str] = (),
    ) -> list[int]:
        """按 ``write_map`` 把回读数组重排成写数组.

        返回空数组表示「不能安全下发」：映射下标越界、值不是整数，或
        声明了 ``valid_values`` 的字段（烟机模式 / 风速等）在回读里缺失 / 越界。
        调用方必须拒绝整帧，绝不能用 0 补齐，否则回读少几项时会把整包
        无关字段（电源、风速、照明）一起写成 0。
        """
        values = list(read)
        if not self.verified:
            # 未在真机验证的档案只能读：即使调用方拿到了字段对象，
            # 也不能把 APK 推导出来的写数组发给真实设备。
            _LOGGER.warning("档案 %s 尚未实机验证，拒绝写入", self.id)
            return []
        result: list[int] = []
        for position, item in enumerate(self.write_map):
            if item is None:
                # JSON 里显式 null 才表示「有意写常量 0」
                result.append(0)
                continue
            if item < 0 or item >= len(values):
                _LOGGER.warning(
                    "档案 %s 的 write_map[%s] 指向回读下标 %s，回读只有 %s 项，拒绝整帧",
                    self.id,
                    position,
                    item,
                    len(values),
                )
                return []
            number = _status_int(values[item])
            if number is None:
                _LOGGER.warning(
                    "档案 %s 的 write_map[%s] 回读值 %r 不是整数，拒绝整帧",
                    self.id,
                    position,
                    values[item],
                )
                return []
            result.append(number)

        # 烟机的照明 / 模式 / 风速 / 延时：回读缺失或非法时不能猜默认值，
        # 否则切换照明会顺带把模式、风速改掉。
        # skip_valid_keys 仅供「烟机从关机态开机」使用：由档案 on_defaults
        # 给出安全值，组帧时再覆盖，避免关机回读 0 把开机整帧卡死。
        skipped = set(skip_valid_keys)
        for item in self.fields:
            if item.write is None or not item.valid_values:
                continue
            if item.key in skipped:
                continue
            if item.read is None or item.read >= len(values):
                _LOGGER.warning(
                    "档案 %s 的字段 %s 缺回读值（下标 %s），拒绝整帧",
                    self.id,
                    item.key,
                    item.read,
                )
                return []
            number = _status_int(values[item.read])
            if number is None or number not in item.valid_values:
                _LOGGER.warning(
                    "档案 %s 的字段 %s 回读值 %r 不在允许值 %s 内，拒绝整帧",
                    self.id,
                    item.key,
                    values[item.read],
                    item.valid_values,
                )
                return []
        return result

    @property
    def write_length(self) -> int:
        """写数组长度（0 表示档案没定义）."""
        return len(self.write_map)

    def field_by_key(self, key: str) -> ProfileField | None:
        """按 key 找字段."""
        for item in self.fields:
            if item.key == key:
                return item
        return None

    def fields_for(self, platform: str) -> list[ProfileField]:
        """取某个平台的全部字段；未验证档案只能暴露 sensor."""
        if not self.verified and platform != "sensor":
            return []
        return [item for item in self.fields if item.platform == platform]


# ---------------------------------------------------------------- 加载


def _load_file(path: Path) -> list[DeviceProfile]:
    """读一个 JSON 文件，支持单个对象或数组."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        _LOGGER.warning("档案 %s 读取失败：%s", path, err)
        return []
    items = raw if isinstance(raw, list) else [raw]
    profiles: list[DeviceProfile] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        item = dict(item)
        if item.get("_draft"):
            # 生成器产出的草稿还没人工确认，加载了反而会抢匹配
            _LOGGER.debug("跳过草稿档案 %s", item.get("id"))
            continue
        item.setdefault("source", path.name)
        if item.get("disabled"):
            # 允许用户覆盖档案只写 {"id": "...", "disabled": true} 停用内置档案
            profile_id = str(item.get("id") or "").strip()
            if profile_id:
                profiles.append(
                    DeviceProfile(id=profile_id, name=profile_id, disabled=True)
                )
            continue
        try:
            profiles.append(DeviceProfile.from_dict(item))
        except (TypeError, ValueError, AttributeError) as err:
            _LOGGER.warning("档案 %s 内容有误：%s", path, err)
    return profiles


def _load_dir(directory: Path) -> list[DeviceProfile]:
    """读一个目录下的全部 *.json（按文件名排序，结果稳定）."""
    if not directory.is_dir():
        return []
    profiles: list[DeviceProfile] = []
    for path in sorted(directory.glob("*.json")):
        profiles.extend(_load_file(path))
    return profiles


def load_profiles(custom_dir: str | Path | None = None) -> list[DeviceProfile]:
    """加载内置档案 + 生成档案 + 用户覆盖档案（同 id 后者覆盖前者）."""
    merged: dict[str, DeviceProfile] = {}
    order: list[str] = []

    def _add(items: Iterable[DeviceProfile]) -> None:
        for item in items:
            if item.disabled:
                merged.pop(item.id, None)
                if item.id in order:
                    order.remove(item.id)
                _LOGGER.debug("档案 %s 已被用户停用", item.id)
                continue
            if item.id not in merged:
                order.append(item.id)
            merged[item.id] = item

    _add(_load_dir(BUILTIN_PROFILE_DIR))
    _add(_load_dir(BUILTIN_PROFILE_DIR / "generated"))
    if custom_dir:
        _add(_load_dir(Path(custom_dir)))

    return [merged[profile_id] for profile_id in order]


def match_profile(
    entry_data: dict[str, Any], profiles: Iterable[DeviceProfile]
) -> DeviceProfile | None:
    """给一台设备挑最合适的档案；没有匹配就返回 None."""
    candidates = [item for item in profiles if item.matches(entry_data)]
    if not candidates:
        return None
    candidates.sort(key=lambda item: item.score(entry_data), reverse=True)
    if len(candidates) > 1:
        _LOGGER.debug(
            "设备 %s 命中多个档案：%s，采用 %s",
            entry_data.get("device_id"),
            [item.id for item in candidates],
            candidates[0].id,
        )
    return candidates[0]
