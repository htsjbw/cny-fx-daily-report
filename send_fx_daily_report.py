"""Daily CNY central parity FX report fetcher, validator, formatter, and dispatcher."""

from __future__ import annotations

import argparse
import base64
import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from email import message_from_bytes
from email.header import decode_header, make_header
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid
import imaplib
import json
import os
from pathlib import Path
import re
import smtplib
import subprocess
import sys
import time
from typing import Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Comment
import chinese_calendar
import requests

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_SENDER_NAME = "CNY FX Daily Report"
DRY_RUN_PLACEHOLDER_RECIPIENT = "recipient@example.com"
SUBJECT_PREFIX = "澳元、日元、美元、加元兑人民币｜"
LEGACY_SUBJECT_PREFIX = "澳元兑人民币｜"

CHINAMONEY_PAGE_URL = "https://www.chinamoney.com.cn/chinese/bkccpr/"
CHINAMONEY_JSON_URL = "https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/fx/ccpr.json"
CHINAMONEY_HIS_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew"
PBC_INDEX_URL = "https://www.pbc.gov.cn/zhengcehuobisi/125207/125217/125925/index.html"
SAFE_QUERY_URL = "https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

ORDERED_CODES = ("AUD", "JPY", "USD", "CAD")
IMAP_MONTHS = (
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


@dataclass(frozen=True)
class FXQuote:
    quote_date: date
    source_id: str  # "chinamoney" | "pbc" | "safe"
    source_label: str
    source_url: str
    rates_per_unit: dict[str, Decimal]  # AUD, JPY, USD, CAD -> CNY per 1 foreign unit

    def formatted_rates_per_unit(self) -> dict[str, str]:
        return {
            "AUD": format(self.rates_per_unit["AUD"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), ".4f"),
            "JPY": format(self.rates_per_unit["JPY"].quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), ".6f"),
            "USD": format(self.rates_per_unit["USD"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), ".4f"),
            "CAD": format(self.rates_per_unit["CAD"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), ".4f"),
        }


def compute_three_month_start(report_date: date) -> date:
    year, month_index = divmod(report_date.year * 12 + report_date.month - 4, 12)
    month = month_index + 1
    return date(year, month, min(report_date.day, calendar.monthrange(year, month)[1]))


def safe_range_url(report_date: date) -> str:
    start_date = compute_three_month_start(report_date)
    return f"{SAFE_QUERY_URL}?startDate={start_date.isoformat()}&endDate={report_date.isoformat()}"


def is_fx_market_closed(day: date) -> bool:
    """Return True if the CFETS interbank FX market is closed on `day`.

    CFETS interbank FX market is closed on every Saturday and Sunday
    (including statutory make-up workdays) as well as Chinese public holidays.
    """
    if day.weekday() >= 5:
        return True
    try:
        return bool(chinese_calendar.is_holiday(day))
    except NotImplementedError:
        return False


def _validate_rates(rates: dict[str, Decimal]) -> dict[str, Decimal]:
    if set(rates.keys()) != set(ORDERED_CODES):
        raise ValueError(f"Missing currencies: expected {ORDERED_CODES}, got {sorted(rates.keys())}")
    for code, val in rates.items():
        if not val.is_finite() or val <= 0:
            raise ValueError(f"Invalid rate for {code}: {val}")
    return rates


