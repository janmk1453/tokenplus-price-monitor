#!/usr/bin/env python3
"""TokenPlus 模型价格监控：抓取页面内嵌数据，对比供应商、基础价与折扣。

只使用 Python 标准库，无需安装依赖。
用法：
    python3 monitor.py                 # 正常抓取并对比
    python3 monitor.py --test-notify   # 只发送一条测试通知
    python3 monitor.py --dry-run       # 只打印变化，不发送通知、不写状态
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html as html_lib
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 "
    "TokenPlusPriceMonitor/1.0"
)
CN_TZ = timezone(timedelta(hours=8))
HEARTBEAT_DAYS = 7

PRICE_FIELD_LABELS = {
    "input_price": "非缓存输入",
    "cache_price": "缓存命中",
    "output_price": "输出",
}
USAGE_LABELS = {
    "prompt_cache_miss_tokens": "非缓存输入",
    "prompt_cache_hit_tokens": "缓存命中",
    "completion_tokens": "输出",
}


class MonitorError(Exception):
    pass


# --------------------------------------------------------------------------
# 基础格式化
# --------------------------------------------------------------------------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_cn_text() -> str:
    return now_utc().astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")


def norm_decimal(value) -> str | None:
    """把价格/比例归一化成十进制字符串，避免 1 与 1.0、0.30 与 0.3 误报。"""
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("¥", "").replace("￥", "")
    if text in ("", "—", "-", "null", "None"):
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return text
    if not dec.is_finite():
        return text
    return format(dec.normalize(), "f")


def parse_money_label(label) -> str | None:
    """从 '¥0.68' 这类展示文本中提取数字。"""
    if label is None:
        return None
    text = str(label).strip()
    if text in ("", "—", "-"):
        return None
    match = re.search(r"-?[0-9][0-9,]*(?:\.[0-9]+)?", text)
    if not match:
        return None
    return norm_decimal(match.group(0))


def fmt_money(value) -> str:
    if value is None:
        return "—"
    return f"¥{value}"


def fmt_ratio(value) -> str:
    if value is None:
        return "—"
    return f"{value}%"


def base_field_label(key: str) -> str:
    head, _, suffix = key.partition("#")
    label = PRICE_FIELD_LABELS.get(head, head)
    if suffix:
        label += f"（档位{suffix}）"
    return label


def usage_label(key: str) -> str:
    return USAGE_LABELS.get(key, key)


# --------------------------------------------------------------------------
# 抓取与解析
# --------------------------------------------------------------------------


def fetch_html(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def extract_next_data(page: str) -> str:
    """解码 Next.js App Router 的 self.__next_f 流式数据。"""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', page)
    if not chunks:
        raise MonitorError("页面中未找到 __next_f 数据，可能页面结构已变化")
    parts = []
    for chunk in chunks:
        try:
            parts.append(json.loads(chunk))
        except json.JSONDecodeError as exc:
            raise MonitorError(f"__next_f 数据解码失败: {exc}") from exc
    return "".join(parts)


def extract_suppliers(decoded: str) -> list[dict]:
    """在解码后的文本中提取 suppliers 数组。"""
    decoder = json.JSONDecoder()
    best: list[dict] = []
    cursor = 0
    marker = '"suppliers":['
    while True:
        index = decoded.find(marker, cursor)
        if index == -1:
            break
        start = index + len('"suppliers":')
        try:
            value, end = decoder.raw_decode(decoded, start)
        except json.JSONDecodeError:
            cursor = index + 1
            continue
        if (
            isinstance(value, list)
            and value
            and all(isinstance(item, dict) and "providerSlug" in item for item in value)
            and len(value) > len(best)
        ):
            best = value
        cursor = end
    if not best:
        raise MonitorError("页面中未解析到供应商列表，可能页面结构已变化")
    return best


def extract_page_title(page: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if not match:
        return ""
    return html_lib.unescape(re.sub(r"\s+", " ", match.group(1))).strip()


USAGE_KEY_TO_PRICE_FIELD = {
    "prompt_cache_miss_tokens": "input_price",
    "prompt_cache_hit_tokens": "cache_price",
    "completion_tokens": "output_price",
}


def _usage_to_field_map(supplier: dict) -> dict[str, str]:
    """从比价字段中提取 usage_key 到 price_field 的映射（只用键名，不用价格）。"""
    mapping: dict[str, str] = {}
    comparison = supplier.get("priceComparison")
    if isinstance(comparison, dict):
        for group_name in ("provider_official", "model_original"):
            group = comparison.get(group_name)
            if not isinstance(group, dict):
                continue
            items = group.get("items")
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                usage_key = item.get("usage_key")
                price_field = item.get("price_field")
                if usage_key and price_field:
                    mapping.setdefault(usage_key, price_field)
    for usage_key, price_field in USAGE_KEY_TO_PRICE_FIELD.items():
        mapping.setdefault(usage_key, price_field)
    return mapping


def _cells_to_prices(cells: dict[str, dict], field_map: dict[str, str]) -> dict[str, dict]:
    """把展示单元格转换为带原价/实付价/实付比例的精确价格结构。"""
    base: dict[str, dict] = {}
    for usage_key, price in cells.items():
        field = field_map.get(usage_key, usage_key)
        actual = price.get("actual")
        reference = price.get("sales")
        if reference is None:
            reference = actual
        ratio = None
        if actual is not None and reference not in (None, "0"):
            ratio = norm_decimal(
                (Decimal(actual) / Decimal(reference)) * Decimal("100")
            )
        base[field] = {
            "actual": actual,
            "reference": reference,
            "ratio": ratio,
        }
    return base


def _tiers_to_base(tiers: list, field_map: dict[str, str]) -> dict[str, dict]:
    converted: list[dict[str, dict]] = []
    for tier in tiers:
        if not isinstance(tier, dict):
            continue
        cell_list = tier.get("cells")
        if not isinstance(cell_list, list):
            continue
        cells: dict[str, dict] = {}
        for cell in cell_list:
            if not isinstance(cell, dict):
                continue
            usage_key = cell.get("usageKey")
            if not usage_key:
                continue
            price = cell.get("price")
            if not isinstance(price, dict):
                price = {}
            cells[usage_key] = {
                "actual": parse_money_label(price.get("actualAmountLabel")),
                "sales": parse_money_label(price.get("salesAmountLabel")),
            }
        if cells:
            converted.append(_cells_to_prices(cells, field_map))

    base: dict[str, dict] = {}
    if len(converted) == 1:
        return converted[0]
    for index, prices in enumerate(converted):
        for field, price in prices.items():
            base[f"{field}#{index + 1}"] = price
    return base


def extract_base_prices(supplier: dict) -> dict[str, dict]:
    """提取基础价（不受当前时段切换影响）。

    优先从 pricingPresentation.timePeriods 中 key 为空的“基础价”读取，
    无分时数据时读取 pricingPresentation.tiers。
    """
    presentation = supplier.get("pricingPresentation")
    if not isinstance(presentation, dict):
        presentation = {}
    field_map = _usage_to_field_map(supplier)

    display_periods = presentation.get("timePeriods")
    base_tiers = None
    if isinstance(display_periods, list):
        for period in display_periods:
            if not isinstance(period, dict):
                continue
            if period.get("key"):
                continue
            tiers = period.get("tiers")
            if isinstance(tiers, list) and tiers:
                base_tiers = tiers
                break

    has_time_periods = bool(presentation.get("hasTimePeriods"))
    if base_tiers is None and not has_time_periods:
        tiers = presentation.get("tiers")
        if isinstance(tiers, list):
            base_tiers = tiers

    if base_tiers:
        base = _tiers_to_base(base_tiers, field_map)
        if base:
            return base

    raise MonitorError(f"供应商 {supplier.get('name', '?')} 缺少基础价格数据")


def extract_model_ref(supplier: dict) -> dict[str, str | None]:
    """从基础价的原价字段提取模型参考价（不读取随时段变化的数据）。"""
    base = extract_base_prices(supplier)
    refs: dict[str, str | None] = {}
    for key, price in base.items():
        field = key.split("#", 1)[0]
        if field not in refs:
            refs[field] = price.get("reference")
    return refs


def extract_periods(supplier: dict) -> dict:
    """提取非基础时段的展示价（如高峰），按“时段名 -> 档位 -> usage_key”保存。

    这里不保存时段起止时间，避免时间表变化引发提醒；也跳过时段切换。
    """
    presentation = supplier.get("pricingPresentation")
    if not isinstance(presentation, dict):
        presentation = {}
    periods: dict[str, dict] = {}

    # 用时段名称（如“高峰”）作为稳定键；时段起止时间变化不算价格变化
    period_names: dict[str, str] = {}
    schedule = presentation.get("periodSchedule")
    if not isinstance(schedule, dict):
        schedule = {}
    schedule_periods = schedule.get("time_periods")
    if not isinstance(schedule_periods, list):
        schedule_periods = []
    for item in schedule_periods:
        if (
            isinstance(item, dict)
            and item.get("period_key")
            and item.get("period_name")
        ):
            period_names[item["period_key"]] = item["period_name"]

    display_periods = presentation.get("timePeriods")
    if not isinstance(display_periods, list):
        display_periods = []
    for period in display_periods:
        if not isinstance(period, dict):
            continue
        period_key = period.get("key") or ""
        if not period_key:
            # key 为空是“基础价”，已用精确数值保存
            continue
        label = period_names.get(period_key) or period.get("label") or period_key
        label = re.split(r"\s+|(?=周[一二三四五六日])|(?=\d{1,2}:\d{2})", label)[0].strip() or period_key
        tiers = period.get("tiers")
        if not isinstance(tiers, list):
            tiers = []
        for tier_index, tier in enumerate(tiers):
            if not isinstance(tier, dict):
                continue
            tier_name = tier.get("name") or f"档位{tier_index + 1}"
            bucket = periods.setdefault(label, {})
            if tier_name in bucket:
                tier_name = f"{tier_name}#{tier_index + 1}"
            cells: dict[str, dict] = {}
            cell_list = tier.get("cells")
            if not isinstance(cell_list, list):
                cell_list = []
            for cell in cell_list:
                if not isinstance(cell, dict):
                    continue
                key = cell.get("usageKey")
                if not key:
                    continue
                price = cell.get("price") or {}
                cells[key] = {
                    "actual": parse_money_label(price.get("actualAmountLabel")),
                    "sales": parse_money_label(price.get("salesAmountLabel")),
                }
            if cells:
                bucket[tier_name] = cells
    return periods


def make_snapshot(page: str) -> dict:
    decoded = extract_next_data(page)
    suppliers = extract_suppliers(decoded)

    supplier_map: dict[str, dict] = {}
    for supplier in suppliers:
        slug = supplier.get("providerSlug") or supplier.get("id")
        if not slug:
            raise MonitorError("供应商缺少 providerSlug")
        if slug in supplier_map:
            # 同一 slug 多次出现时保留首个，避免异常数据覆盖
            continue
        supplier_map[slug] = {
            "name": supplier.get("name") or slug,
            "base": extract_base_prices(supplier),
            "periods": extract_periods(supplier),
        }

    refs_list = [extract_model_ref(supplier) for supplier in suppliers]
    model_ref: dict[str, str | None] = {}
    if refs_list and all(refs == refs_list[0] for refs in refs_list) and any(
        value is not None for value in refs_list[0].values()
    ):
        model_ref = refs_list[0]

    return {"model_ref": model_ref, "suppliers": supplier_map}


# --------------------------------------------------------------------------
# 差异对比
# --------------------------------------------------------------------------


def fmt_change(old_value, new_value, formatter=fmt_money) -> str:
    """Markdown 高亮调价后的新值。"""
    return f"{formatter(old_value)} → **{formatter(new_value)}**"


def format_price_change(label: str, old: dict, new: dict) -> str | None:
    parts: list[str] = []
    if old.get("actual") != new.get("actual"):
        parts.append(fmt_change(old.get("actual"), new.get("actual")))
    if old.get("reference") != new.get("reference"):
        parts.append("原价 " + fmt_change(old.get("reference"), new.get("reference")))
    if old.get("ratio") != new.get("ratio"):
        parts.append(
            "实付比例 " + fmt_change(old.get("ratio"), new.get("ratio"), fmt_ratio)
        )
    if not parts:
        return None
    return f"{label}：" + "；".join(parts)


def format_price_detail(price: dict) -> str:
    parts = [f"**{fmt_money(price.get('actual'))}**"]
    if price.get("ratio") not in (None, "100"):
        parts.append(f"实付比例 {fmt_ratio(price.get('ratio'))}")
    if price.get("reference") not in (None, price.get("actual")):
        parts.append(f"原价 {fmt_money(price.get('reference'))}")
    return "，".join(parts)


def summarize_base(base: dict) -> str:
    order = ["input_price", "cache_price", "output_price"]
    keys = sorted(
        base,
        key=lambda key: (
            order.index(key.split("#", 1)[0]) if key.split("#", 1)[0] in order else 99,
            key,
        ),
    )
    if not keys:
        return "无价格数据"
    parts = [
        f"{base_field_label(key)} {fmt_money(base[key].get('actual'))}" for key in keys
    ]
    ratios = {
        base[key].get("ratio")
        for key in keys
        if base[key].get("ratio") not in (None, "100")
    }
    if len(ratios) == 1:
        parts.append(f"实付比例 {fmt_ratio(next(iter(ratios)))}")
    return "，".join(parts)


def summarize_period(tiers: dict) -> str:
    parts: list[str] = []
    for tier_name, cells in tiers.items():
        prefix = "" if len(tiers) == 1 else f"{tier_name} "
        for usage_key, price in cells.items():
            parts.append(
                f"{prefix}{usage_label(usage_key)} {fmt_money(price.get('actual'))}"
            )
    return "，".join(parts) if parts else "无价格数据"


def diff_snapshots(old: dict, new: dict) -> list[str]:
    lines: list[str] = []

    old_ref = old.get("model_ref") or {}
    new_ref = new.get("model_ref") or {}
    for key in sorted(set(old_ref) | set(new_ref)):
        label = base_field_label(key)
        if key not in old_ref:
            lines.append(
                f"**原厂参考价** · 新增 {label}：**{fmt_money(new_ref[key])}**"
            )
        elif key not in new_ref:
            lines.append(
                f"**原厂参考价** · 移除 {label}（原 {fmt_money(old_ref[key])}）"
            )
        elif old_ref[key] != new_ref[key]:
            lines.append(
                f"**原厂参考价** · {label}："
                + fmt_change(old_ref[key], new_ref[key])
            )

    old_suppliers = old.get("suppliers") or {}
    new_suppliers = new.get("suppliers") or {}

    for slug in sorted(set(new_suppliers) - set(old_suppliers)):
        supplier = new_suppliers[slug]
        lines.append(
            f"**新增供应商**：{supplier.get('name') or slug}"
            f"（{summarize_base(supplier.get('base') or {})}）"
        )
    for slug in sorted(set(old_suppliers) - set(new_suppliers)):
        supplier = old_suppliers[slug]
        lines.append(f"**下架供应商**：{supplier.get('name') or slug}")

    for slug in sorted(set(old_suppliers) & set(new_suppliers)):
        old_supplier = old_suppliers[slug]
        new_supplier = new_suppliers[slug]
        name = new_supplier.get("name") or old_supplier.get("name") or slug

        old_base = old_supplier.get("base") or {}
        new_base = new_supplier.get("base") or {}
        for key in sorted(set(old_base) | set(new_base)):
            label = base_field_label(key)
            if key not in old_base:
                lines.append(
                    f"**{name}** · 新增价格项 {label}：{format_price_detail(new_base[key])}"
                )
            elif key not in new_base:
                lines.append(
                    f"**{name}** · 移除价格项 {label}（原 {format_price_detail(old_base[key])}）"
                )
            else:
                line = format_price_change(label, old_base[key], new_base[key])
                if line:
                    lines.append(f"**{name}** · {line}")

        old_periods = old_supplier.get("periods") or {}
        new_periods = new_supplier.get("periods") or {}
        for period_label in sorted(set(old_periods) | set(new_periods)):
            if period_label not in old_periods:
                lines.append(
                    f"**{name}** · 新增时段价「{period_label}」："
                    f"{summarize_period(new_periods[period_label])}"
                )
                continue
            if period_label not in new_periods:
                lines.append(f"**{name}** · 移除时段价「{period_label}」")
                continue

            old_tiers = old_periods[period_label]
            new_tiers = new_periods[period_label]
            for tier_name in sorted(set(old_tiers) | set(new_tiers)):
                if tier_name not in old_tiers:
                    lines.append(
                        f"**{name}** · {period_label} · 新增档位 {tier_name}："
                        f"{summarize_period({tier_name: new_tiers[tier_name]})}"
                    )
                    continue
                if tier_name not in new_tiers:
                    lines.append(f"**{name}** · {period_label} · 移除档位 {tier_name}")
                    continue

                old_cells = old_tiers[tier_name]
                new_cells = new_tiers[tier_name]
                for usage_key in sorted(set(old_cells) | set(new_cells)):
                    label = usage_label(usage_key)
                    if usage_key not in old_cells:
                        lines.append(
                            f"**{name}** · {period_label} · 新增 {label}："
                            f"{fmt_money(new_cells[usage_key].get('actual'))}"
                        )
                    elif usage_key not in new_cells:
                        lines.append(f"**{name}** · {period_label} · 移除 {label}")
                    else:
                        old_price = old_cells[usage_key]
                        new_price = new_cells[usage_key]
                        parts: list[str] = []
                        if old_price.get("actual") != new_price.get("actual"):
                            parts.append(
                                fmt_change(
                                    old_price.get("actual"), new_price.get("actual")
                                )
                            )
                        if old_price.get("sales") != new_price.get("sales"):
                            parts.append(
                                "原价 "
                                + fmt_change(
                                    old_price.get("sales"), new_price.get("sales")
                                )
                            )
                        if parts:
                            lines.append(
                                f"**{name}** · {period_label} · {label}："
                                + "；".join(parts)
                            )

    return lines


# --------------------------------------------------------------------------
# 通知渠道
# --------------------------------------------------------------------------


def http_post(url: str, data: bytes, headers: dict | None = None, timeout: int = 20):
    request = urllib.request.Request(url, data=data, method="POST")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
        return response.status, body


def split_text(text: str, limit_bytes: int = 1800) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = line if not current else f"{current}\n{line}"
        if len(candidate.encode("utf-8")) <= limit_bytes:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        # 单行超长时按字符切分
        while len(line.encode("utf-8")) > limit_bytes:
            cut = len(line)
            while cut > 1 and len(line[:cut].encode("utf-8")) > limit_bytes:
                cut -= 1
            chunks.append(line[:cut])
            line = line[cut:]
        current = line
    if current:
        chunks.append(current)
    return chunks or [""]


def markdown_to_plain(text: str) -> str:
    """给只支持纯文本的渠道使用：去掉常见的 Markdown 标记。"""
    result = text
    result = re.sub(r"^#{1,6}\s+", "", result, flags=re.M)
    result = re.sub(r"^>\s?", "", result, flags=re.M)
    result = re.sub(r"\*\*(.+?)\*\*", r"\1", result)
    result = re.sub(r"\[(.+?)\]\((https?://[^)\s]+)\)", r"\1（\2）", result)
    result = re.sub(r"`([^`]+)`", r"\1", result)
    return result


def send_wecom(title: str, text: str) -> None:
    webhook = os.environ.get("WECOM_WEBHOOK", "").strip()
    for chunk in split_text(text, 1800):
        body = json.dumps(
            {"msgtype": "markdown", "markdown": {"content": chunk}},
            ensure_ascii=False,
        ).encode("utf-8")
        status, response = http_post(
            webhook, body, {"Content-Type": "application/json; charset=utf-8"}
        )
        if status != 200:
            raise MonitorError(f"企业微信返回 HTTP {status}")
        parsed = json.loads(response)
        if parsed.get("errcode") not in (0, None):
            raise MonitorError(f"企业微信错误: {parsed.get('errcode')} {parsed.get('errmsg')}")


def send_feishu(title: str, text: str) -> None:
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    secret = os.environ.get("FEISHU_SECRET", "").strip()
    for chunk in split_text(markdown_to_plain(text), 3500):
        payload: dict = {"msg_type": "text", "content": {"text": chunk}}
        if secret:
            timestamp = str(int(time.time()))
            key = f"{timestamp}\n{secret}".encode("utf-8")
            sign = base64.b64encode(
                hmac.new(key, b"", hashlib.sha256).digest()
            ).decode("ascii")
            payload["timestamp"] = timestamp
            payload["sign"] = sign
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, response = http_post(
            webhook, body, {"Content-Type": "application/json; charset=utf-8"}
        )
        if status != 200:
            raise MonitorError(f"飞书返回 HTTP {status}")
        parsed = json.loads(response)
        code = parsed.get("code", parsed.get("StatusCode"))
        if code not in (0, None):
            raise MonitorError(f"飞书错误: {code} {parsed.get('msg')}")


def send_dingtalk(title: str, text: str) -> None:
    webhook = os.environ.get("DINGTALK_WEBHOOK", "").strip()
    secret = os.environ.get("DINGTALK_SECRET", "").strip()
    if secret:
        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
        sign = base64.b64encode(
            hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
        ).decode("ascii")
        sep = "&" if "?" in webhook else "?"
        webhook += sep + urllib.parse.urlencode(
            {"timestamp": timestamp, "sign": sign}
        )
    for chunk in split_text(text, 3500):
        body = json.dumps(
            {
                "msgtype": "markdown",
                "markdown": {"title": title[:64], "text": chunk},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        status, response = http_post(
            webhook, body, {"Content-Type": "application/json; charset=utf-8"}
        )
        if status != 200:
            raise MonitorError(f"钉钉返回 HTTP {status}")
        parsed = json.loads(response)
        if parsed.get("errcode") not in (0, None):
            raise MonitorError(f"钉钉错误: {parsed.get('errcode')} {parsed.get('errmsg')}")


def send_ntfy(title: str, text: str, click_url: str | None = None) -> None:
    topic = os.environ.get("NTFY_TOPIC", "").strip().strip("/")
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/")
    if not server.startswith(("http://", "https://")):
        server = "https://" + server
    url = f"{server}/"
    chunks = split_text(text, 3500)
    for index, chunk in enumerate(chunks):
        payload: dict = {
            "topic": topic,
            "message": chunk,
            "title": title if index == 0 else f"{title}（续）",
            "markdown": True,
            "priority": 3,
        }
        if click_url:
            payload["click"] = click_url
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, response = http_post(
            url, body, {"Content-Type": "application/json; charset=utf-8"}
        )
        if status // 100 != 2:
            raise MonitorError(f"ntfy 返回 HTTP {status}: {response[:200]}")


def send_email(title: str, text: str) -> None:
    host = os.environ.get("SMTP_HOST", "").strip()
    try:
        port = int(os.environ.get("SMTP_PORT", "465").strip() or "465")
    except ValueError as exc:
        raise MonitorError("SMTP_PORT 不是有效端口") from exc
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    recipients = [
        item.strip()
        for item in os.environ.get("MAIL_TO", "").replace(";", ",").split(",")
        if item.strip()
    ]
    if not recipients:
        raise MonitorError("MAIL_TO 未配置")

    message = EmailMessage()
    message["Subject"] = title
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(markdown_to_plain(text))

    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(message)


def send_github_issue(title: str, text: str) -> None:
    repo = os.environ.get("ISSUES_REPO", "").strip()
    token = os.environ.get("ISSUES_TOKEN", "").strip()
    url = f"https://api.github.com/repos/{repo}/issues"
    payload: dict = {"title": title, "body": text}
    assignee = os.environ.get("ISSUES_ASSIGNEE", "").strip()
    if assignee:
        payload["assignees"] = [assignee]
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": UA,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = response.status
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise MonitorError(f"GitHub Issue 返回 HTTP {exc.code}: {detail}") from exc
    if status != 201:
        raise MonitorError(f"GitHub Issue 返回 HTTP {status}: {body[:200]}")


def enabled_channels() -> list[tuple[str, callable]]:
    channels: list[tuple[str, callable]] = []
    env = os.environ
    if env.get("ISSUES_REPO", "").strip() and env.get("ISSUES_TOKEN", "").strip():
        channels.append(("GitHub Issue", send_github_issue))
    if env.get("WECOM_WEBHOOK", "").strip():
        channels.append(("企业微信", send_wecom))
    if env.get("FEISHU_WEBHOOK", "").strip():
        channels.append(("飞书", send_feishu))
    if env.get("DINGTALK_WEBHOOK", "").strip():
        channels.append(("钉钉", send_dingtalk))
    if env.get("NTFY_TOPIC", "").strip():
        channels.append(("ntfy", send_ntfy))
    if env.get("SMTP_HOST", "").strip() and env.get("MAIL_TO", "").strip():
        channels.append(("邮件", send_email))
    return channels


def notify(title: str, text: str, click_url: str | None = None) -> int:
    """向所有已配置渠道发送通知，返回成功渠道数。

    若配置了渠道但全部失败，抛出异常，让状态不写入、下一轮重试。
    """
    channels = enabled_channels()
    if not channels:
        print("[notify] 未配置任何通知渠道，消息未发送：")
        print(text)
        return 0

    success = 0
    failures: list[str] = []
    for name, sender in channels:
        try:
            if name == "ntfy":
                sender(title, text, click_url)
            else:
                sender(title, text)
            success += 1
            print(f"[notify] {name} 发送成功")
        except Exception as exc:  # 一个渠道失败不影响其他渠道
            failures.append(f"{name}: {exc}")
            print(f"[notify] {name} 发送失败: {exc}", file=sys.stderr)
    if success == 0:
        raise MonitorError("所有通知渠道均发送失败: " + " | ".join(failures))
    if failures:
        print("[notify] 部分渠道失败: " + " | ".join(failures), file=sys.stderr)
    return success


# --------------------------------------------------------------------------
# 消息构造
# --------------------------------------------------------------------------


def change_message(name: str, url: str, changes: list[str]) -> tuple[str, str]:
    title = f"价格变动｜{name}"
    lines = [
        "## 价格变动",
        "",
        f"**模型**：{name}  ",
        f"**时间**：{now_cn_text()}  ",
        f"**页面**：[打开模型页]({url})",
        "",
        "### 变动明细",
        "",
    ]
    lines.extend(f"- {change}" for change in changes)
    lines.extend(["", "> 已忽略峰谷时段切换与性能指标变化。"])
    return title, "\n".join(lines)


def error_message(name: str, url: str, error: str) -> tuple[str, str]:
    title = f"抓取异常｜{name}"
    safe_error = error.replace("`", "'")
    text = "\n".join(
        [
            "## 抓取异常",
            "",
            f"**模型**：{name}  ",
            f"**时间**：{now_cn_text()}  ",
            f"**页面**：[打开模型页]({url})",
            "",
            f"**原因**：`{safe_error}`",
            "",
            "> 已保留上一次成功快照；恢复后会再次通知。",
        ]
    )
    return title, text


def recovery_message(name: str, url: str) -> tuple[str, str]:
    title = f"监控已恢复｜{name}"
    text = "\n".join(
        [
            "## 监控已恢复",
            "",
            f"**模型**：{name}  ",
            f"**时间**：{now_cn_text()}  ",
            f"**页面**：[打开模型页]({url})",
            "",
            "抓取与解析已恢复正常，期间若有价格变动会在本条之后发送。",
        ]
    )
    return title, text


def aggregate_error_message(items: list[tuple[str, str, str]]) -> tuple[str, str]:
    """多个目标同时抓取异常时合为一条通知。items: (name, url, error)。"""
    title = f"抓取异常（{len(items)} 个目标）"
    lines = [
        "## 抓取异常",
        "",
        f"**时间**：{now_cn_text()}  ",
        f"**影响目标**：{len(items)} 个",
        "",
        "### 目标与原因",
        "",
    ]
    for name, url, error in items:
        safe_error = error.replace("`", "'")
        lines.append(f"- **{name}** · [打开模型页]({url}) · 原因：`{safe_error}`")
    lines.extend(
        [
            "",
            "> 已保留各目标上一次成功快照；恢复后会再通知相同目标。",
            "",
            "> 相同错误不会重复提醒。",
        ]
    )
    return title, "\n".join(lines)


def aggregate_recovery_message(items: list[tuple[str, str]]) -> tuple[str, str]:
    """多个目标同时恢复时合为一条通知。items: (name, url)。"""
    title = f"监控已恢复（{len(items)} 个目标）"
    lines = [
        "## 监控已恢复",
        "",
        f"**时间**：{now_cn_text()}  ",
        f"**恢复目标**：{len(items)} 个",
        "",
    ]
    for name, url in items:
        lines.append(f"- **{name}** · [打开模型页]({url})")
    lines.extend(
        [
            "",
            "> 抓取与解析已恢复正常；本轮及后续运行会继续对比价格。",
        ]
    )
    return title, "\n".join(lines)


def test_message(config: dict) -> tuple[str, str]:
    """构造与真实变动通知同格式的测试消息。"""
    targets = config.get("targets") or []
    target = targets[0] if targets else {}
    name = str(target.get("name") or target.get("id") or "示例模型")
    url = str(target.get("url") or "")
    demo_changes = [
        "**新增供应商**：示例供应商A（测试）（非缓存输入 ¥0.3，缓存命中 ¥0.006，输出 ¥1.2，实付比例 30%）",
        "**下架供应商**：示例供应商B（测试）",
        "**百度千帆** · 缓存命中：¥0.0068 → **¥0.006**；实付比例 34% → **30%**",
        "**百度千帆** · 非缓存输入：¥0.34 → **¥0.3**；实付比例 34% → **30%**",
        "**百度千帆** · 输出：¥1.36 → **¥1.2**；实付比例 34% → **30%**",
        "**硅基流动** · 高峰 · 非缓存输入：¥2 → **¥1.8**",
    ]
    title = f"测试通知｜{name}"
    lines = [
        "## 价格变动（测试）",
        "",
        f"**模型**：{name}  ",
        f"**时间**：{now_cn_text()}  ",
        f"**页面**：[打开模型页]({url})",
        "",
        "### 变动明细",
        "",
    ]
    lines.extend(f"- {change}" for change in demo_changes)
    lines.extend(
        [
            "",
            "> 已忽略峰谷时段切换与性能指标变化。",
            "",
            "> 本条为格式测试，未发生真实价格变动；真实消息标题不含“测试”。",
        ]
    )
    return title, "\n".join(lines)


# --------------------------------------------------------------------------
# 状态与主流程
# --------------------------------------------------------------------------


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_state(state: dict) -> None:
    temp_path = STATE_PATH.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, STATE_PATH)


def parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def run(dry_run: bool = False) -> int:
    config = load_json(CONFIG_PATH)
    targets = config.get("targets") or []
    if not targets:
        raise MonitorError("config.json 中没有配置任何 targets")

    state = load_json(STATE_PATH)
    if not isinstance(state, dict):
        state = {}
    state.setdefault("version", 1)
    state.setdefault("targets", {})
    original_state_text = json.dumps(state, ensure_ascii=False, sort_keys=True)
    new_state = json.loads(original_state_text)

    pending: list[tuple[str, str, str | None]] = []  # title, text, click_url
    error_events: list[tuple[str, str, str]] = []  # name, url, error
    recovery_events: list[tuple[str, str]] = []  # name, url

    try:
        error_threshold = max(1, int(config.get("error_notify_threshold", 3)))
    except (TypeError, ValueError):
        error_threshold = 3

    for target in targets:
        target_id = str(target.get("id") or "").strip()
        url = str(target.get("url") or "").strip()
        name = str(target.get("name") or target_id).strip()
        if not target_id or not url:
            print(f"[config] 跳过无效目标: {target}", file=sys.stderr)
            continue
        adapter = str(target.get("adapter") or "tokenplus").strip()
        if adapter != "tokenplus":
            print(
                f"[{target_id}] 不支持的 adapter: {adapter}，已跳过",
                file=sys.stderr,
            )
            continue

        previous = (new_state.get("targets") or {}).get(target_id)

        try:
            page = fetch_html(url)
            snapshot = make_snapshot(page)
            page_title = extract_page_title(page)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            print(f"[{target_id}] 抓取/解析失败: {error}", file=sys.stderr)
            if previous is None:
                updated = {"model_ref": {}, "suppliers": {}}
                previous_count = 0
            else:
                updated = dict(previous)
                if previous.get("_error") and "_error_count" not in previous:
                    # 兼容旧状态：已经通知过，视为已达到阈值
                    previous_count = error_threshold
                else:
                    try:
                        previous_count = int(previous.get("_error_count") or 0)
                    except (TypeError, ValueError):
                        previous_count = 0
            count = min(previous_count + 1, error_threshold)
            updated["_error"] = error
            updated["_error_count"] = count
            new_state["targets"][target_id] = updated
            if previous_count < error_threshold <= count:
                error_events.append((name, url, error))
            elif count >= error_threshold:
                print(f"[{target_id}] 本次故障已通知过，不重复提醒（第 {count} 次）")
            else:
                print(
                    f"[{target_id}] 连续失败 {count} 次，未达 {error_threshold} 次阈值，暂不通知"
                )
            continue

        if previous is None:
            new_state["targets"][target_id] = snapshot
            print(f"[{target_id}] 首次抓取，建立基线（{len(snapshot['suppliers'])} 个供应商）")
            continue

        had_error = bool(previous.get("_error"))
        if had_error:
            if "_error_count" not in previous:
                # 兼容旧状态：旧版一旦报错就通知过
                had_alerted_error = True
            else:
                try:
                    had_alerted_error = (
                        int(previous.get("_error_count") or 0) >= error_threshold
                    )
                except (TypeError, ValueError):
                    had_alerted_error = False
        else:
            had_alerted_error = False
        old_clean = {
            key: previous.get(key, {})
            for key in ("model_ref", "suppliers")
        }

        # 之前只有错误、没有任何成功快照：把本次当作基线，不报警
        if not old_clean.get("suppliers"):
            new_state["targets"][target_id] = snapshot
            print(f"[{target_id}] 建立基线（{len(snapshot['suppliers'])} 个供应商）")
            continue

        changes = diff_snapshots(old_clean, snapshot)
        new_state["targets"][target_id] = snapshot

        if had_error and had_alerted_error:
            recovery_events.append((name, url))
        elif had_error:
            print(f"[{target_id}] 偶发失败已恢复（未达通知阈值），不发送恢复提醒")

        if changes:
            print(f"[{target_id}] 发现 {len(changes)} 条变动：{page_title}")
            for change in changes:
                print(f"  - {change}")
            pending.append((*change_message(name, url, changes), url))
        else:
            print(
                f"[{target_id}] 无变动（{len(snapshot['suppliers'])} 个供应商，"
                f"数据时间 {now_cn_text()}）"
            )

    # 多个目标同时异常 / 恢复时合并成一条消息，避免一次发多条
    if recovery_events:
        if len(recovery_events) == 1:
            title, text = recovery_message(*recovery_events[0])
            pending.append((title, text, recovery_events[0][1]))
        else:
            title, text = aggregate_recovery_message(recovery_events)
            pending.append((title, text, None))

    if error_events:
        if len(error_events) == 1:
            title, text = error_message(*error_events[0])
            pending.append((title, text, error_events[0][1]))
        else:
            title, text = aggregate_error_message(error_events)
            pending.append((title, text, None))

    # 心跳：定期更新状态，避免公开仓库 60 天无提交被停用定时任务
    current_time = now_utc()
    heartbeat = parse_iso(new_state.get("heartbeat"))
    if heartbeat is None or current_time - heartbeat >= timedelta(days=HEARTBEAT_DAYS):
        new_state["heartbeat"] = current_time.isoformat(timespec="seconds")

    state_changed = (
        json.dumps(new_state, ensure_ascii=False, sort_keys=True) != original_state_text
    )

    for title, text, click_url in pending:
        if dry_run:
            print("\n----- DRY RUN 消息 -----")
            print(f"标题: {title}")
            print(text)
            continue
        notify(title, text, click_url)

    if state_changed and not dry_run:
        write_state(new_state)
        print(f"state.json 已更新（{len(new_state['targets'])} 个目标）")
    elif not state_changed:
        print("state.json 无变化")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TokenPlus 模型价格监控")
    parser.add_argument(
        "--test-notify", action="store_true", help="发送一条测试通知，不读取或修改状态"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印本次会发送的通知，不发送也不写状态"
    )
    args = parser.parse_args()

    if args.test_notify:
        config = load_json(CONFIG_PATH)
        title, text = test_message(config)
        if not enabled_channels():
            print("未配置任何通知渠道，请先在仓库 Secrets 中配置", file=sys.stderr)
            return 1
        notify(title, text)
        print("测试通知已发送")
        return 0

    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except MonitorError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
