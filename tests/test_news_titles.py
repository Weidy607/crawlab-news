import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
from news_titles import normalize_title, title_is_usable
from news.pipelines import TechCrunchMySQLPipeline


class NewsTitleTests(unittest.TestCase):
    def test_wrong_language_and_partial_dictionary_translation_are_rejected(self):
        self.assertFalse(title_is_usable("Jensen Huang does not recall", "zh"))
        self.assertFalse(title_is_usable("OpenAI's annualized 收入 报告edly hovers at $50B", "zh"))
        self.assertFalse(title_is_usable("英伟达推迟提交季度报告", "en"))
        self.assertTrue(title_is_usable("OpenAI与Anthropic回应密码学漏洞", "zh"))
        self.assertTrue(title_is_usable("AI Agent成为新风口", "zh"))

    def test_html_entities_are_decoded(self):
        self.assertEqual("OpenAI’s revenue", normalize_title(" OpenAI&#8217;s revenue "))

    def test_pipeline_retranslates_mislabeled_existing_headline_before_classification(self):
        pipeline = TechCrunchMySQLPipeline({})
        spider = MagicMock()
        spider.name = "techcrunch_api"
        original = "OpenAI's annualized revenue reportedly hovers at $50B"
        translated = "据报道，OpenAI年化营收约为500亿美元"
        pipeline._translate_text_azure = MagicMock(return_value=translated)
        data = {"标题(中文)": "OpenAI's annualized 收入 报告edly hovers at $50B",
                "标题(英文)": original, "链接": "https://example.com/article"}
        with patch.object(pipeline, "_classify_tags", return_value="AI"):
            row = pipeline._prepare_row(data, spider)
        self.assertEqual(translated, row["title_zh"])
        self.assertEqual(original, row["title_en"])
        pipeline._translate_text_azure.assert_called_once_with(original, target_lang="zh", use_cache=True)

    def test_invalid_cached_title_is_retried_and_never_saved_as_chinese(self):
        pipeline = TechCrunchMySQLPipeline({})
        pipeline._translate_text_azure = MagicMock(side_effect=[
            "OpenAI annualized 收入 hovers at $50B", "据报道，OpenAI年化营收约为500亿美元"])
        result = pipeline._translate_checked("OpenAI annualized revenue", "zh", MagicMock(), title=True)
        self.assertIn("年化营收", result)
        self.assertFalse(pipeline._translate_text_azure.call_args.kwargs["use_cache"])


if __name__ == "__main__":
    unittest.main()