def fetch_chinamoney(report_date: date, timeout: int = 15) -> Optional[FXQuote]:
    # Try latest ccpr.json first
    try:
        resp = requests.get(
            CHINAMONEY_JSON_URL,
            headers={**HEADERS, "Referer": CHINAMONEY_PAGE_URL},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        last_date_str = str(payload.get("data", {}).get("lastDate", "")).strip()
        m = re.match(r"(\d{4}-\d{2}-\d{2})", last_date_str)
        if m:
            qdate = date.fromisoformat(m.group(1))
            if qdate <= report_date:
                mapping = {
                    "AUD/CNY": ("AUD", Decimal("1")),
                    "100JPY/CNY": ("JPY", Decimal("100")),
                    "USD/CNY": ("USD", Decimal("1")),
                    "CAD/CNY": ("CAD", Decimal("1")),
                }
                rates: dict[str, Decimal] = {}
                for rec in payload.get("records", []):
                    pair = rec.get("vrtEName")
                    if pair in mapping and rec.get("price"):
                        code, divisor = mapping[pair]
                        rates[code] = Decimal(str(rec["price"]).strip()) / divisor
                if set(rates.keys()) == set(ORDERED_CODES):
                    return FXQuote(
                        quote_date=qdate,
                        source_id="chinamoney",
                        source_label="中国货币网人民币汇率中间价",
                        source_url=CHINAMONEY_PAGE_URL,
                        rates_per_unit=_validate_rates(rates),
                    )
    except Exception:
        pass

    # Fallback: CcprHisNew date-range API
    start = report_date - timedelta(days=14)
    resp = requests.get(
        CHINAMONEY_HIS_URL,
        params={
            "startDate": start.isoformat(),
            "endDate": report_date.isoformat(),
            "currency": "USD/CNY,AUD/CNY,100JPY/CNY,CAD/CNY",
            "pageNum": 1,
            "pageSize": 20,
        },
        headers={**HEADERS, "Referer": CHINAMONEY_PAGE_URL},
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    searchlist = payload.get("data", {}).get("searchlist", [])
    records = payload.get("records", [])
    if not searchlist or not records:
        return None
    pair_specs = {
        "AUD/CNY": ("AUD", Decimal("1")),
        "100JPY/CNY": ("JPY", Decimal("100")),
        "USD/CNY": ("USD", Decimal("1")),
        "CAD/CNY": ("CAD", Decimal("1")),
    }
    col_indices = {pair: searchlist.index(pair) for pair in pair_specs if pair in searchlist}
    if len(col_indices) != 4:
        return None
    candidates: list[tuple[date, dict[str, Decimal]]] = []
    for rec in records:
        dstr = str(rec.get("date", "")).strip()
        vals = rec.get("values", [])
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dstr) or len(vals) < len(searchlist):
            continue
        qdate = date.fromisoformat(dstr)
        if qdate > report_date:
            continue
        rates = {}
        for pair, (code, divisor) in pair_specs.items():
            raw = str(vals[col_indices[pair]]).strip()
            rates[code] = Decimal(raw) / divisor
        candidates.append((qdate, _validate_rates(rates)))
    if not candidates:
        return None
    latest_date, latest_rates = max(candidates, key=lambda item: item[0])
    return FXQuote(
        quote_date=latest_date,
        source_id="chinamoney",
        source_label="中国货币网人民币汇率中间价",
        source_url=CHINAMONEY_PAGE_URL,
        rates_per_unit=latest_rates,
    )


def fetch_pbc(report_date: date, timeout: int = 15) -> Optional[FXQuote]:
    resp = requests.get(PBC_INDEX_URL, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "html.parser")
    candidates: list[tuple[date, str]] = []
    for a in soup.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日中国外汇交易中心受权公布人民币汇率中间价公告", title)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            qdate = date(y, mo, d)
            if qdate <= report_date:
                candidates.append((qdate, urljoin(PBC_INDEX_URL, a["href"])))
    if not candidates:
        return None
    qdate, detail_url = max(candidates, key=lambda item: item[0])
    dresp = requests.get(detail_url, headers=HEADERS, timeout=timeout)
    dresp.raise_for_status()
    dresp.encoding = "utf-8"
    dsoup = BeautifulSoup(dresp.text, "html.parser")
    text = re.sub(r"\s+", " ", dsoup.get_text(" ", strip=True))
    patterns = {
        "AUD": (r"1澳大利亚元对人民币([0-9.]+)元", Decimal("1")),
        "JPY": (r"100日元对人民币([0-9.]+)元", Decimal("100")),
        "USD": (r"1美元对人民币([0-9.]+)元", Decimal("1")),
        "CAD": (r"1加拿大元对人民币([0-9.]+)元", Decimal("1")),
    }
    rates: dict[str, Decimal] = {}
    for code, (pat, divisor) in patterns.items():
        m = re.search(pat, text)
        if not m:
            raise ValueError(f"PBC announcement missing rate for {code} at {detail_url}")
        rates[code] = Decimal(m.group(1)) / divisor
    return FXQuote(
        quote_date=qdate,
        source_id="pbc",
        source_label="中国人民银行人民币汇率中间价公告",
        source_url=detail_url,
        rates_per_unit=_validate_rates(rates),
    )


def fetch_safe(report_date: date, timeout: int = 15) -> Optional[FXQuote]:
    start_date = report_date - timedelta(days=14)
    resp = requests.get(
        SAFE_QUERY_URL,
        params={"startDate": start_date.isoformat(), "endDate": report_date.isoformat(), "queryYN": "true"},
        headers=HEADERS,
        timeout=timeout,
    )
    resp.raise_for_status()
    html_text = resp.content.decode("utf-8", errors="replace").replace("&nbsp;", " ")
    soup = BeautifulSoup(html_text, "html.parser")
    for comment in soup.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()
    required = {"日期", "澳元", "日元", "美元", "加元"}
    header = None
    rows: list[list[str]] = []
    for table in soup.find_all("table"):
        parsed_rows = [
            [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"], recursive=False)]
            for row in table.find_all("tr")
        ]
        found = next((row for row in parsed_rows if required.issubset(row)), None)
        if found is not None:
            header = found
            rows = parsed_rows
            break
    if header is None:
        return None
    date_col = header.index("日期")
    col_map = {
        "AUD": header.index("澳元"),
        "JPY": header.index("日元"),
        "USD": header.index("美元"),
        "CAD": header.index("加元"),
    }
    candidates: list[tuple[date, dict[str, Decimal]]] = []
    for row in rows:
        if len(row) <= max(date_col, *col_map.values()):
            continue
        dstr = row[date_col].strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dstr):
            continue
        qdate = date.fromisoformat(dstr)
        if not start_date <= qdate <= report_date:
            continue
        rates = {code: Decimal(row[idx].strip()) / Decimal("100") for code, idx in col_map.items()}
        candidates.append((qdate, _validate_rates(rates)))
    if not candidates:
        return None
    latest_date, latest_rates = max(candidates, key=lambda item: item[0])
    return FXQuote(
        quote_date=latest_date,
        source_id="safe",
        source_label="国家外汇管理局人民币汇率查询",
        source_url=safe_range_url(report_date),
        rates_per_unit=latest_rates,
    )


def fetch_from_all_sources(report_date: date) -> tuple[list[FXQuote], list[str]]:
    fetchers = (
        ("中国货币网", fetch_chinamoney),
        ("中国人民银行中间价公告", fetch_pbc),
        ("国家外汇管理局", fetch_safe),
    )
    quotes: list[FXQuote] = []
    errors: list[str] = []
    for label, fn in fetchers:
        try:
            q = fn(report_date)
            if q is not None:
                quotes.append(q)
            else:
                errors.append(f"{label}：未返回报价数据")
        except Exception as exc:
            errors.append(f"{label}：查询异常（{exc}）")
    return quotes, errors


def generate_chart(
    report_date: date,
    script_path: Path,
    supplement: Optional[dict] = None,
) -> tuple[dict, bytes]:
    cmd = [sys.executable, "-X", "utf8", str(script_path), report_date.isoformat()]
    if supplement is not None:
        cmd.extend(["--supplement-json", json.dumps(supplement, ensure_ascii=False)])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(f"Unexpected chart output lines: {len(lines)}")
    meta = json.loads(lines[0])
    png_bytes = base64.urlsafe_b64decode(lines[1])
    if not png_bytes.startswith(b"\x89PNG"):
        raise ValueError("Chart script output is not a valid PNG")
    return meta, png_bytes


def build_report_bodies(
    report_date: date,
    quote: FXQuote,
    is_closed: bool,
    chart_meta: Optional[dict],
    chart_note: Optional[str] = None,
) -> tuple[str, str]:
    qdate_str = quote.quote_date.isoformat()
    rdate_str = report_date.isoformat()

    aud_2 = format(quote.rates_per_unit["AUD"].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
    jpy_6 = format(quote.rates_per_unit["JPY"].quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), ".6f")
    usd_2 = format(quote.rates_per_unit["USD"].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
    cad_2 = format(quote.rates_per_unit["CAD"].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")

    aud_4 = format(quote.rates_per_unit["AUD"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), ".4f")
    jpy_100_4 = format(
        (quote.rates_per_unit["JPY"] * Decimal("100")).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
        ".4f",
    )
    usd_4 = format(quote.rates_per_unit["USD"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), ".4f")
    cad_4 = format(quote.rates_per_unit["CAD"].quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), ".4f")

    if is_closed:
        status_line = f"今日（{rdate_str}）为休市日，以下采用最近交易日 {qdate_str} 的官方中间价："
    else:
        status_line = f"报价日期：{qdate_str}。"

    raw_line = (
        f"官方原始报价及单位：澳元 {aud_4} 元/1澳元；日元 {jpy_100_4} 元/100日元"
        f"（折合 {jpy_6} 元/1日元）；美元 {usd_4} 元/1美元；加元 {cad_4} 元/1加元。"
    )

    if chart_meta is not None:
        if chart_meta.get("history_backend") == "chinamoney":
            source_text = f"数据来源：中国货币网人民币汇率中间价（{CHINAMONEY_PAGE_URL}）"
            source_html = f'<p>数据来源：<a href="{CHINAMONEY_PAGE_URL}">中国货币网人民币汇率中间价</a>。</p>'
        elif chart_meta.get("supplemented"):
            source_text = (
                f"数据来源：{quote.source_label}（{quote.source_url}）、"
                f"国家外汇管理局人民币汇率查询（{chart_meta['source']}）"
            )
            source_html = (
                f'<p>数据来源：<a href="{quote.source_url}">{quote.source_label}</a>、'
                f'<a href="{chart_meta["source"]}">国家外汇管理局人民币汇率查询</a>。</p>'
            )
        else:
            source_text = f"数据来源：国家外汇管理局人民币汇率查询（{chart_meta['source']}）"
            source_html = f'<p>数据来源：<a href="{chart_meta["source"]}">国家外汇管理局人民币汇率查询</a>。</p>'
    else:
        source_text = f"数据来源：{quote.source_label}（{quote.source_url}）"
        source_html = f'<p>数据来源：<a href="{quote.source_url}">{quote.source_label}</a>。</p>'

    bullets_text = [
        f"- 1澳元 = {aud_2} 元人民币",
        f"- 1日元 = {jpy_6} 元人民币",
        f"- 1美元 = {usd_2} 元人民币",
        f"- 1加元 = {cad_2} 元人民币",
    ]
    bullets_html = (
        "<ul>"
        f"<li>1澳元 = {aud_2} 元人民币</li>"
        f"<li>1日元 = {jpy_6} 元人民币</li>"
        f"<li>1美元 = {usd_2} 元人民币</li>"
        f"<li>1加元 = {cad_2} 元人民币</li>"
        "</ul>"
    )

    text_lines = [
        "人民币汇率中间价（官方口径）",
        status_line,
        *bullets_text,
        raw_line,
        source_text,
    ]
    html_parts = [
        '<div style="font-family:Arial,\'Microsoft YaHei\',sans-serif;color:#222">',
        "<p>人民币汇率中间价（官方口径）</p>",
        f"<p>{status_line}</p>",
        bullets_html,
        f"<p>{raw_line}</p>",
        source_html,
    ]

    if chart_meta is not None:
        chart_line = (
            f"近三个月官方中间价走势图（{chart_meta['first_quote_date']} 至 "
            f"{chart_meta['last_quote_date']}，{chart_meta['trading_days']}个交易日）："
        )
        text_lines.append(chart_line)
        text_lines.append("[四宫格走势图内嵌]")
        html_parts.append(f"<p>{chart_line}</p>")
        html_parts.append('<img src="cid:fx-chart" alt="近三个月汇率走势图" style="max-width:100%">')
    elif chart_note:
        text_lines.append(chart_note)
        html_parts.append(f"<p>{chart_note}</p>")

    html_parts.append("</div>")
    return "\n".join(text_lines), "".join(html_parts)


def build_unverified_bodies(report_date: date, quotes: list[FXQuote], errors: list[str]) -> tuple[str, str]:
    rdate_str = report_date.isoformat()
    observed = [f"{q.source_label}（最新报价日期：{q.quote_date.isoformat()}）" for q in quotes]
    details = observed + errors
    detail_text = "；".join(details) if details else "未查到当日官方报价"

    text_lines = [
        "人民币汇率中间价（无法核实通知）",
        f"今日（{rdate_str}）为中国外汇市场交易日，截至发送前暂未在官方渠道核实到 {rdate_str} 当日人民币汇率中间价。",
        f"已核查官方来源及状态：{detail_text}。",
        "为避免误将历史交易日报价标为当日报价，本次未附旧报价数据；请稍后以官方页面最新公布为准。",
        f"官方查询入口：中国货币网（{CHINAMONEY_PAGE_URL}）、中国人民银行中间价公告（{PBC_INDEX_URL}）、国家外汇管理局（{SAFE_QUERY_URL}）。",
    ]
    html = (
        '<div style="font-family:Arial,\'Microsoft YaHei\',sans-serif;color:#222">'
        "<p>人民币汇率中间价（无法核实通知）</p>"
        f"<p>今日（{rdate_str}）为中国外汇市场交易日，截至发送前暂未在官方渠道核实到 {rdate_str} 当日人民币汇率中间价。</p>"
        f"<p>已核查官方来源及状态：{detail_text}。</p>"
        "<p>为避免误将历史交易日报价标为当日报价，本次未附旧报价数据；请稍后以官方页面最新公布为准。</p>"
        f'<p>官方查询入口：<a href="{CHINAMONEY_PAGE_URL}">中国货币网</a>、'
        f'<a href="{PBC_INDEX_URL}">中国人民银行中间价公告</a>、'
        f'<a href="{SAFE_QUERY_URL}">国家外汇管理局</a>。</p>'
        "</div>"
    )
    return "\n".join(text_lines), html


def resolve_daily_report(
    report_date: date,
    chart_script: Path,
    recipients: str,
    max_wait_seconds: int = 1200,
    retry_interval_seconds: int = 60,
) -> dict:
    deadline = time.monotonic() + max_wait_seconds
    quotes, errors = fetch_from_all_sources(report_date)
    today_quotes = [q for q in quotes if q.quote_date == report_date]
    closed = False if today_quotes else is_fx_market_closed(report_date)

    # On a trading day, if today's quote hasn't appeared yet, wait and retry across sources.
    while not today_quotes and not closed and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(retry_interval_seconds, remaining))
        quotes, errors = fetch_from_all_sources(report_date)
        today_quotes = [q for q in quotes if q.quote_date == report_date]

    subject = f"{SUBJECT_PREFIX}{report_date.isoformat()}"
    png_bytes: Optional[bytes] = None
    png_filename: Optional[str] = None
    chart_meta: Optional[dict] = None
    chart_note: Optional[str] = None

    if today_quotes:
        selected = today_quotes[0]
        is_closed_report = False
    elif closed and quotes:
        max_qdate = max(q.quote_date for q in quotes)
        selected = next(q for q in quotes if q.quote_date == max_qdate)
        is_closed_report = True
    else:
        text_body, html_body = build_unverified_bodies(report_date, quotes, errors)
        return {
            "mode": "unverified",
            "reportDate": report_date.isoformat(),
            "to": recipients,
            "subject": subject,
            "textBody": text_body,
            "htmlBody": html_body,
            "pngBase64": None,
            "pngFilename": None,
        }

    # Generate and validate three-month chart:
    # 1. Try pure SAFE first (plus 1 retry after 60s when waiting is enabled).
    # 2. If SAFE still lags behind today's verified CFETS/PBOC quote at 09:20 CST,
    #    pass today's verified official quote via --supplement-json so the 3-month chart
    #    still renders cleanly and matches the email body exactly.
    short_names = {"chinamoney": "中国货币网", "pbc": "中国人民银行", "safe": "国家外汇管理局"}
    supplement_payload = {
        "date": selected.quote_date.isoformat(),
        "source_short": short_names.get(selected.source_id, "中国货币网"),
        "rates_per_unit": selected.formatted_rates_per_unit(),
    }

    chart_plan: list[tuple[Optional[dict], bool]] = [(None, False)]
    if max_wait_seconds > 0:
        chart_plan.append((None, True))
    chart_plan.append((supplement_payload, False))

    last_chart_err: Optional[Exception] = None
    for supplement_arg, should_sleep_before in chart_plan:
        if should_sleep_before:
            time.sleep(min(retry_interval_seconds, 60))
        try:
            if supplement_arg is None:
                candidate_meta, candidate_png = generate_chart(report_date, chart_script)
            else:
                candidate_meta, candidate_png = generate_chart(report_date, chart_script, supplement=supplement_arg)
            if candidate_meta.get("last_quote_date") != selected.quote_date.isoformat():
                raise ValueError(
                    f"Chart last_quote_date ({candidate_meta.get('last_quote_date')}) "
                    f"!= quote_date ({selected.quote_date.isoformat()})"
                )
            if candidate_meta.get("rates_per_unit") != selected.formatted_rates_per_unit():
                raise ValueError(
                    f"Chart rates {candidate_meta.get('rates_per_unit')} "
                    f"!= quote rates {selected.formatted_rates_per_unit()}"
                )
            chart_meta = candidate_meta
            png_bytes = candidate_png
            png_filename = f"fx-rates-3months-{report_date.isoformat()}.png"
            last_chart_err = None
            break
        except Exception as exc:
            last_chart_err = exc

    if chart_meta is None and last_chart_err is not None:
        chart_note = f"注：本次近三个月走势图未生成（{last_chart_err}），以上报价与官方来源已核实无误。"

    text_body, html_body = build_report_bodies(
        report_date=report_date,
        quote=selected,
        is_closed=is_closed_report,
        chart_meta=chart_meta,
        chart_note=chart_note,
    )
    return {
        "mode": "closed" if is_closed_report else "trading",
        "quoteDate": selected.quote_date.isoformat(),
        "sourceId": selected.source_id,
        "reportDate": report_date.isoformat(),
        "to": recipients,
        "subject": subject,
        "textBody": text_body,
        "htmlBody": html_body,
        "pngBase64": base64.b64encode(png_bytes).decode("ascii") if png_bytes else None,
        "pngFilename": png_filename,
        "chartMeta": chart_meta,
    }


def build_mime_message(payload: dict, sender_email: str, sender_name: str = DEFAULT_SENDER_NAME) -> MIMEMultipart:
    msg = MIMEMultipart("related")
    msg["Subject"] = payload["subject"]
    msg["From"] = formataddr((sender_name, sender_email))
    msg["To"] = payload["to"]
    msg["Message-ID"] = make_msgid(domain="gmail.com")

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(payload["textBody"], "plain", "utf-8"))
    alt.attach(MIMEText(payload["htmlBody"], "html", "utf-8"))
    msg.attach(alt)

    if payload.get("pngBase64") and payload.get("pngFilename"):
        png_bytes = base64.b64decode(payload["pngBase64"])
        img = MIMEImage(png_bytes, _subtype="png", name=payload["pngFilename"])
        img.add_header("Content-ID", "<fx-chart>")
        img.add_header("Content-Disposition", "inline", filename=payload["pngFilename"])
        msg.attach(img)
    return msg


