import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
import news_tagging as tagging
import send_all_sources_email_report as report
import backfill_news_tags as backfill
from news.pipelines import TechCrunchMySQLPipeline
from daily_report_fixtures import WINDOW


class NewsTaggingTests(unittest.TestCase):
    def row(self):
        return {"网站": "TechCrunch", "标题(英文)": "Acme funding", "链接": "https://example.com/acme",
                "完整内容": "Acme sells enterprise software and raised $5 million.",
                "AI摘要(中文)": "- Acme提供企业软件，融资500万美元。", "标签": "Other"}

    def decision(self, **overrides):
        return {"id": 0, "industry": "SOFTWARE_SAAS", "topic": "CAPITAL", "confidence": "high",
                "news_category": "FUNDING", "sector": "ENTERPRISE_SOFTWARE",
                "evidence": self.row()["完整内容"], "reason": "企业软件融资",
                "tags": ["Enterprise Software", "Funding"], **overrides}

    def classify(self, row=None, **overrides):
        row = dict(row or self.row())
        call = MagicMock(return_value=json.dumps({"items": [self.decision(**overrides)]}, ensure_ascii=False))
        tags, metadata = tagging.classify_news_for_storage(row, call)
        row.update(标签=tags, **{tagging.METADATA_COLUMN: json.dumps(metadata, ensure_ascii=False)})
        return row, metadata, call

    def test_ingestion_saves_authoritative_tags_without_three_tag_cap(self):
        tags = ["AI", "Funding", "M&A", "Cloud Computing", "Enterprise Software"]
        row, metadata, call = self.classify(tags=tags)
        self.assertEqual("ok", metadata["status"])
        self.assertEqual(tags + [tagging.INCLUDE_TAG], tagging.tag_tokens(row["标签"]))
        kept, reviews = tagging.filter_tagged_news([row])
        self.assertEqual([row], kept)
        self.assertEqual("database_tags", reviews[0]["selection"])
        call.assert_called_once()

    def test_invalid_tag_enum_is_returned_to_model_for_one_bounded_correction(self):
        row = self.row()
        provider = MagicMock(side_effect=[
            json.dumps({"items": [self.decision(tags=["Invented Tag"])]}),
            json.dumps({"items": [self.decision(tags=["Enterprise Software", "Funding"])]}),
        ])
        tags, metadata = tagging.classify_news_for_storage(row, provider)
        self.assertEqual("ok", metadata["status"])
        self.assertEqual(2, provider.call_count)
        self.assertNotIn("Invented Tag", tags)
        self.assertIn("tags须为非空数组", provider.call_args.args[0][0]["content"])

    def test_repeated_invalid_tag_enum_remains_pending_without_fabricated_tags(self):
        provider = MagicMock(return_value=json.dumps({"items": [self.decision(tags=["Invented Tag"])]}))
        tags, metadata = tagging.classify_news_for_storage(self.row(), provider)
        self.assertEqual("pending", metadata["status"])
        self.assertEqual(2, provider.call_count)
        self.assertIn(tagging.PENDING_TAG, tags)
        self.assertNotIn("Invented Tag", tags)

    def test_ingestion_sees_entire_article_including_tail(self):
        row = self.row()
        row["完整内容"] = "文章背景。" * 4000 + row["完整内容"]
        _, metadata, call = self.classify(row)
        material = call.call_args.args[0][1]["content"]
        self.assertIn("Acme sells enterprise software and raised $5 million.", material)
        self.assertGreater(len(material), 20000)
        self.assertEqual("ok", metadata["status"])

    def test_ai_category_is_persisted_and_reused_in_both_bilingual_reports(self):
        row, metadata, _ = self.classify(
            industry="AI", news_category="FUNDING", sector="AI_CHIPS",
            tags=["AI", "Semiconductor", "Funding", "Industry Insight"])
        self.assertEqual(tagging.TAXONOMY_VERSION, metadata["taxonomy_version"])
        self.assertEqual("FUNDING", metadata["decision"]["news_category"])
        with patch("azure_ai._call_azure_openai", side_effect=AssertionError("日报不能重新分类")):
            kept, _ = tagging.filter_tagged_news([row])
            for lang, labels in (("zh", ["融资动态", "AI芯片"]), ("en", ["Funding", "AI Chips"])):
                self.assertEqual(labels, tagging.report_category_labels(kept[0], lang))
                outputs = [report.build_report_markdown(kept, report.parse_args([]), lang),
                           report.render_news_item(1, kept[0], lang),
                           report.original.build_mna_digest_list_markdown(kept, "日报", lang),
                           report.original.build_email_html(kept, "日报", lang)]
                for output in outputs:
                    for label in labels:
                        self.assertIn(label, output)
                    self.assertNotIn(tagging.INCLUDE_TAG, output)
                    self.assertNotIn("Industry Insight", output)

    def test_ai_news_and_investment_are_selected_but_other_tech_news_is_not(self):
        for category, topic, included in (("AI_NEWS", "INDUSTRY_INSIGHT", True),
                                          ("INVESTMENT_MA", "CAPITAL", True),
                                          ("OTHER", "INDUSTRY_INSIGHT", False)):
            with self.subTest(category=category):
                row, metadata, _ = self.classify(news_category=category, topic=topic)
                self.assertEqual("ok", metadata["status"])
                self.assertEqual(included, metadata["decision"]["included"])
                kept, _ = tagging.filter_tagged_news([row])
                self.assertEqual(int(included), len(kept))

    def test_missing_multiple_or_inconsistent_categories_are_pending(self):
        for fields in ({"news_category": None}, {"news_category": ["FUNDING", "AI_NEWS"]},
                       {"sector": None}, {"sector": ["AI", "AI_CHIPS"]},
                       {"news_category": "AI_NEWS", "topic": "CAPITAL"},
                       {"news_category": "OTHER", "topic": "CAPITAL"}):
            with self.subTest(fields=fields):
                _, metadata, _ = self.classify(**fields)
                self.assertEqual("pending", metadata["status"])
        row, metadata, _ = self.classify()
        del metadata["decision"]["news_category"]
        del metadata["decision"]["sector"]
        row[tagging.METADATA_COLUMN] = metadata
        with self.assertRaisesRegex(RuntimeError, "停止发送"):
            tagging.filter_tagged_news([row])

    def test_legacy_rows_remain_readable_and_are_candidates_for_category_backfill(self):
        row, metadata, _ = self.classify()
        del metadata["taxonomy_version"]
        del metadata["decision"]["news_category"]
        del metadata["decision"]["sector"]
        row[tagging.METADATA_COLUMN] = json.dumps(metadata)
        self.assertEqual([row], tagging.filter_tagged_news([row])[0])
        self.assertEqual(["待补分类"], tagging.report_category_labels(row))
        db_row = {field: row.get(label, "") for field, label in tagging.FIELD_MAP.items()}
        db_row.update(id=10, **{tagging.METADATA_COLUMN: row[tagging.METADATA_COLUMN]})
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value.fetchall.return_value = [db_row]
        with patch.object(backfill, "has_metadata_column", return_value=True):
            self.assertEqual([db_row], backfill.fetch_candidates(connection, "ai_news", backfill.parse_args([])))

    def test_generated_summary_cannot_be_used_as_source_evidence_when_body_exists(self):
        row = {**self.row(), "完整内容": "The retailer sells cosmetics through livestream marketing.",
               "AI摘要(英文)": "Acme sells enterprise software and raised $5 million."}
        self.assertNotIn("raised $5 million", tagging.industry_context(row))
        self.assertIn("retailer sells cosmetics", tagging.industry_context(row))

    def test_old_ai_and_funding_tags_cannot_include_retail_marketing(self):
        row = {**self.row(), "标签": "AI,Funding", "完整内容": "消费品牌在直播中使用AI数字人做营销。"}
        row, metadata, _ = self.classify(row, industry="NON_IT", topic="UNRELATED", news_category="OTHER", sector="OTHER", evidence="消费品牌在直播中使用AI数字人做营销", tags=["E-commerce"])
        self.assertEqual(["E-commerce", tagging.EXCLUDE_TAG], tagging.tag_tokens(row["标签"]))
        self.assertFalse(metadata["decision"]["included"])
        self.assertEqual([], tagging.filter_tagged_news([row])[0])

    def test_mixed_roundup_uses_saved_project_summaries_and_keeps_source_unchanged(self):
        row = self.row()
        row["AI摘要(中文)"] = "- 药企融资8000万美元。\n- 电池公司完成融资。"
        projects = [{"name": "Acme", "industry": "SOFTWARE_SAAS", "evidence": row["完整内容"],
                     "summary_zh": "Acme提供企业软件，融资500万美元。", "summary_en": row["完整内容"]}]
        stored, metadata, _ = self.classify(row, industry="MIXED", relevant_items=projects)
        with patch("azure_ai._call_azure_openai", side_effect=AssertionError("email must be offline")) as ai:
            kept, _ = tagging.filter_tagged_news([stored])
            html = report.build_report_html(report.prepare_report_summaries(kept), report.parse_args([]))
        ai.assert_not_called()
        self.assertIn("500万美元", html)
        self.assertNotIn("8000万美元", html)
        self.assertEqual(row["AI摘要(中文)"], stored["AI摘要(中文)"])
        self.assertEqual(projects, metadata["decision"]["relevant_items"])

    def test_failed_or_uncertain_classification_is_pending_and_blocks_complete_report(self):
        cases = [MagicMock(return_value=""), MagicMock(side_effect=RuntimeError("content_filter")),
                 MagicMock(return_value=json.dumps({"items": [self.decision(confidence="low")]})),
                 MagicMock(return_value=json.dumps({"items": [self.decision(tags=[])]}))]
        for classify in cases:
            with self.subTest(classify=classify):
                row = self.row()
                tags, metadata = tagging.classify_news_for_storage(row, classify)
                self.assertIn(tagging.PENDING_TAG, tagging.tag_tokens(tags))
                self.assertEqual("pending", metadata["status"])
                row.update(标签=tags, **{tagging.METADATA_COLUMN: metadata})
                with self.assertRaisesRegex(RuntimeError, "停止发送以免漏报"):
                    tagging.filter_tagged_news([row])

    def test_old_labels_stale_source_and_contradictory_markers_cannot_silently_drop_news(self):
        stored, _, _ = self.classify()
        cases = [self.row(), {**stored, "完整内容": "公司更新融资金额。"},
                 {**stored, "标签": tagging.INCLUDE_TAG + "," + tagging.EXCLUDE_TAG},
                 {**stored, "标签": "AI, Funding, 非IT投研日报"}]
        for row in cases:
            with self.subTest(row=row), self.assertRaises(RuntimeError):
                tagging.filter_tagged_news([row])

    def test_pipeline_reclassifies_source_tags_and_preserves_all_industry_summaries(self):
        pipeline = TechCrunchMySQLPipeline({})
        spider = MagicMock(name="spider")
        spider.name = "eastmoney"
        data = {label: self.row().get(label, "") for label in tagging.FIELD_MAP.values()}
        data["完整内容(英文)"] = self.row()["完整内容"]
        data["标签"] = "AI,IPO"
        with patch.object(pipeline, "_enrich_summaries"), patch("news.pipelines.classify_news_for_storage", return_value=(tagging.EXCLUDE_TAG, {"status": "ok"})) as ai:
            row = pipeline._prepare_row(data, spider)
        self.assertEqual(tagging.EXCLUDE_TAG, row["tags"])
        self.assertEqual(data["AI摘要(中文)"], row["ai_summary_zh"])
        self.assertEqual("AI,IPO", ai.call_args.args[0]["标签"])
        self.assertEqual({"status": "ok"}, json.loads(row[tagging.METADATA_COLUMN]))

    def test_metadata_and_tags_are_written_in_the_same_insert_or_update(self):
        for exists in (None, {"id": 1}):
            for full_body in (False, True):
                pipeline = TechCrunchMySQLPipeline({})
                pipeline.conn = MagicMock()
                pipeline.cursor = MagicMock()
                pipeline.cursor.fetchone.return_value = exists
                pipeline._supports_content_full = full_body
                row = {key: "value" for key in tagging.FIELD_MAP}
                row.update(match_type="Funding", **{tagging.METADATA_COLUMN: '{"status":"ok"}'})
                pipeline._save_to_mysql(row, MagicMock())
                sql, params = pipeline.cursor.execute.call_args.args
                self.assertIn(tagging.METADATA_COLUMN, sql)
                self.assertEqual(sql.count("%s"), len(params))
                self.assertIn(row[tagging.METADATA_COLUMN], params)

    def test_backfill_update_guards_every_source_field_and_previous_metadata(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.rowcount = 0
        row = {field: "old" for field in tagging.FIELD_MAP}
        row.update(id=99, **{tagging.METADATA_COLUMN: "old metadata"})
        self.assertFalse(backfill.save_labels(connection, "ai_news", row, "new tags", {"status": "ok"}))
        sql, params = cursor.execute.call_args.args
        self.assertEqual(len(params), sql.count("%s"))
        for field in tagging.FIELD_MAP:
            self.assertIn(f"COALESCE(`{field}`, '')", sql)
        self.assertIn("old metadata", params)
        self.assertNotIn("SET ai_summary", sql)

    def test_entire_send_path_uses_only_stored_tags_and_summaries(self):
        row, _, _ = self.classify({**self.row(), "标题(中文)": "Acme软件公司完成融资",
                                   "AI摘要(英文)": "Acme sells enterprise software and raised $5 million."})
        output_dir = Path(__file__).resolve().parents[1] / "output"
        output_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output_dir) as directory:
            args = report.parse_args(["--send", "--email-to", "reader@example.com", "--output", str(Path(directory) / "report.html")])
            args.dry_run = False
            args.daily_window = dict(WINDOW)
            config = {"smtp_user": "sender@example.com", "smtp_pass": "test", "smtp_server": "smtp.example.com", "smtp_port": 465}
            with patch.dict("os.environ", {"NEWS_DASHBOARD_URL": "https://dashboard.example/dashboard/"}), patch.object(
                report.original, "connect_ai_news_mysql", return_value=MagicMock()
            ), patch.object(report.daily_snapshot, "save_publication"), patch.object(report.daily_snapshot, "record_delivery"), patch.object(report, "fetch_news", return_value=[row]), patch.object(report.original, "email_enabled", return_value=True), patch.object(
                report.original, "resolve_email_config", return_value=config
            ), patch.object(report.smtplib, "SMTP_SSL") as smtp, patch("azure_ai._call_azure_openai", side_effect=AssertionError("email must not call AI")) as ai:
                smtp.return_value.__enter__.return_value.send_message.return_value = {}
                self.assertEqual(0, report.run_email_report(args))
            ai.assert_not_called()
            message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
            self.assertEqual("reader@example.com", message["To"])
            self.assertTrue(Path(args.output).is_file())

    def test_backfill_defaults_to_inventory_without_ai_or_schema_mutation(self):
        output_dir = Path(__file__).resolve().parents[1] / "output"
        output_dir.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output_dir) as directory:
            args = backfill.parse_args(["--output", str(Path(directory) / "inventory.json")])
            with patch.object(backfill.original, "resolve_mysql_config", return_value={"table": "ai_news"}), patch.object(
                backfill.original, "connect_ai_news_mysql"
            ), patch.object(backfill, "fetch_candidates", return_value=[{"id": 1, "tags": "AI"}]), patch.object(
                backfill, "classify_news_for_storage"
            ) as ai, patch.object(backfill, "ensure_metadata_column") as schema, patch.object(backfill, "save_labels") as save:
                self.assertEqual(0, backfill.run(args))
            ai.assert_not_called()
            schema.assert_not_called()
            save.assert_not_called()

    def test_schema_initialization_is_idempotent_and_handles_two_workers(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        with patch.object(tagging, "has_metadata_column", return_value=True):
            tagging.ensure_metadata_column(connection, "ai_news")
        cursor.execute.assert_not_called()
        with patch.object(tagging, "has_metadata_column", return_value=False):
            cursor.execute.side_effect = Exception(1060, "Duplicate column")
            tagging.ensure_metadata_column(connection, "ai_news")
            cursor.execute.side_effect = Exception(1142, "ALTER denied")
            with self.assertRaises(Exception):
                tagging.ensure_metadata_column(connection, "ai_news")


if __name__ == "__main__":
    unittest.main()
