import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
import send_email_report as report
import news_tagging as tagging
from daily_report_fixtures import WINDOW


class SummaryFormattingTests(unittest.TestCase):
    def test_shutdown_valuation_does_not_imply_investment_enthusiasm(self):
        rows = [{
            "网站": "TechCrunch", "链接": "https://techcrunch.com/shutdown",
            "标题(中文)": "Anything融资估值一亿美元后关闭产品", "标题(英文)": "Anything shuts down after $100M valuation",
            "AI摘要(中文)": "关闭产品，原投资者曾参投。", "AI摘要(英文)": "Product shuts down after earlier funding.",
            "标签": "Funding, M&A",
            "email_report_metadata": {"status": "ok", "decision": {
                "news_category": "AI_NEWS", "sector": "AI_APPLICATION", "topic": "INDUSTRY_INSIGHT"}},
        }]
        before = json.dumps(rows, ensure_ascii=False)
        zh = report.generate_core_insight(rows, "日报")
        en = report.generate_core_insight(rows, "Daily Report", "en")
        self.assertIn("AI动态 1 篇", zh)
        self.assertIn("AI News: 1", en)
        self.assertIn("TechCrunch", zh)
        self.assertIn("不是融资或并购事件数", zh)
        self.assertNotIn("投资热度", zh)
        self.assertNotIn("积极态度", zh)
        self.assertNotIn("Anything", zh + en)
        self.assertNotIn("enthusiasm", en)
        self.assertNotIn("Funding:", en)
        self.assertEqual(before, json.dumps(rows, ensure_ascii=False))

    def test_overview_counts_articles_once_and_missing_metadata_is_unclassified(self):
        rows = [
            {"网站": "TechCrunch", "AI摘要(英文)": "Company A raised funds. Company B raised funds.",
             "email_report_metadata": json.dumps({"status": "ok", "decision": {
                 "news_category": "FUNDING", "sector": "AI", "topic": "CAPITAL"}})},
            {"网站": "TechCrunch", "标签": "M&A"},
        ]
        text = report.generate_core_insight(rows, "Daily Report", "en")
        self.assertIn("2 articles from TechCrunch", text)
        self.assertIn("Funding: 1", text)
        self.assertIn("Classification pending: 1", text)
        self.assertNotIn("Investment & M&A:", text)
        self.assertEqual("No matching articles in this edition.", report.generate_core_insight([], "Daily Report", "en"))

    def test_funding_roundup_keeps_each_company_in_one_bullet(self):
        companies = [
            "Qisuan Guangqi完成超5亿元人民币天使阶段融资，累计融资接近10亿元。公司开发用于AI工作负载的光子计算芯片，资金将用于芯片研发、电子系统集成及AI部署软件。",
            "广象科技（Sunrising AI）完成数亿元人民币Pre-A轮融资，由春华资本领投。公司开发可适应生产现场变化的工业机器人及配套软件，Phi-Bot X1已在汽车制造的检测和物料搬运场景进行产线验证并获得商业订单。",
            "印度工业AI公司Ripik.ai完成1400万美元B轮融资，由Gaja Capital领投，Accel和Force Ventures跟投。",
        ]
        row = {"标题(中文)": "创业融资新闻", "网站": "TechStartups",
               "AI摘要(中文)": "\n".join("- " + company for company in companies)}
        self.assertEqual(companies, report.format_summary_as_points(row["AI摘要(中文)"]))
        markdown = report.build_mna_digest_list_markdown([row], "日报")
        for company in companies:
            self.assertIn("- " + company, markdown)
        self.assertNotIn("\n- 公司开发", markdown)

    def test_all_companies_survive_without_five_point_or_short_sentence_limits(self):
        companies = [f"项目{i}融资。" for i in range(8)]
        self.assertEqual(companies, report.format_summary_as_points("\n".join(companies)))

    def test_paragraph_punctuation_numbers_and_english_names_are_preserved(self):
        paragraph = "2026年Ripik.ai融资1400万美元。增长1.5%。"
        self.assertEqual([paragraph], report.format_summary_as_points(paragraph))
        english = "Ripik.ai raised $14 million. Gaja Capital led the round."
        self.assertEqual([english], report.format_summary_as_points("- " + english))
        self.assertEqual([], report.format_summary_as_points("\n- \n• "))