def _imap_date_str(d: date) -> str:
    return f"{d.day:02d}-{IMAP_MONTHS[d.month]}-{d.year:04d}"


def _decode_mime_header(value: str) -> str:
    if not value:
        return ""
    return str(make_header(decode_header(value)))


def _parse_imap_special_mailboxes(list_lines: list[bytes | str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in list_lines:
        raw = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
        m = re.match(r'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(.+)$', raw.strip())
        if not m:
            continue
        flags = set(m.group(1).split())
        mailbox = m.group(2).strip()
        for flag in ("\\Sent", "\\All"):
            if flag in flags:
                found[flag] = mailbox
    return found


def _find_matching_message_uid(
    conn: imaplib.IMAP4_SSL,
    since_date: date,
    target_subjects: Optional[set[str]] = None,
    target_message_id: Optional[str] = None,
) -> Optional[tuple[bytes, str]]:
    status, data = conn.uid("SEARCH", None, "SINCE", _imap_date_str(since_date))
    if status != "OK" or not data or not data[0]:
        return None
    uids = data[0].split()
    for uid in reversed(uids):
        f_status, f_data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID)])")
        if f_status != "OK" or not f_data:
            continue
        header_bytes = b""
        for item in f_data:
            if isinstance(item, tuple) and len(item) >= 2:
                header_bytes += item[1]
        parsed = message_from_bytes(header_bytes)
        subj = _decode_mime_header(parsed.get("Subject", "")).strip()
        mid = parsed.get("Message-ID", "").strip()
        if target_message_id and mid == target_message_id:
            return uid, subj
        if target_subjects and subj in target_subjects:
            return uid, subj
    return None


