"""Build the daily email's three-month chart from official SAFE data."""

import base64
import calendar
import io
import json
import re
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import matplotlib
import requests
from bs4 import BeautifulSoup
from PIL import Image

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.ticker import FormatStrFormatter, MaxNLocator


SOURCE = "https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do"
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


def main(report_date):
    year, month_index = divmod(report_date.year * 12 + report_date.month - 4, 12)
    month = month_index + 1
    start_date = date(year, month, min(report_date.day, calendar.monthrange(year, month)[1]))
    response = requests.get(
        SOURCE,
        params={"startDate": start_date.isoformat(), "endDate": report_date.isoformat()},
        timeout=15,
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.content, "html.parser")
    required = {currency[0] for currency in CURRENCIES} | {"日期"}
    for table in soup.find_all("table"):
        rows = [
            [cell.get_text(strip=True) for cell in row.find_all(["th", "td"], recursive=False)]
            for row in table.find_all("tr")
        ]
        header = next((row for row in rows if required.issubset(row)), None)
        if header is not None:
            break
    else:
        raise ValueError("The SAFE rate table or currency columns are missing")

    date_column = header.index("日期")
    columns = [header.index(currency[0]) for currency in CURRENCIES]
    quotes = {}
    for row in rows:
        if len(row) <= max(date_column, *columns) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", row[date_column]):
            continue
        day = date.fromisoformat(row[date_column])
        if not start_date <= day <= report_date:
            continue
        rates = tuple(Decimal(row[column]) / 100 for column in columns)
        if day in quotes or any(not rate.is_finite() or rate <= 0 for rate in rates):
            raise ValueError(f"Invalid or duplicate SAFE rates for {day}")
        quotes[day] = rates

    dates = sorted(quotes)
    if len(dates) < 45 or (dates[0] - start_date).days > 12:
        raise ValueError("SAFE did not return enough history for a three-month chart")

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
    footer = "数据来源为国家外汇管理局。各图纵轴刻度不同。" if chinese else "Source: SAFE. Y-axis scales vary."
    fig.text(.11, .045, footer, fontsize=8, color="#435469", fontproperties=chinese)

    raster = io.BytesIO()
    fig.savefig(raster, format="png", facecolor="white")
    raster.seek(0)
    png = io.BytesIO()
    Image.open(raster).convert("RGB").quantize(colors=48).save(png, format="PNG", optimize=True)
    print(json.dumps({
        "source": response.url,
        "first_quote_date": first.isoformat(),
        "last_quote_date": last.isoformat(),
        "trading_days": len(dates),
        "rates_per_unit": {
            label[:3]: format(rate, ".6f" if label.startswith("JPY") else ".4f")
            for (_, label, _, _), rate in zip(CURRENCIES, quotes[last])
        },
    }))
    print(base64.urlsafe_b64encode(png.getvalue()).decode("ascii"))


if __name__ == "__main__":
    main(date.fromisoformat(sys.argv[1]))
