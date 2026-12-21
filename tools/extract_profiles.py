"""只读档案生成器：从万和云控制页扒出「某品类怎么写 Status 数组」.

用法（不会向设备下发任何指令）：

    # 1) 先看账号下有哪些设备、ProductId 是多少
    python tools/extract_profiles.py --mobile 13800000000 --password **** --list

    # 2) 给某台设备拉控制页，生成草稿档案
    python tools/extract_profiles.py --mobile ... --password ... \
        --device 洗碗机 --write

    # 3) 已经保存过控制页时离线解析
    python tools/extract_profiles.py --html 洗碗机.html --type 洗碗机 --series 511

输出：
* ``custom_components/vanward/profiles/generated/draft_<型号>.json`` 草稿档案
  （``write_map`` 长度已确定，每一位的含义与字段需要人工确认）；
* 同目录下 ``draft_<型号>.html`` 原始控制页，方便对照 ``qN_xxx`` 字段。

原理（来自 APK 逆向）：
* ``POST /api/user/getProductCtrlPage`` 传 ``productId``，返回 ``Data.FileUrl``；
* 控制页里的 ``qN_xxx`` 就是写数组第 N 位，``pM_xxx`` 是回读第 M 位；
* 页面里出现的 ``Status: [...]`` 数组长度通常等于该品类的写数组长度。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONST_PATH = ROOT / "custom_components" / "vanward" / "const.py"
DEFAULT_OUT = ROOT / "custom_components" / "vanward" / "profiles" / "generated"
UA = "Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"


def load_const():
    """按路径加载 const.py，避免触发需要 Home Assistant 的包 __init__."""
    spec = importlib.util.spec_from_file_location("vw_const", CONST_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CONST = load_const()

Q_FIELD = re.compile(r"q(\d{1,2})_([A-Za-z][A-Za-z0-9_]{1,30})")
P_FIELD = re.compile(r"p(\d{1,2})_([A-Za-z][A-Za-z0-9_]{1,30})")
STATUS_ARRAY = re.compile(r"Status\s*:\s*\[([0-9,\s]{1,240})\]")


# ---------------------------------------------------------------- HTTP


def post_form(url: str, data: dict, timeout: int = 20) -> dict:
    """提交 form-urlencoded 并解析 JSON（与 App 的 httpPostNoAuth 一致）."""
    body = urllib.parse.urlencode(data).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "ignore")[:200]
        raise SystemExit(f"请求 {url} 失败：HTTP {err.code} {detail}") from err
    except urllib.error.URLError as err:
        raise SystemExit(f"请求 {url} 失败：{err.reason}") from err
    try:
        return json.loads(text)
    except ValueError:
        raise SystemExit(f"{url} 返回的不是 JSON：{text[:200]}") from None


def fetch_text(url: str, timeout: int = 30) -> str:
    """下载控制页 HTML."""
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = "https://rubyapi.vanward.com" + url
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read().decode(charset, "ignore")
    except (urllib.error.HTTPError, urllib.error.URLError) as err:
        raise SystemExit(f"下载控制页失败：{err}") from err


# ---------------------------------------------------------------- 数据提取


def login(mobile: str, password: str) -> tuple[str, str]:
    """手机号 + 密码登录，返回 (uuid, token)."""
    data = post_form(CONST.LOGIN_URL, {"code": "", "mobile": mobile, "password": password})
    user = data.get("User") if isinstance(data, dict) else None
    if not isinstance(user, dict) or not user.get("Token"):
        message = data.get("Message") if isinstance(data, dict) else ""
        raise SystemExit(f"登录失败：{message or '账号或密码错误'}")
    return str(user.get("Uuid") or ""), str(user.get("Token") or "")


def _walk_devices(payload, depth: int = 0) -> list[dict]:
    """从任意包裹层级里捞设备列表."""
    if not isinstance(payload, dict) or depth > 2:
        return []
    items: list[dict] = []
    for key in ("Data", "data", "Devices", "DeviceList", "List", "Items"):
        value = payload.get(key)
        if isinstance(value, list):
            items.extend(item for item in value if isinstance(item, dict))
        elif isinstance(value, dict):
            items.extend(_walk_devices(value, depth + 1))
    return items


def fetch_devices(uuid: str, token: str) -> list[dict]:
    """账号下已绑定设备（失败返回空列表，由调用方给出提示）."""
    data = post_form(CONST.BIND_DEVICES_URL, {"uuid": uuid, "token": token})
    items = _walk_devices(data)
    result = []
    for item in items:
        product = item.get("Product") if isinstance(item.get("Product"), dict) else {}
        result.append(
            {
                "device_id": str(
                    item.get("DeviceId") or item.get("deviceId") or item.get("Id") or ""
                ),
                "alias": str(item.get("Alias") or item.get("DeviceName") or ""),
                "type": str(
                    item.get("Type")
                    or item.get("CatagoryName")
                    or product.get("Type")
                    or product.get("Name")
                    or ""
                ),
                "model": str(product.get("Model") or item.get("Model") or ""),
                "series": str(product.get("Series") or item.get("Series") or ""),
                "product_id": str(
                    product.get("ProductId")
                    or product.get("ProductID")
                    or item.get("ProductId")
                    or ""
                ),
                "online": bool(item.get("isOnline", item.get("IsOnline", False))),
            }
        )
    return result


def fetch_ctrl_page(uuid: str, token: str, product_id: str) -> str:
    """按 ProductId 换控制页地址."""
    data = post_form(
        CONST.CTRL_PAGE_URL,
        {"uuid": uuid, "token": token, "productId": product_id},
    )
    inner = data.get("Data") if isinstance(data, dict) else None
    file_url = ""
    if isinstance(inner, dict):
        file_url = str(inner.get("FileUrl") or inner.get("fileUrl") or "")
    if not file_url:
        raise SystemExit(f"getProductCtrlPage 没有返回 FileUrl：{str(data)[:200]}")
    # App 会把参数编码进 #/?ob=，抓页面时去掉片段
    return fetch_text(file_url.split("#", 1)[0])


def analyze(html: str) -> dict:
    """从控制页里提取 q/p 字段与 Status 数组长度."""
    q_fields: dict[str, list[str]] = {}
    for index, name in Q_FIELD.findall(html):
        q_fields.setdefault(str(int(index)), [])
        if name not in q_fields[str(int(index))]:
            q_fields[str(int(index))].append(name)

    p_fields: dict[str, list[str]] = {}
    for index, name in P_FIELD.findall(html):
        p_fields.setdefault(str(int(index)), [])
        if name not in p_fields[str(int(index))]:
            p_fields[str(int(index))].append(name)

    lengths: Counter[int] = Counter()
    samples: list[list[int]] = []
    for raw in STATUS_ARRAY.findall(html):
        numbers = [int(part) for part in raw.replace(" ", "").split(",") if part != ""]
        if not numbers:
            continue
        lengths[len(numbers)] += 1
        if len(samples) < 5 and numbers not in samples:
            samples.append(numbers)

    return {
        "q_fields": {key: q_fields[key] for key in sorted(q_fields, key=int)},
        "p_fields": {key: p_fields[key] for key in sorted(p_fields, key=int)},
        "status_lengths": {str(length): count for length, count in lengths.most_common()},
        "status_samples": samples,
    }


def _slug(text: str, fallback: str = "device") -> str:
    """把型号 / 别名变成安全文件名."""
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "_", text or "").strip("_")
    return cleaned[:40] or fallback


def build_draft(device: dict, analysis: dict) -> dict:
    """生成草稿档案（字段留空，写数组长度先定下来）."""
    lengths = [int(key) for key in analysis["status_lengths"]]
    write_length = max(lengths) if lengths else 0
    inferred = False
    if write_length == 0 and analysis["q_fields"]:
        # 页面里没有写死的 Status 数组时，用最大 qN 下标 + 1 兜底
        write_length = max(int(key) for key in analysis["q_fields"]) + 1
        inferred = True
    device_type = device.get("type") or "未知品类"
    series = device.get("series") or ""
    draft = {
        "id": f"draft_{_slug(series or device.get('model') or device_type)}",
        "name": f"{device_type}（草稿）",
        "_draft": True,
        "types": [device_type] if device_type and device_type != "未知品类" else [],
        "series": [series] if series else [],
        "write_map": [None] * write_length,
        "fields": [],
        "note": (
            "由 tools/extract_profiles.py 生成：write_map 长度已确定"
            + ("（由 qN 字段推断）" if inferred else "")
            + "，每一位的含义需要按控制页 qN_xxx 与实机回读确认后再补字段。"
        ),
        "debug": {
            "device_id": device.get("device_id", ""),
            "product_id": device.get("product_id", ""),
            "model": device.get("model", ""),
            "status_lengths": analysis["status_lengths"],
            "status_samples": analysis["status_samples"],
            "q_fields": analysis["q_fields"],
            "p_fields": analysis["p_fields"],
        },
    }
    return draft


# ---------------------------------------------------------------- CLI


def main() -> int:
    parser = argparse.ArgumentParser(description="万和云端控制页 -> 设备档案草稿（只读）")
    parser.add_argument("--mobile", default=os.environ.get("VANWARD_MOBILE", ""))
    parser.add_argument("--password", default=os.environ.get("VANWARD_PASSWORD", ""))
    parser.add_argument("--device", default="", help="按设备号 / 别名 / 品类过滤")
    parser.add_argument("--product", default="", help="直接指定 ProductId（跳过设备列表）")
    parser.add_argument("--html", default="", help="离线解析本地控制页")
    parser.add_argument("--type", default="", help="离线解析时的品类名")
    parser.add_argument("--series", default="", help="离线解析时的系列")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--write", action="store_true", help="保存 HTML 与草稿 JSON")
    parser.add_argument("--list", action="store_true", help="只列设备")
    args = parser.parse_args()

    out_dir = Path(args.out)

    # 离线模式：只解析本地 HTML
    if args.html:
        html = Path(args.html).read_text(encoding="utf-8", errors="ignore")
        analysis = analyze(html)
        draft = build_draft(
            {"type": args.type, "series": args.series, "model": Path(args.html).stem},
            analysis,
        )
        print(json.dumps(draft, ensure_ascii=False, indent=2))
        if args.write:
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"{draft['id']}.json"
            path.write_text(json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n已写入 {path}", file=sys.stderr)
        return 0

    if not args.mobile or not args.password:
        parser.error("需要 --mobile / --password，或设置 VANWARD_MOBILE / VANWARD_PASSWORD")

    uuid, token = login(args.mobile, args.password)
    print(f"登录成功：uuid={uuid[:6]}…", file=sys.stderr)

    devices = fetch_devices(uuid, token)
    if args.list:
        if not devices:
            print("没有从 getUserBindDevices 解析到设备；可改用 --product 直接指定 ProductId")
            return 1
        for item in devices:
            print(
                f"{item['device_id']:<20} {item['type'] or '-':<8} "
                f"series={item['series'] or '-':<8} model={item['model'] or '-':<20} "
                f"productId={item['product_id'] or '-'}"
            )
        return 0

    if args.product:
        targets = [
            {
                "device_id": "",
                "alias": "",
                "type": args.type,
                "model": "",
                "series": args.series,
                "product_id": args.product,
            }
        ]
    else:
        keyword = args.device
        targets = [
            item
            for item in devices
            if not keyword
            or keyword in item["device_id"]
            or keyword in item["alias"]
            or keyword in item["type"]
        ]
    if not targets:
        print("没有匹配的设备；先跑 --list 看看设备号 / 品类", file=sys.stderr)
        return 1

    for item in targets:
        if not item.get("product_id"):
            print(f"跳过 {item.get('alias') or item.get('device_id')}：没有 ProductId", file=sys.stderr)
            continue
        label = item.get("alias") or item.get("type") or item["product_id"]
        print(f"\n=== {label}（productId={item['product_id']}）", file=sys.stderr)
        html = fetch_ctrl_page(uuid, token, item["product_id"])
        analysis = analyze(html)
        draft = build_draft(item, analysis)
        print(json.dumps(draft, ensure_ascii=False, indent=2))

        if args.write:
            out_dir.mkdir(parents=True, exist_ok=True)
            html_path = out_dir / f"{draft['id']}.html"
            html_path.write_text(html, encoding="utf-8")
            json_path = out_dir / f"{draft['id']}.json"
            json_path.write_text(
                json.dumps(draft, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"已写入 {json_path}（原始页 {html_path.name}）", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