def dispatch_via_gmail_smtp_imap(
    payload: dict,
    gmail_user: str,
    app_password: str,
    sender_name: str = DEFAULT_SENDER_NAME,
    skip_duplicate_check: bool = False,
) -> dict:
    report_date = date.fromisoformat(payload["reportDate"])
    subject = payload["subject"]
    expected_subjects = {
        subject,
        f"{SUBJECT_PREFIX}{payload['reportDate']}",
        f"{LEGACY_SUBJECT_PREFIX}{payload['reportDate']}",
    }

    # 1. Pre-send duplicate check in Gmail Sent folder via IMAP
    if not skip_duplicate_check:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993) as imap:
            imap.login(gmail_user, app_password)
            l_status, l_data = imap.list()
            special = _parse_imap_special_mailboxes(l_data or []) if l_status == "OK" else {}
            sent_box = special.get("\\Sent") or '"[Gmail]/Sent Mail"'
            sel_status, _ = imap.select(sent_box, readonly=True)
            if sel_status != "OK":
                raise RuntimeError(f"Failed to select Gmail Sent mailbox {sent_box!r}")
            dup = _find_matching_message_uid(
                imap,
                since_date=report_date - timedelta(days=2),
                target_subjects=expected_subjects,
            )
            if dup is not None:
                return {
                    "ok": True,
                    "method": "gmail_smtp_imap",
                    "status": "skipped_duplicate",
                    "existingSubject": dup[1],
                }

    # 2. Send MIME email via Gmail SMTP
    msg = build_mime_message(payload, sender_email=gmail_user, sender_name=sender_name)
    message_id = msg["Message-ID"].strip()
    recipient_list = [addr.strip() for addr in payload["to"].split(",") if addr.strip()]
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(gmail_user, app_password)
        smtp.send_message(msg, from_addr=gmail_user, to_addrs=recipient_list)

    # 3. Post-send verification in INBOX (and ensure INBOX label if only in Sent)
    time.sleep(4)
    msg_id_bare = message_id.strip("<>")
    in_inbox = False
    in_primary: Optional[bool] = None
    added_inbox_label = False

    with imaplib.IMAP4_SSL("imap.gmail.com", 993) as imap:
        imap.login(gmail_user, app_password)
        l_status, l_data = imap.list()
        special = _parse_imap_special_mailboxes(l_data or []) if l_status == "OK" else {}
        sent_box = special.get("\\Sent") or '"[Gmail]/Sent Mail"'
        all_box = special.get("\\All")

        for _ in range(2):
            if imap.select("INBOX", readonly=True)[0] == "OK":
                hit = _find_matching_message_uid(
                    imap,
                    since_date=report_date - timedelta(days=2),
                    target_message_id=message_id,
                )
                if hit is not None:
                    in_inbox = True
                    break
            time.sleep(3)

        if not in_inbox and imap.select(sent_box, readonly=False)[0] == "OK":
            sent_hit = _find_matching_message_uid(
                imap,
                since_date=report_date - timedelta(days=2),
                target_message_id=message_id,
            )
            if sent_hit is not None:
                c_status, _ = imap.uid("COPY", sent_hit[0], "INBOX")
                if c_status == "OK":
                    added_inbox_label = True
                    time.sleep(2)
                    if imap.select("INBOX", readonly=True)[0] == "OK":
                        in_inbox = _find_matching_message_uid(
                            imap,
                            since_date=report_date - timedelta(days=2),
                            target_message_id=message_id,
                        ) is not None

        check_box = all_box or "INBOX"
        if imap.select(check_box, readonly=True)[0] == "OK":
            try:
                raw_status, raw_data = imap.uid(
                    "SEARCH",
                    None,
                    "X-GM-RAW",
                    f'"in:inbox category:primary rfc822msgid:{msg_id_bare}"',
                )
                if raw_status == "OK":
                    in_primary = bool(raw_data and raw_data[0] and raw_data[0].strip())
            except Exception:
                in_primary = None

    return {
        "ok": True,
        "method": "gmail_smtp_imap",
        "status": "sent",
        "messageId": message_id,
        "subject": subject,
        "inInbox": in_inbox,
        "inPrimaryInbox": in_primary,
        "addedInboxLabel": added_inbox_label,
    }


