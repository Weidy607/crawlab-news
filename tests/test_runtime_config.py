import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
import runtime_config


class RuntimeConfigTests(unittest.TestCase):
    def test_news_proxy_takes_precedence_without_falling_back_to_shared_azure(self):
        shared = {"OPENAI_API_KEY": "shared", "AZURE_OPENAI_API_KEY": "shared-azure",
                  "NEWS_OPENAI_BASE_URL": "https://news-proxy.example/v1", "NEWS_OPENAI_API_KEY": "news-only",
                  "NEWS_OPENAI_MODEL": "example-model", "NEWS_AZURE_OPENAI_ENDPOINT": "https://unused.example"}
        with patch.dict(os.environ, shared, clear=True):
            values = runtime_config.news_ai_settings()
            self.assertEqual("news-only", values["OPENAI_API_KEY"])
            self.assertEqual("example-model", values["OPENAI_MODEL"])
            self.assertEqual("", values["AZURE_OPENAI_API_KEY"])
            self.assertEqual("", values["AZURE_OPENAI_ENDPOINT"])
            self.assertEqual(shared, dict(os.environ))

    def test_partial_news_proxy_configuration_is_an_explicit_error(self):
        with patch.dict(os.environ, {"NEWS_OPENAI_API_KEY": "example"}, clear=True):
            with self.assertRaisesRegex(ValueError, "NEWS_OPENAI_BASE_URL"):
                runtime_config.news_ai_settings()

    def test_news_provider_is_scoped_and_does_not_mutate_shared_environment(self):
        shared = {"OPENAI_API_KEY": "shared-secret", "OPENAI_BASE_URL": "https://shared.example/v1",
                  "NEWS_AZURE_OPENAI_ENDPOINT": "https://news.example",
                  "NEWS_AZURE_OPENAI_API_KEY": "news-secret", "NEWS_AZURE_OPENAI_DEPLOYMENT": "news-model",
                  "NEWS_AZURE_OPENAI_API_VERSION": "test-version"}
        with patch.dict(os.environ, shared, clear=True):
            result = runtime_config.news_ai_settings()
            self.assertEqual("", result["OPENAI_API_KEY"])
            self.assertEqual("", result["OPENAI_BASE_URL"])
            self.assertEqual("news-secret", result["AZURE_OPENAI_API_KEY"])
            self.assertEqual("https://news.example", result["AZURE_OPENAI_ENDPOINT"])
            self.assertEqual(shared, dict(os.environ))

    def test_partial_news_provider_configuration_fails_without_using_shared_provider(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "shared-secret", "NEWS_AZURE_OPENAI_ENDPOINT": "https://news.example"}, clear=True):
            with self.assertRaisesRegex(ValueError, "NEWS_AZURE_OPENAI_API_KEY"):
                runtime_config.news_ai_settings()

    def test_without_news_override_existing_provider_configuration_is_preserved(self):
        shared = {"OPENAI_API_KEY": "shared-secret", "OPENAI_BASE_URL": "https://shared.example/v1", "OPENAI_MODEL": "example"}
        with patch.dict(os.environ, shared, clear=True):
            self.assertEqual(shared, runtime_config.news_ai_settings())

    def test_environment_overrides_local_values(self):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "runtime_config.py"
            module.with_name(".env.local.json").write_text(
                json.dumps({"EXAMPLE_KEY": "local", "EXAMPLE_SECOND": "local-second"}),
                encoding="utf-8",
            )
            with patch.object(runtime_config, "__file__", str(module)), patch.dict(
                os.environ, {"EXAMPLE_KEY": "environment"}, clear=True
            ):
                runtime_config.load_local_environment()
                self.assertEqual("environment", os.environ["EXAMPLE_KEY"])
                self.assertEqual("local-second", os.environ["EXAMPLE_SECOND"])

    def test_missing_local_file_is_optional(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            runtime_config, "__file__", str(Path(directory) / "runtime_config.py")
        ), patch.dict(os.environ, {}, clear=True):
            runtime_config.load_local_environment()
            self.assertEqual({}, dict(os.environ))

    def test_invalid_config_does_not_partially_load(self):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "runtime_config.py"
            module.with_name(".env.local.json").write_text(
                '{"EXAMPLE_KEY": "value", "INVALID": 123}', encoding="utf-8"
            )
            with patch.object(runtime_config, "__file__", str(module)), patch.dict(
                os.environ, {}, clear=True
            ):
                with self.assertRaises(ValueError):
                    runtime_config.load_local_environment()
                self.assertEqual({}, dict(os.environ))
