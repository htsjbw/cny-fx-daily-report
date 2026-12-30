import base64
from datetime import date
from decimal import Decimal
from email.header import Header
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import send_fx_daily_report as s


SAMPLE_RECIPIENTS = "alice@example.com,bob@example.com"
SAMPLE_SENDER = "alice@example.com"

SAMPLE_SAFE_HTML = """
<html><body>
<table>
  <tr>
    <!-- comment -->
    <th>日期&nbsp;</th><th>美元</th><th>欧元</th><th>日元</th><th>港元</th><th>英镑</th><th>澳元</th><th>加元</th>
  </tr>
  <tr>
    <td>2026-12-25</td><td>670.04</td><td>716.19</td><td>4.1342</td><td>85.483</td><td>855.41</td><td>436.28</td><td>466.39</td>
  </tr>
</table>
</body></html>
"""

SAMPLE_CHINAMONEY_JSON = {
    "data": {"lastDate": "2026-12-25 9:15"},
    "records": [
        {"vrtEName": "USD/CNY", "price": "6.7004"},
        {"vrtEName": "100JPY/CNY", "price": "4.1342"},
        {"vrtEName": "AUD/CNY", "price": "4.3628"},
        {"vrtEName": "CAD/CNY", "price": "4.6639"},
    ],
}

SAMPLE_PBC_INDEX = """
<html><body>
<a href="/zhengcehuobisi/125207/125217/125925/20261225/index.html">
2026年12月25日中国外汇交易中心受权公布人民币汇率中间价公告
</a>
</body></html>
"""

SAMPLE_PBC_DETAIL = """
<html><body>
<p>中国人民银行授权中国外汇交易中心公布，2026年12月25日银行间外汇市场人民币汇率中间价为1美元对人民币6.7004元，1欧元对人民币7.1619元，100日元对人民币4.1342元，1澳大利亚元对人民币4.3628元，1加拿大元对人民币4.6639元。</p>
</body></html>
"""