def dispatch_to_gas(payload: dict, webhook_url: str, webhook_secret: str) -> dict:
    body = {
        "secret": webhook_secret,
        "to": payload["to"],
        "subject": payload["subject"],
        "textBody": payload["textBody"],
        "htmlBody": payload["htmlBody"],
        "pngBase64": payload["pngBase64"],
        "pngFilename": payload["pngFilename"],
        "reportDate": payload["reportDate"],
    }
    resp = requests.post(webhook_url, json=body, timeout=60, allow_redirects=True)
    resp.raise_for_status()
    try:
        result = resp.json()
    except Exception as exc:
        raise RuntimeError(f"GAS webhook returned non-JSON HTTP {resp.status_code}: {resp.text[:500]}") from exc
    if not result.get("ok"):
        raise RuntimeError(f"GAS webhook reported failure: {result}")
    return result


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate and send daily CNY FX central parity email.")
    parser.add_argument(
        "--date",
        default=None,
        help="Report date in Asia/Shanghai (YYYY-MM-DD). Defaults to current Asia/Shanghai date.",
    )
    parser.add_argument(
        "--to",
        default=None,
        help="Comma-separated recipients. Defaults to FX_RECIPIENTS environment variable.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not send; print generated payload summary.")
    parser.add_argument("--skip-wait", action="store_true", help="Do not sleep/retry when today's quote is absent.")
    parser.add_argument(
        "--skip-duplicate-check",
        action="store_true",
        help="Only for isolated test subjects; bypass Sent duplicate check.",
    )
    parser.add_argument("--subject-prefix", default="", help="Optional subject prefix for test runs.")
    parser.add_argument("--max-wait-seconds", type=int, default=1200, help="Max wait seconds on a trading day.")
    parser.add_argument("--retry-interval-seconds", type=int, default=60, help="Retry sleep seconds.")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.date:
        report_date = date.fromisoformat(args.date)
    else:
        report_date = datetime.now(SHANGHAI_TZ).date()

    recipients = (args.to or os.environ.get("FX_RECIPIENTS", "")).strip()
    if not recipients:
        if args.dry_run:
            recipients = DRY_RUN_PLACEHOLDER_RECIPIENT
        else:
            raise RuntimeError("Missing recipients: pass --to or set FX_RECIPIENTS environment variable")

    chart_script = Path(__file__).resolve().with_name("fx_daily_chart.py")
    max_wait = 0 if args.skip_wait else args.max_wait_seconds
    payload = resolve_daily_report(
        report_date=report_date,
        chart_script=chart_script,
        recipients=recipients,
        max_wait_seconds=max_wait,
        retry_interval_seconds=args.retry_interval_seconds,
    )
    if args.subject_prefix:
        payload["subject"] = f"{args.subject_prefix}{payload['subject']}"

    if args.dry_run:
        summary = {k: v for k, v in payload.items() if k != "pngBase64"}
        summary["pngBytes"] = len(base64.b64decode(payload["pngBase64"])) if payload.get("pngBase64") else 0
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    sender_name = os.environ.get("FX_SENDER_NAME", DEFAULT_SENDER_NAME).strip() or DEFAULT_SENDER_NAME
    if app_password:
        if not gmail_user:
            raise RuntimeError("Missing GMAIL_USER environment variable when GMAIL_APP_PASSWORD is set")
        result = dispatch_via_gmail_smtp_imap(
            payload,
            gmail_user=gmail_user,
            app_password=app_password,
            sender_name=sender_name,
            skip_duplicate_check=args.skip_duplicate_check,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    webhook_url = os.environ.get("FX_GAS_WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("FX_WEBHOOK_SECRET", "").strip()
    if webhook_url and webhook_secret:
        result = dispatch_to_gas(payload, webhook_url, webhook_secret)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    raise RuntimeError("Missing GMAIL_USER + GMAIL_APP_PASSWORD (or optional FX_GAS_WEBHOOK_URL + FX_WEBHOOK_SECRET)")


if __name__ == "__main__":
    raise SystemExit(main())
