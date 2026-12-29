# CNY FX Daily Report

<p align="left">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

[![CI](https://github.com/htsjbw/cny-fx-daily-report/actions/workflows/ci.yml/badge.svg)](https://github.com/htsjbw/cny-fx-daily-report/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)

An automated, zero-approval **daily CNY central parity FX email briefing pipeline**. Every morning it fetches official AUD, JPY, USD, and CAD central parity exchange rates published by CFETS / PBOC / SAFE, renders a quantized 3-month 2×2 trend chart, and delivers an RFC-compliant `multipart/related` HTML + plain-text email with an inline chart image.

![3-month CNY central parity FX chart preview](assets/sample-chart.png)

---

## Key Features

- **Multi-Source Official Ingestion & Fallback**
  - Queries official authorities in priority order: **ChinaMoney (CFETS) → People's Bank of China (PBOC) → State Administration of Foreign Exchange (SAFE)**.
  - Normalizes quotation units automatically (`100 JPY` announcements and SAFE's 100-foreign-unit tables) and resolves SAFE table columns dynamically by header name after stripping HTML comments and `&nbsp;`.
- **CFETS FX Market Calendar Awareness**
  - Accurately distinguishes trading days from market closures—including weekends, Chinese statutory holidays, and **make-up workweekends (调休)** when offices are open but the interbank FX market remains closed.
  - On closed days, reports the latest official trading-day rates while clearly stating market closure; on trading days, polls across sources if rates are not yet published and sends an explicit unverified notice rather than ever mislabeling stale quotes as today's rates.
- **Compact 2×2 Trend Chart with Consistency Guard**
  - Renders a 3-month 4-currency grid chart (`matplotlib` + `Pillow`, 48-color quantized PNG, ~22 KB) with cross-platform CJK font fallback (Windows / macOS / Linux).
  - Verifies that the chart's final trading date and all four rates exactly match the email body before attaching; gracefully falls back to a text-only verified report if historical chart generation fails.
- **Duplicate Prevention & Primary Inbox Verification**
  - Connects to Gmail IMAP before sending, dynamically locates localized `\\Sent` folders (supporting both English and non-English Gmail interfaces), and skips sending if today's report already exists.
  - Supports two unattended delivery backends:
    1. **Native Gmail SMTP + IMAP** (recommended): sends `multipart/related` emails with `Content-ID: <fx-chart>` inline PNG and verifies `INBOX` / `category:primary` placement after delivery.
    2. **Google Apps Script Web App**: optional [gas/Code.gs](gas/Code.gs) template included.

---

## Architecture

```mermaid
flowchart LR
    T["Daily Scheduler<br/>(Cloud Cron / cron-job.org / GitHub Actions)"] --> A["send_fx_daily_report.py"]
    A --> S1["ChinaMoney (CFETS) JSON/API"]
    A --> S2["PBOC Daily Announcement"]
    A --> S3["SAFE Official Query"]
    S3 --> C["fx_daily_chart.py<br/>(48-color PNG)"]
    A --> V["Cross-Check & Market Calendar"]
    C --> V
    V --> D["Gmail IMAP Dedup<br/>+ SMTP multipart/related Send<br/>+ Primary Inbox Check"]
    D --> M["Recipients"]
```

---

## Quick Start

### 1. Local Preview & Tests (No Credentials Needed)

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v

# Dry-run: fetches live official rates, renders the 3-month chart, and prints the JSON preview without sending
python -X utf8 send_fx_daily_report.py --dry-run --skip-wait
```

### 2. Deploy to Your Own GitHub Repository (Recommended: Private Repo)

1. Fork or clone this repository into a **private repository** (so public Actions logs never expose recipient addresses).
2. Enable 2-Step Verification on your Gmail account and create a 16-character [Google App Password](https://myaccount.google.com/apppasswords).
3. Configure the following secrets under **Settings → Secrets and variables → Actions**:

| Secret Name | Required | Description |
| --- | --- | --- |
| `FX_RECIPIENTS` | Yes | Comma-separated recipient emails (e.g. `a@example.com,b@example.com`) |
| `GMAIL_USER` | Yes (SMTP mode) | Sender Gmail address |
| `GMAIL_APP_PASSWORD` | Yes (SMTP mode) | 16-character Google App Password |
| `FX_SENDER_NAME` | Optional | Display name in `From` header (default: `CNY FX Daily Report`) |
| `FX_GAS_WEBHOOK_URL` | Optional (GAS mode) | Web App URL if using [gas/Code.gs](gas/Code.gs) |
| `FX_WEBHOOK_SECRET` | Optional (GAS mode) | Shared secret matching the GAS Script Property |

4. Go to **Actions → Daily CNY FX Report** and click **Run workflow** (check `test_to_self` first to send an isolated test copy only to `GMAIL_USER`).
5. Scheduling options:
   - Uncomment the `schedule:` block in [.github/workflows/fx-daily-report.yml](.github/workflows/fx-daily-report.yml); or
   - Trigger `workflow_dispatch` at `09:20 Asia/Shanghai` from a dedicated external scheduler (e.g. cloud cron or `cron-job.org`) for punctual daily execution.

---

## Project Structure

```text
.
├── .github/workflows/
│   ├── ci.yml                     # Unit tests & live dry-run CI
│   └── fx-daily-report.yml        # Daily report dispatch workflow template
├── assets/
│   └── sample-chart.png           # Sample 3-month 2x2 trend chart
├── gas/
│   └── Code.gs                    # Optional Google Apps Script delivery template
├── tests/
│   └── test_fx_daily_report.py    # Unit tests (parsers, calendar, MIME, dedup)
├── fx_daily_chart.py              # SAFE 3-month trend chart generator
├── send_fx_daily_report.py        # Main pipeline (fetch, validate, format, SMTP/IMAP)
├── .env.example                   # Environment variable template
├── requirements.txt
├── README.md                      # English documentation
├── README.zh-CN.md                # Simplified Chinese documentation
└── LICENSE
```

## License

Released under the [MIT License](LICENSE).
