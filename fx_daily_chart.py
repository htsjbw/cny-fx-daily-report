"""Build the daily email's three-month chart from official SAFE / CFETS data."""

from __future__ import annotations

import argparse
import base64
import calendar
from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
import re
import sys
import time
from typing import Optional

from bs4 import BeautifulSoup, Comment
import matplotlib
from PIL import Image
import requests

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.ticker import FormatStrFormatter, MaxNLocator


SOURCE = "https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do"
CHINAMONEY_PAGE = "https://www.chinamoney.com.cn/chinese/bkccpr/"
CHINAMONEY_HIS = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ccpr/CcprHisNew"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}
CURRENCIES = (
    ("澳元", "AUD / CNY", "#175b9c", 2),
    ("日元", "JPY / CNY", "#8544ad", 4),
    ("美元", "USD / CNY", "#167a64", 2),
    ("加元", "CAD / CNY", "#a14f20", 2),
)


def resolve_chinese_font():
    for candidate in (
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    ):
        if candidate.is_file():
            return FontProperties(fname=candidate)
    return None


def _get_with_retry(url: str, params: dict, headers: dict, timeout: int = 15, attempts: int = 3) -> requests.Response:
    last_exc: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def fetch_safe_history(start_date: date, report_date: date) -> tuple[str, dict[date, tuple[Decimal, ...]]]:
    response = _get_with_retry(
        SOURCE,
        params={"startDate": start_date.isoformat(), "endDate": report_date.isoformat()},
        headers=HEADERS,
        timeout=20,
    )
    html_text = response.content.decode("utf-8", errors="replace").replace("&nbsp;", " ")
    soup = BeautifulSoup(html_text, "html.parser")
    for comment in soup.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()

    required = {currency[0] for currency in CURRENCIES} | {"日期"}
    for table in soup.find_all("table"):
        rows = [
            [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"], recursive=False)]
            for row in table.find_all("tr")
        ]
        header = next((row for row in rows if required.issubset(row)), None)
        if header is not None:
            break
    else:
        raise ValueError("The SAFE rate table or currency columns are missing")

    date_column = header.index("日期")
    columns = [header.index(currency[0]) for currency in CURRENCIES]
    quotes: dict[date, tuple[Decimal, ...]] = {}
    for row in rows:
        if len(row) <= max(date_column, *columns) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", row[date_column]):
            continue
        day = date.fromisoformat(row[date_column])
        if not start_date <= day <= report_date:
            continue
        rates = tuple(Decimal(row[column]) / Decimal("100") for column in columns)
        if day in quotes or any(not rate.is_finite() or rate <= 0 for rate in rates):
            raise ValueError(f"Invalid or duplicate SAFE rates for {day}")
        quotes[day] = rates

    return response.url, quotes


def fetch_chinamoney_history(start_date: date, report_date: date) -> tuple[str, dict[date, tuple[Decimal, ...]]]:
    pair_specs = (
        ("AUD/CNY", Decimal("1")),
        ("100JPY/CNY", Decimal("100")),
        ("USD/CNY", Decimal("1")),
        ("CAD/CNY", Decimal("1")),
    )
    quotes: dict[date, tuple[Decimal, ...]] = {}
    page_num = 1
    page_total = 1
    while page_num <= page_total and page_num <= 10:
        response = _get_with_retry(
            CHINAMONEY_HIS,
            params={
                "startDate": start_date.isoformat(),
                "endDate": report_date.isoformat(),
                "currency": "USD/CNY,AUD/CNY,100JPY/CNY,CAD/CNY",
                "pageNum": page_num,
                "pageSize": 30,
            },
            headers={**HEADERS, "Referer": CHINAMONEY_PAGE},
            timeout=20,
        )
        payload = response.json()
        data = payload.get("data", {})
        searchlist = data.get("searchlist", [])
        page_total = int(data.get("pageTotal") or 1)
        col_indices = [searchlist.index(pair) for pair, _ in pair_specs]
        for rec in payload.get("records", []):
            dstr = str(rec.get("date", "")).strip()
            vals = rec.get("values", [])
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dstr) or len(vals) < len(searchlist):
                continue
            day = date.fromisoformat(dstr)
            if not start_date <= day <= report_date:
                continue
            rates = tuple(Decimal(str(vals[idx]).strip()) / divisor for idx, (_, divisor) in zip(col_indices, pair_specs))
            if any(not rate.is_finite() or rate <= 0 for rate in rates):
                raise ValueError(f"Invalid ChinaMoney historical rates for {day}")
            quotes[day] = rates
        page_num += 1
    return CHINAMONEY_PAGE, quotes


def apply_supplement_quote(
    quotes: dict[date, tuple[Decimal, ...]],
    report_date: date,
    supplement: Optional[dict],
) -> tuple[bool, Optional[str]]:
    if not supplement:
        return False, None

    sup_date = date.fromisoformat(supplement["date"])
    if sup_date > report_date:
        raise ValueError(f"Supplement date {sup_date} is after report_date {report_date}")

    rates_map = supplement["rates_per_unit"]
    sup_rates = tuple(Decimal(str(rates_map[label[:3]])) for _, label, _, _ in CURRENCIES)
    if any(not rate.is_finite() or rate <= 0 for rate in sup_rates):
        raise ValueError(f"Invalid supplement rates for {sup_date}")

    if sup_date in quotes:
        existing_fmt = [
            format(r, ".6f" if label.startswith("JPY") else ".4f")
            for (_, label, _, _), r in zip(CURRENCIES, quotes[sup_date])
        ]
        sup_fmt = [
            format(r, ".6f" if label.startswith("JPY") else ".4f")
            for (_, label, _, _), r in zip(CURRENCIES, sup_rates)
        ]
        if existing_fmt != sup_fmt:
            raise ValueError(f"SAFE rates {existing_fmt} disagree with supplement rates {sup_fmt} for {sup_date}")
        return False, None

    if quotes:
        latest_existing = max(quotes)
        if sup_date < latest_existing:
            raise ValueError(f"Supplement date {sup_date} is earlier than existing latest date {latest_existing}")
        if (sup_date - latest_existing).days > 15:
            raise ValueError(f"Gap between latest SAFE quote {latest_existing} and supplement {sup_date} exceeds 15 days")

    quotes[sup_date] = sup_rates
    return True, supplement.get("source_short") or "中国货币网"