class EmailReportSelectionTests(unittest.TestCase):
    def setUp(self):
        self.args = report.build_runtime_args(hours=24, limit=1000, dry_run=True)
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = WINDOW
        for mocked in (
            patch.object(report, "resolve_mysql_config", return_value={"table": "ai_news"}),
            patch.object(report, "connect_ai_news_mysql", return_value=self.connection),
            patch.object(report, "has_metadata_column", return_value=True),
            patch.object(report, "pymysql", MagicMock()),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)
        capture = contextlib.redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def stored_row(self, title, included=True, **decision_overrides):
        row = {
            "title_zh": title, "website": "TechCrunch", "url": "https://example.com/" + title,
            "publish_date": "2026-11-14", "content_full": "The company develops enterprise software.",
            "ai_summary_zh": "- 企业软件行业动态。", "ai_summary_en": "- Enterprise software news.",
            "tags": "Industry Insight, " + (tagging.INCLUDE_TAG if included else tagging.EXCLUDE_TAG),
        }
        decision = {
            "included": included, "industry": "SOFTWARE_SAAS" if included else "NON_IT",
            "topic": "INDUSTRY_INSIGHT" if included else "UNRELATED", "confidence": "high",
            "evidence": row["content_full"], **decision_overrides,
        }
        row[tagging.METADATA_COLUMN] = json.dumps({
            "version": tagging.VERSION, "status": "ok", "decision": decision,
            "source_hash": tagging.source_hash(tagging.report_row(row)),
        })
        return row

    def test_industry_news_without_capital_keywords_matches_global_daily_selection(self):
        self.cursor.fetchall.return_value = [self.stored_row("软件行业动态"), self.stored_row("非IT新闻", False)]
        with patch("azure_ai._call_azure_openai", side_effect=AssertionError("筛选不得调用AI")):
            selected = report.fetch_invest_mna_news(self.args)
        candidates = [
            {**tagging.report_row(row), tagging.METADATA_COLUMN: row[tagging.METADATA_COLUMN], "news_id": row.get("id")}
            for row in self.cursor.fetchall.return_value
        ]
        self.assertEqual(tagging.filter_tagged_news(candidates)[0], selected)
        self.assertEqual(["软件行业动态"], [row["标题(中文)"] for row in selected])
        query, params = self.cursor.execute.call_args.args
        self.assertIn("TRIM(website) IN", query)
        self.assertEqual([WINDOW["window_start"], WINDOW["window_end"], *report.DAILY_WEBSITE_ALLOWLIST], params)
        self.assertNotIn("LIKE", query.upper())
        self.assertNotIn("LIMIT", query.upper())
        self.assertIn("publish_date < %s", query)
        self.assertEqual((1,), self.cursor.execute.call_args_list[0].args[1])
        self.connection.close.assert_called_once()

    def test_limit_applies_after_classification(self):
        self.args.limit = 1
        self.cursor.fetchall.return_value = [
            self.stored_row("非IT新闻", False), self.stored_row("应收录"), self.stored_row("超过上限"),
        ]
        self.assertEqual(["应收录"], [row["标题(中文)"] for row in report.fetch_invest_mna_news(self.args)])

    def test_pending_classification_blocks_sending_instead_of_empty_notice(self):
        pending = self.stored_row("待审核")
        pending[tagging.METADATA_COLUMN] = None
        self.cursor.fetchall.return_value = [pending]
        with patch.object(report, "send_digest_email") as send:
            self.assertEqual(1, report.run_email_report(self.args))
        send.assert_not_called()

    def test_missing_metadata_column_stops_query_and_closes_connection(self):
        with patch.object(report, "has_metadata_column", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "backfill_news_tags"):
                report.fetch_invest_mna_news(self.args)
        self.cursor.execute.assert_not_called()
        self.connection.close.assert_called_once()

    def test_mixed_roundup_reuses_the_shared_extracted_summaries(self):
        entries = [{"name": "Acme", "industry": "SOFTWARE_SAAS",
                    "evidence": "The company develops enterprise software.",
                    "summary_zh": "Acme提供企业软件。", "summary_en": "Acme develops enterprise software."}]
        row = self.stored_row("行业汇总", industry="MIXED", relevant_items=entries)
        self.cursor.fetchall.return_value = [row]
        selected = report.fetch_invest_mna_news(self.args)
        self.assertEqual("Acme提供企业软件。", selected[0]["AI摘要(中文)"])
        self.assertEqual(entries, selected[0]["汇总提取条目"])