class FxDailyReportTests(unittest.TestCase):
    def test_market_closed_detection_including_tiaoxiu_weekend(self):
        self.assertFalse(s.is_fx_market_closed(date(2026, 12, 25)))
        self.assertTrue(s.is_fx_market_closed(date(2026, 12, 26)))
        self.assertTrue(s.is_fx_market_closed(date(2026, 10, 10)))
        self.assertTrue(s.is_fx_market_closed(date(2027, 1, 1)))

    def test_fetch_chinamoney_json(self):
        resp = MagicMock()
        resp.json.return_value = SAMPLE_CHINAMONEY_JSON
        with patch.object(s.requests, "get", return_value=resp):
            q = s.fetch_chinamoney(date(2026, 12, 26))
        self.assertIsNotNone(q)
        self.assertEqual(q.quote_date, date(2026, 12, 25))
        self.assertEqual(
            q.formatted_rates_per_unit(),
            {"AUD": "4.3628", "JPY": "0.041342", "USD": "6.7004", "CAD": "4.6639"},
        )

    def test_fetch_safe_dynamic_columns_and_comments(self):
        resp = MagicMock()
        resp.content = SAMPLE_SAFE_HTML.encode("utf-8")
        with patch.object(s.requests, "get", return_value=resp):
            q = s.fetch_safe(date(2026, 12, 26))
        self.assertIsNotNone(q)
        self.assertEqual(q.quote_date, date(2026, 12, 25))
        self.assertEqual(
            q.formatted_rates_per_unit(),
            {"AUD": "4.3628", "JPY": "0.041342", "USD": "6.7004", "CAD": "4.6639"},
        )

    def test_fetch_pbc_detail(self):
        r_idx = MagicMock()
        r_idx.text = SAMPLE_PBC_INDEX
        r_det = MagicMock()
        r_det.text = SAMPLE_PBC_DETAIL
        with patch.object(s.requests, "get", side_effect=[r_idx, r_det]):
            q = s.fetch_pbc(date(2026, 12, 26))
        self.assertIsNotNone(q)
        self.assertEqual(q.quote_date, date(2026, 12, 25))
        self.assertEqual(
            q.formatted_rates_per_unit(),
            {"AUD": "4.3628", "JPY": "0.041342", "USD": "6.7004", "CAD": "4.6639"},
        )

    def test_trading_day_missing_quote_never_mislabels_old_quote(self):
        old_quote = s.FXQuote(
            quote_date=date(2026, 12, 25),
            source_id="chinamoney",
            source_label="中国货币网人民币汇率中间价",
            source_url=s.CHINAMONEY_PAGE_URL,
            rates_per_unit={
                "AUD": Decimal("4.3628"),
                "JPY": Decimal("0.041342"),
                "USD": Decimal("6.7004"),
                "CAD": Decimal("4.6639"),
            },
        )
        with patch.object(s, "fetch_from_all_sources", return_value=([old_quote], [])):
            res = s.resolve_daily_report(
                report_date=date(2026, 12, 28),
                chart_script=Path("fx_daily_chart.py"),
                recipients=SAMPLE_RECIPIENTS,
                max_wait_seconds=0,
            )
        self.assertEqual(res["mode"], "unverified")
        self.assertIsNone(res["pngBase64"])
        self.assertIn("无法核实通知", res["htmlBody"])
        self.assertNotIn("4.3628", res["htmlBody"])

    def test_chart_mismatch_sends_verified_quotes_without_stale_chart(self):
        today_quote = s.FXQuote(
            quote_date=date(2026, 12, 28),
            source_id="chinamoney",
            source_label="中国货币网人民币汇率中间价",
            source_url=s.CHINAMONEY_PAGE_URL,
            rates_per_unit={
                "AUD": Decimal("4.3700"),
                "JPY": Decimal("0.041400"),
                "USD": Decimal("6.7100"),
                "CAD": Decimal("4.6700"),
            },
        )
        stale_chart_meta = {
            "source": s.safe_range_url(date(2026, 12, 28)),
            "first_quote_date": "2026-09-28",
            "last_quote_date": "2026-12-25",
            "trading_days": 60,
            "rates_per_unit": {"AUD": "4.3628", "JPY": "0.041342", "USD": "6.7004", "CAD": "4.6639"},
        }
        with patch.object(s, "fetch_from_all_sources", return_value=([today_quote], [])), \
             patch.object(s, "generate_chart", return_value=(stale_chart_meta, b"\x89PNGmock")):
            res = s.resolve_daily_report(
                report_date=date(2026, 12, 28),
                chart_script=Path("fx_daily_chart.py"),
                recipients=SAMPLE_RECIPIENTS,
                max_wait_seconds=0,
            )
        self.assertEqual(res["mode"], "trading")
        self.assertIsNone(res["pngBase64"])
        self.assertIn("报价日期：2026-12-28。", res["htmlBody"])
        self.assertIn("走势图未生成", res["htmlBody"])
        self.assertNotIn("cid:fx-chart", res["htmlBody"])

    def test_valid_closed_day_formatting_and_mime_structure(self):
        old_quote = s.FXQuote(
            quote_date=date(2026, 12, 25),
            source_id="chinamoney",
            source_label="中国货币网人民币汇率中间价",
            source_url=s.CHINAMONEY_PAGE_URL,
            rates_per_unit={
                "AUD": Decimal("4.3628"),
                "JPY": Decimal("0.041342"),
                "USD": Decimal("6.7004"),
                "CAD": Decimal("4.6639"),
            },
        )
        chart_meta = {
            "source": s.safe_range_url(date(2026, 12, 26)),
            "first_quote_date": "2026-09-28",
            "last_quote_date": "2026-12-25",
            "trading_days": 60,
            "rates_per_unit": {"AUD": "4.3628", "JPY": "0.041342", "USD": "6.7004", "CAD": "4.6639"},
        }
        png_data = b"\x89PNG\r\n\x1a\nmock"
        with patch.object(s, "fetch_from_all_sources", return_value=([old_quote], [])), \
             patch.object(s, "generate_chart", return_value=(chart_meta, png_data)):
            res = s.resolve_daily_report(
                report_date=date(2026, 12, 26),
                chart_script=Path("fx_daily_chart.py"),
                recipients=SAMPLE_RECIPIENTS,
                max_wait_seconds=0,
            )
        msg = s.build_mime_message(res, sender_email=SAMPLE_SENDER)
        self.assertEqual(msg.get_content_type(), "multipart/related")
        parts = msg.get_payload()
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].get_content_type(), "multipart/alternative")
        img_part = parts[1]
        self.assertEqual(img_part.get_content_type(), "image/png")
        self.assertEqual(img_part["Content-ID"], "<fx-chart>")
        self.assertIn("inline", img_part["Content-Disposition"])
        self.assertIn("fx-rates-3months-2026-12-26.png", img_part["Content-Disposition"])
        self.assertEqual(img_part.get_payload(decode=True), png_data)

    def test_parse_imap_special_mailboxes_handles_localized_names(self):
        lines = [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
            b'(\\All \\HasNoChildren) "/" "[Gmail]/&U49bd93q-"',
            b'(\\HasNoChildren \\Sent) "/" "[Gmail]/&XfJT0ZAB-"',
        ]
        parsed = s._parse_imap_special_mailboxes(lines)
        self.assertEqual(parsed["\\All"], '"[Gmail]/&U49bd93q-"')
        self.assertEqual(parsed["\\Sent"], '"[Gmail]/&XfJT0ZAB-"')

    def test_smtp_imap_duplicate_skips_send(self):
        payload = {
            "reportDate": "2026-12-26",
            "to": SAMPLE_RECIPIENTS,
            "subject": "澳元、日元、美元、加元兑人民币｜2026-12-26",
            "textBody": "t",
            "htmlBody": "<p>t</p>",
            "pngBase64": None,
            "pngFilename": None,
        }
        encoded_subj = Header(payload["subject"], "utf-8").encode()
        raw_hdr = f"Subject: {encoded_subj}\r\nMessage-ID: <abc@example.com>\r\n\r\n".encode("ascii")

        mock_imap = MagicMock()
        mock_imap.__enter__.return_value = mock_imap
        mock_imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"'])
        mock_imap.select.return_value = ("OK", [b"1"])
        mock_imap.uid.side_effect = [
            ("OK", [b"42"]),
            ("OK", [(b"42 (BODY[HEADER.FIELDS (SUBJECT MESSAGE-ID)] {80}", raw_hdr)]),
        ]

        with patch.object(s.imaplib, "IMAP4_SSL", return_value=mock_imap), \
             patch.object(s.smtplib, "SMTP_SSL") as mock_smtp:
            result = s.dispatch_via_gmail_smtp_imap(payload, SAMPLE_SENDER, "abcdabcdabcdabcd")
        self.assertEqual(result["status"], "skipped_duplicate")
        mock_smtp.assert_not_called()

    def test_missing_recipients_raises_when_not_dry_run(self):
        with patch.dict(s.os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                s.main(["--date", "2026-12-26", "--skip-wait"])

    def test_safe_lag_supplement_appends_today_official_quote(self):
        import fx_daily_chart as chart
        from datetime import timedelta

        start = date(2026, 9, 30)
        mock_quotes = {}
        d = start
        while d <= date(2026, 12, 29):
            if d.weekday() < 5:
                mock_quotes[d] = (Decimal("4.3577"), Decimal("0.041174"), Decimal("6.7002"), Decimal("4.6621"))
            d += timedelta(days=1)

        supplement = {
            "date": "2026-12-30",
            "source_short": "中国货币网",
            "rates_per_unit": {"AUD": "4.3458", "JPY": "0.041133", "USD": "6.6998", "CAD": "4.6424"},
        }
        with patch.object(chart, "fetch_safe_history", return_value=(chart.SOURCE + "?startDate=2026-09-30&endDate=2026-12-30", dict(mock_quotes))):
            meta, png_bytes = chart.build_chart(date(2026, 12, 30), supplement=supplement)

        self.assertTrue(png_bytes.startswith(b"\x89PNG"))
        self.assertTrue(meta["supplemented"])
        self.assertEqual(meta["history_backend"], "safe")
        self.assertEqual(meta["last_quote_date"], "2026-12-30")
        self.assertEqual(meta["rates_per_unit"], supplement["rates_per_unit"])

    def test_safe_conflict_with_supplement_raises(self):
        import fx_daily_chart as chart

        quotes = {
            date(2026, 12, 30): (Decimal("4.3500"), Decimal("0.041100"), Decimal("6.7000"), Decimal("4.6400"))
        }
        supplement = {
            "date": "2026-12-30",
            "source_short": "中国货币网",
            "rates_per_unit": {"AUD": "4.3458", "JPY": "0.041133", "USD": "6.6998", "CAD": "4.6424"},
        }
        with self.assertRaises(ValueError):
            chart.apply_supplement_quote(quotes, date(2026, 12, 30), supplement)

    def test_resolve_daily_report_supplements_when_safe_lags(self):
        today_quote = s.FXQuote(
            quote_date=date(2026, 12, 30),
            source_id="chinamoney",
            source_label="中国货币网人民币汇率中间价",
            source_url=s.CHINAMONEY_PAGE_URL,
            rates_per_unit={
                "AUD": Decimal("4.3458"),
                "JPY": Decimal("0.041133"),
                "USD": Decimal("6.6998"),
                "CAD": Decimal("4.6424"),
            },
        )
        lagging_meta = {
            "source": s.safe_range_url(date(2026, 12, 30)),
            "history_backend": "safe",
            "supplemented": False,
            "first_quote_date": "2026-09-30",
            "last_quote_date": "2026-12-29",
            "trading_days": 60,
            "rates_per_unit": {"AUD": "4.3577", "JPY": "0.041174", "USD": "6.7002", "CAD": "4.6621"},
        }
        supplemented_meta = {
            "source": s.safe_range_url(date(2026, 12, 30)),
            "history_backend": "safe",
            "supplemented": True,
            "first_quote_date": "2026-09-30",
            "last_quote_date": "2026-12-30",
            "trading_days": 61,
            "rates_per_unit": {"AUD": "4.3458", "JPY": "0.041133", "USD": "6.6998", "CAD": "4.6424"},
        }

        def fake_generate_chart(report_date, script_path, supplement=None):
            if supplement is None:
                return lagging_meta, b"\x89PNGold"
            return supplemented_meta, b"\x89PNGnew"

        with patch.object(s, "fetch_from_all_sources", return_value=([today_quote], [])), \
             patch.object(s, "generate_chart", side_effect=fake_generate_chart):
            res = s.resolve_daily_report(
                report_date=date(2026, 12, 30),
                chart_script=Path("fx_daily_chart.py"),
                recipients=SAMPLE_RECIPIENTS,
                max_wait_seconds=0,
            )

        self.assertEqual(res["mode"], "trading")
        self.assertEqual(base64.b64decode(res["pngBase64"]), b"\x89PNGnew")
        self.assertIn('<img src="cid:fx-chart"', res["htmlBody"])
        self.assertIn("中国货币网人民币汇率中间价", res["htmlBody"])
        self.assertIn("国家外汇管理局人民币汇率查询", res["htmlBody"])
        self.assertNotIn("走势图未生成", res["htmlBody"])


if __name__ == "__main__":
    unittest.main()

