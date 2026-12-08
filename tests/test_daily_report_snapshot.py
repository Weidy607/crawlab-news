import contextlib
import hashlib
import html
import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
import daily_report_snapshot as snapshot
import send_email_report as original
import send_all_sources_email_report as global_report
from daily_report_fixtures import WINDOW


class Cursor:
    def __init__(self, db):
        self.cursor = db.cursor()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cursor.close()

    def execute(self, query, args):
        return self.cursor.execute(query.replace("%s", "?"), args)


class Connection:
    """Exercise actual INSERT/UPDATE and commit/rollback using an isolated DB."""
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""CREATE TABLE news_daily_report_runs (
            id TEXT PRIMARY KEY, report_type TEXT, report_date TEXT, generated_at TEXT,
            item_count INTEGER, snapshot_hash TEXT, snapshot_json TEXT,
            delivery_status TEXT, delivery_json TEXT)""")

    def cursor(self): return Cursor(self.db)
    def commit(self): self.db.commit()
    def rollback(self): self.db.rollback()
    def close(self): pass  # Keep the fixture available for post-send assertions.


class DailyPublicationTests(unittest.TestCase):
    def setUp(self):
        self.connection = Connection()
        self.addCleanup(self.connection.db.close)
        self.rows = [{
            "news_id": 41, "网站": "TechCrunch", "链接": "https://techcrunch.com/example",
            "标题(中文)": "【验收样例】软件融资", "标题(英文)": "Acceptance fixture: software funding",
            "发布日期": "2026-12-05", "完整内容": "PRIVATE FULL ARTICLE NEVER PUBLISHED",
            "AI摘要(中文)": "- 软件公司融资500万美元。\n- 用于产品研发。",
            "AI摘要(英文)": "- The software company raised $5 million.\n- For product development.",
            "email_report_metadata": {"status": "ok", "decision": {"news_category": "FUNDING", "sector": "ENTERPRISE_SOFTWARE", "topic": "CAPITAL"}},
        }]
        self.smtp = MagicMock()
        self.smtp.return_value.__enter__.return_value.send_message.return_value = {}
        config = {"smtp_user": "sender@example.com", "smtp_pass": "test-only", "smtp_server": "smtp.example.com", "smtp_port": 465}
        for mocked in (
            patch.dict("os.environ", {"NEWS_DASHBOARD_URL": "https://dashboard.example/dashboard/#/news-monitoring"}),
            patch.object(original, "resolve_mysql_config", return_value={}),
            patch.object(original, "connect_ai_news_mysql", return_value=self.connection),
            patch.object(original, "resolve_email_config", return_value=config),
            patch.object(original, "email_enabled", return_value=True),
            patch.object(original, "get_recipients_by_language", return_value={"zh": [{"email": "zh@example.com"}], "en": [{"email": "en@example.com"}]}),
            patch.object(original.smtplib, "SMTP_SSL", self.smtp),
            patch.object(original, "fetch_invest_mna_news", side_effect=lambda args: self.rows),
            patch.object(global_report, "fetch_news", side_effect=lambda args: self.rows),
            patch.object(global_report, "filter_tagged_news", side_effect=lambda rows: (rows, [])),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)
        capture = contextlib.redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.args = original.build_runtime_args(dry_run=False)
        self.args.daily_window = dict(WINDOW)
        self.args.send = True
        self.args.limit = 0
        self.args.output = str(Path(__file__).resolve().parents[1] / "output" / "daily-snapshot-tests" / "preview.html")

    def run_report(self, kind):
        self.args.limit = 1000 if kind == "original" else 0
        module = original if kind == "original" else global_report
        return module.run_email_report(self.args)

    def stored(self):
        return self.connection.db.execute("SELECT id, snapshot_hash, snapshot_json, delivery_status, delivery_json FROM news_daily_report_runs ORDER BY rowid").fetchall()

    def test_both_daily_types_freeze_bilingual_content_and_use_exact_stored_email_html(self):
        for kind in ("original", "global"):
            with self.subTest(kind=kind):
                self.assertEqual(0, self.run_report(kind))
                report_id, digest, raw, status, delivery = self.stored()[-1]
                payload = json.loads(raw)
                self.assertEqual(kind, payload["reportType"])
                self.assertEqual("sent", status)
                self.assertEqual(2, json.loads(delivery)["accepted"])
                self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), digest)
                self.assertEqual(41, payload["items"][0]["newsId"])
                self.assertEqual(["软件公司融资500万美元。", "用于产品研发。"], payload["items"][0]["summary"]["zh"])
                self.assertEqual("FUNDING", payload["items"][0]["category"])
                self.assertEqual(WINDOW["window_start"], payload["windowStart"])
                self.assertNotIn("PRIVATE FULL ARTICLE", raw)
                self.assertNotIn("zh@example.com", raw)
                self.assertNotIn("test-only", raw)
                messages = self.smtp.return_value.__enter__.return_value.send_message.call_args_list[-2:]
                for language, call in zip(("zh", "en"), messages):
                    body = call.args[0].get_payload()[0].get_payload(decode=True).decode("utf-8")
                    self.assertEqual(payload["emailHtml"][language], body)
                    if kind == "original":
                        self.assertNotIn(report_id, body)
                        self.assertNotIn("item=item-0001", body)
                        self.assertIn("## 核心洞察" if language == "zh" else "## Key Insights",
                                      original.build_mna_digest_list_markdown(self.rows, "日报", language))
                        period = "Daily Report" if language == "en" else "日报"
                        title = original.report_title(period, language)
                        self.assertEqual(title, payload["title"][language])
                        self.assertIn(title, html.unescape(body))
                        self.assertTrue(str(call.args[0]["Subject"]).startswith(title + " - "))
                        self.assertIn(payload["intro"][language], html.unescape(body))
                    else:
                        self.assertIn(report_id, body)
                        self.assertIn("item=item-0001", body)
                self.assertNotIn("daily_item_url", self.rows[0])  # No mutation of fetched rows.
        self.assertNotEqual(self.stored()[0][0], self.stored()[1][0])

    def test_same_day_rerun_creates_new_edition_without_changing_previous_content(self):
        self.assertEqual(0, self.run_report("global"))
        before = self.stored()[0]
        self.rows[0]["AI摘要(中文)"] = "后续变更，不应影响已发日报。"
        self.assertEqual(0, self.run_report("global"))
        self.assertEqual(before, self.stored()[0])
        self.assertNotEqual(before[0], self.stored()[1][0])

    def test_automatic_delivery_marker_survives_prepared_to_sent_without_changing_email(self):
        self.args._automatic_recovery = True
        def accepted(message):
            _, _, _, status, delivery = self.stored()[0]
            self.assertEqual("prepared", status)
            self.assertTrue(json.loads(delivery)["automaticRecovery"])
            return {}
        self.smtp.return_value.__enter__.return_value.send_message.side_effect = accepted
        self.assertEqual(0, self.run_report("original"))
        _, _, raw, status, delivery = self.stored()[0]
        self.assertEqual("sent", status)
        self.assertTrue(json.loads(delivery)["automaticRecovery"])
        self.assertNotIn("automaticRecovery", raw)

    def test_both_reports_reject_untranslated_titles_before_storage_or_smtp(self):
        for kind in ("original", "global"):
            for language, bad_title in (("中文", "English source title"), ("中文", ""),
                                        ("中文", "OpenAI's annualized 收入 报告edly hovers at $50B"),
                                        ("英文", "纯中文标题")):
                with self.subTest(kind=kind, language=language, title=bad_title):
                    with patch.dict(self.rows[0], {f"标题({language})": bad_title}):
                        self.assertEqual(1, self.run_report(kind))
                    self.assertEqual([], self.stored())
                    self.smtp.assert_not_called()

    def test_both_reports_block_missing_or_wrong_language_summaries_before_storage_or_smtp(self):
        for kind in ("original", "global"):
            for publish_only in (False, True):
                self.args.publish_only = publish_only
                for language, bad_summary in (("中文", "English source summary."),
                                              ("英文", "这是尚未翻译的中文摘要。"),
                                              ("英文", ""), ("中文", "")):
                    with self.subTest(kind=kind, publish_only=publish_only, language=language, value=bad_summary):
                        with patch.dict(self.rows[0], {f"AI摘要({language})": bad_summary}):
                            self.assertEqual(1, self.run_report(kind))
                        self.assertEqual([], self.stored())
                        self.smtp.assert_not_called()

    def test_entity_decoding_is_shared_by_snapshot_and_email(self):
        self.rows[0]["标题(英文)"] = "OpenAI&#8217;s revenue"
        self.assertEqual(0, self.run_report("original"))
        payload = json.loads(self.stored()[0][2])
        self.assertEqual("OpenAI’s revenue", payload["items"][0]["title"]["en"])
        self.assertIn("OpenAI’s revenue", payload["emailHtml"]["en"])

    def test_publish_only_saves_real_edition_without_smtp_or_recipient_configuration(self):
        self.args.send = False
        self.args.publish_only = True
        with patch.object(original, "email_enabled", side_effect=AssertionError("publish-only must not check email configuration")), patch.object(
            original, "get_recipients_by_language", side_effect=AssertionError("publish-only must not load recipients")
        ):
            self.assertEqual(0, self.run_report("global"))
        self.smtp.assert_not_called()
        report_id, digest, raw, status, delivery = self.stored()[0]
        self.assertEqual("not_sent", status)
        self.assertFalse(json.loads(delivery)["attempted"])
        self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), digest)
        payload = json.loads(raw)
        self.assertEqual(41, payload["items"][0]["newsId"])
        self.assertIn(report_id, payload["emailHtml"]["zh"])
        self.assertEqual(1, len(payload["items"]))

    def test_publish_only_cannot_publish_preview_demo_json_or_send(self):
        self.args.send = False
        self.args.publish_only = True
        for flag, value in (("dry_run", True), ("demo", True), ("input_json", "sample.json"), ("send", True)):
            with self.subTest(flag=flag), patch.object(self.args, flag, value, create=True):
                self.assertEqual(1, self.run_report("global"))
        self.assertEqual([], self.stored())
        self.smtp.assert_not_called()

    def test_original_publish_only_saves_original_scope_without_mail_configuration(self):
        self.args.publish_only = True
        with patch.object(original, "email_enabled", side_effect=AssertionError("No mail configuration")), patch.object(
            original, "get_recipients_by_language", side_effect=AssertionError("No recipients")
        ), patch("azure_ai._call_azure_openai", side_effect=AssertionError("No generation AI")):
            self.assertEqual(0, self.run_report("original"))
        self.smtp.assert_not_called()
        report_id, digest, raw, status, delivery = self.stored()[0]
        payload = json.loads(raw)
        self.assertEqual("original", payload["reportType"])
        self.assertEqual("not_sent", status)
        self.assertFalse(json.loads(delivery)["attempted"])
        self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), digest)
        self.assertEqual(41, payload["items"][0]["newsId"])
        self.assertNotIn(report_id, payload["emailHtml"]["zh"])
        self.assertNotIn(report_id, payload["emailHtml"]["en"])
        self.assertIn("核心洞察", payload["emailHtml"]["zh"])
        self.assertIn("AI并购新闻摘要", payload["emailHtml"]["zh"])

    def test_original_publish_only_rejects_dry_run_before_fetch(self):
        self.args.publish_only = True
        self.args.dry_run = True
        with patch.object(original, "fetch_invest_mna_news", side_effect=AssertionError("Must reject before fetching")):
            self.assertEqual(1, self.run_report("original"))
        self.assertEqual([], self.stored())
        self.smtp.assert_not_called()

    def test_original_publish_only_storage_failure_never_calls_smtp(self):
        self.args.publish_only = True
        self.connection.db.execute("DROP TABLE news_daily_report_runs")
        self.assertEqual(1, self.run_report("original"))
        self.smtp.assert_not_called()

    def test_original_publish_only_cli_is_explicit_and_preserves_send_default(self):
        self.assertTrue(original.parse_args(["--publish-only"]).publish_only)
        self.assertFalse(original.parse_args([]).publish_only)
        self.assertFalse(original.build_runtime_args().publish_only)

    def test_publication_insert_cannot_claim_email_was_sent(self):
        with self.assertRaises(ValueError):
            snapshot.save_publication(self.connection, {}, {}, initial_status="sent")
        self.assertEqual([], self.stored())

    def test_publish_only_storage_failure_never_falls_through_to_smtp(self):
        self.args.send = False
        self.args.publish_only = True
        self.connection.db.execute("DROP TABLE news_daily_report_runs")
        self.assertEqual(1, self.run_report("global"))
        self.smtp.assert_not_called()

    def test_preview_after_send_does_not_reuse_old_links_or_write_or_send(self):
        self.assertEqual(0, self.run_report("global"))
        self.args.dry_run = True
        self.smtp.reset_mock()
        self.assertEqual(0, self.run_report("global"))
        self.assertEqual(1, len(self.stored()))
        self.smtp.assert_not_called()
        self.assertNotIn("reportId=", Path(self.args.output).read_text(encoding="utf-8"))

    def test_insert_failure_blocks_smtp(self):
        self.connection.db.execute("DROP TABLE news_daily_report_runs")
        for kind in ("original", "global"):
            self.assertEqual(1, self.run_report(kind))
        self.smtp.assert_not_called()

    def test_invalid_or_missing_dashboard_link_blocks_smtp_and_storage(self):
        for value in ("", "javascript:alert(1)", "https://user:secret@example.com", "https://example.com/?token=private"):
            with self.subTest(value=value), patch.dict("os.environ", {"NEWS_DASHBOARD_URL": value}):
                self.assertEqual(1, self.run_report("global"))
                self.assertEqual([], self.stored())
        self.smtp.assert_not_called()

    def test_partial_refusal_and_uncertain_delivery_are_not_reported_as_sent(self):
        smtp_instance = self.smtp.return_value.__enter__.return_value
        for kind in ("original", "global"):
            smtp_instance.send_message.side_effect = [{}, {"en@example.com": (550, "refused")}]
            self.assertEqual(1, self.run_report(kind))
            self.assertEqual("partial", self.stored()[-1][3])
            smtp_instance.send_message.side_effect = [{}, TimeoutError("unknown after DATA")]
            self.assertEqual(1, self.run_report(kind))
            self.assertEqual("uncertain", self.stored()[-1][3])

    def test_report_links_preserve_path_and_use_hash_router(self):
        for base in ("https://example.com/dashboard/", "https://example.com/dashboard/#/news-monitoring?lang=en"):
            url = snapshot.report_url("id", "item-0001", base)
            self.assertEqual("/dashboard/", urlsplit(url).path)
            query = parse_qs(urlsplit(urlsplit(url).fragment).query)
            self.assertEqual(["id"], query["reportId"])
            self.assertEqual(["item-0001"], query["item"])


if __name__ == "__main__":
    unittest.main()