class EmptyEmailReportTests(unittest.TestCase):
    def setUp(self):
        self.args = report.build_runtime_args(dry_run=False)
        self.args.daily_window = dict(WINDOW)
        self.args.daily_delivery = {"total": 1, "accepted": 1}
        for mocked in (
            patch.dict("os.environ", {"NEWS_DASHBOARD_URL": "https://dashboard.example/dashboard/"}),
            patch.object(report, "resolve_mysql_config", return_value={}),
            patch.object(report, "connect_ai_news_mysql", return_value=MagicMock()),
            patch.object(report.daily_snapshot, "save_publication"),
            patch.object(report.daily_snapshot, "record_delivery"),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)
        capture = contextlib.redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def test_empty_results_send_a_notice(self):
        with patch.object(report, "fetch_invest_mna_news", return_value=[]), patch.object(
            report, "email_enabled", return_value=True
        ), patch.object(report, "send_digest_email", return_value=True) as send:
            self.assertEqual(0, report.run_email_report(self.args))
        send.assert_called_once_with([], "日报", self.args)

    def test_empty_dry_run_does_not_load_email_config_or_send(self):
        self.args.dry_run = True
        with patch.object(report, "fetch_invest_mna_news", return_value=[]), patch.object(
            report, "email_enabled"
        ) as configured, patch.object(report, "send_digest_email") as send:
            self.assertEqual(0, report.run_email_report(self.args))
        configured.assert_not_called()
        send.assert_not_called()

    def test_empty_notice_send_failure_is_reported(self):
        with patch.object(report, "fetch_invest_mna_news", return_value=[]), patch.object(
            report, "email_enabled", return_value=True
        ), patch.object(report, "send_digest_email", return_value=False):
            self.assertEqual(1, report.run_email_report(self.args))

    def test_database_failure_does_not_send_a_no_news_notice(self):
        with patch.object(report, "fetch_invest_mna_news", side_effect=RuntimeError("unavailable")), patch.object(
            report, "send_digest_email"
        ) as send:
            self.assertEqual(1, report.run_email_report(self.args))
        send.assert_not_called()

    def test_empty_notice_is_bilingual_and_has_no_generated_insights(self):
        with patch.object(report, "generate_core_insight") as insights:
            chinese = report.build_mna_digest_list_markdown([], "日报")
            english = report.build_mna_digest_list_markdown([], "Daily", "en")
        insights.assert_not_called()
        self.assertIn("AI领域并购资讯监控日报", chinese)
        self.assertIn("共0条AI/投资/并购相关新闻", chinese)
        self.assertIn("本期暂无符合条件", chinese)
        self.assertIn("AI M&A Intelligence Monitor Daily", english)
        self.assertIn("0 AI/Investment/M&A related news items", english)
        self.assertIn("No matching", english)


if __name__ == "__main__":
    unittest.main()