def build_chart(report_date: date, supplement: Optional[dict] = None) -> tuple[dict, bytes]:
    year, month_index = divmod(report_date.year * 12 + report_date.month - 4, 12)
    month = month_index + 1
    start_date = date(year, month, min(report_date.day, calendar.monthrange(year, month)[1]))

    history_backend = "safe"
    try:
        source_url, quotes = fetch_safe_history(start_date, report_date)
    except Exception:
        history_backend = "chinamoney"
        source_url, quotes = fetch_chinamoney_history(start_date, report_date)

    supplemented, supplement_label = apply_supplement_quote(quotes, report_date, supplement)

    dates = sorted(quotes)
    if len(dates) < 45 or (dates[0] - start_date).days > 12:
        if history_backend == "safe":
            history_backend = "chinamoney"
            source_url, quotes = fetch_chinamoney_history(start_date, report_date)
            supplemented, supplement_label = apply_supplement_quote(quotes, report_date, supplement)
            dates = sorted(quotes)
    if len(dates) < 45 or (dates[0] - start_date).days > 12:
        raise ValueError("Official sources did not return enough history for a three-month chart")

    chinese = resolve_chinese_font()
    first, last = dates[0], dates[-1]
    fig, axes = plt.subplots(2, 2, figsize=(7.2, 4.9), dpi=125)
    fig.suptitle(
        "近 3 个月人民币汇率中间价" if chinese else "Official central parity rates",
        x=.11, y=.975, ha="left", fontsize=17, color="#172b42", fontproperties=chinese,
    )
    units = "每 1 单位外币折合人民币元" if chinese else "CNY per 1 foreign currency unit"
    count = f"{len(dates)} 个交易日" if chinese else f"{len(dates)} trading days"
    fig.text(.11, .903, f"{units}  |  {first:%Y.%m.%d}–{last:%m.%d}  |  {count}",
             fontsize=9, color="#435469", fontproperties=chinese)
    fig.subplots_adjust(left=.11, right=.965, top=.80, bottom=.14, wspace=.35, hspace=.67)
    for index, (ax, (_, label, color, digits)) in enumerate(zip(axes.flat, CURRENCIES)):
        values = [quotes[day][index] for day in dates]
        ax.plot(dates, values, color=color, linewidth=1.7)
        ax.scatter([last], [values[-1]], color=color, s=17, zorder=3)
        ax.set_title(label, loc="left", fontsize=11, fontweight="bold", color="#172b42")
        ax.set_xticks([first + (last - first) * index / 3 for index in range(4)])
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
        ax.yaxis.set_major_locator(MaxNLocator(4))
        ax.yaxis.set_major_formatter(FormatStrFormatter(f"%.{digits}f"))
        ax.grid(axis="y", alpha=.22)
        ax.tick_params(axis="both", length=0, labelsize=8, colors="#435469")
        ax.margins(x=.045, y=.15)
        for spine in ax.spines.values():
            spine.set_visible(False)

    if history_backend == "chinamoney":
        footer_cn = "数据来源为中国货币网。各图纵轴刻度不同。"
        footer_en = "Source: ChinaMoney (CFETS). Y-axis scales vary."
    elif supplemented:
        footer_cn = f"数据来源为国家外汇管理局、{supplement_label}。各图纵轴刻度不同。"
        footer_en = "Source: SAFE & CFETS. Y-axis scales vary."
    else:
        footer_cn = "数据来源为国家外汇管理局。各图纵轴刻度不同。"
        footer_en = "Source: SAFE. Y-axis scales vary."
    fig.text(.11, .045, footer_cn if chinese else footer_en, fontsize=8, color="#435469", fontproperties=chinese)

    raster = io.BytesIO()
    fig.savefig(raster, format="png", facecolor="white")
    plt.close(fig)
    raster.seek(0)
    png = io.BytesIO()
    Image.open(raster).convert("RGB").quantize(colors=48).save(png, format="PNG", optimize=True)
    meta = {
        "source": source_url,
        "history_backend": history_backend,
        "supplemented": supplemented,
        "first_quote_date": first.isoformat(),
        "last_quote_date": last.isoformat(),
        "trading_days": len(dates),
        "rates_per_unit": {
            label[:3]: format(rate, ".6f" if label.startswith("JPY") else ".4f")
            for (_, label, _, _), rate in zip(CURRENCIES, quotes[last])
        },
    }
    return meta, png.getvalue()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build 3-month CNY central parity FX chart.")
    parser.add_argument("report_date", help="Report date in YYYY-MM-DD (Asia/Shanghai)")
    parser.add_argument(
        "--supplement-json",
        default=None,
        help="Optional JSON with verified latest official quote to append if SAFE has not synced yet.",
    )
    args = parser.parse_args(argv)
    supplement = json.loads(args.supplement_json) if args.supplement_json else None
    meta, png_bytes = build_chart(date.fromisoformat(args.report_date), supplement=supplement)
    print(json.dumps(meta))
    print(base64.urlsafe_b64encode(png_bytes).decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
