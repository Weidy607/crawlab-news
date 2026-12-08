import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
import azure_ai


class AIProviderErrorsTests(unittest.TestCase):
    def test_openai_reasoning_models_use_completion_limit_without_temperature(self):
        for model, parameter in (("gpt-6-luna", "max_completion_tokens"),
                                 ("gpt-6-luna-2026-12-01", "max_completion_tokens"),
                                 ("gpt-5.6-terra", "max_completion_tokens"),
                                 ("o3-mini", "max_completion_tokens"),
                                 ("gpt-4o", "max_tokens")):
            with self.subTest(model=model):
                client = MagicMock()
                client.chat.completions.create.return_value.choices[0].message.content = "OK"
                settings = {"OPENAI_API_KEY": "test-only", "OPENAI_BASE_URL": "https://api.example/v1", "OPENAI_MODEL": model}
                with patch.object(azure_ai, "news_ai_settings", return_value=settings), patch.object(
                    azure_ai, "OpenAI", return_value=client
                ), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual("OK", azure_ai._call_azure_openai([{"role": "user", "content": "test"}], max_tokens=128, temperature=0.2))
                request = client.chat.completions.create.call_args.kwargs
                self.assertEqual(128, request[parameter])
                if parameter == "max_completion_tokens":
                    self.assertNotIn("max_tokens", request)
                    self.assertNotIn("temperature", request)
                else:
                    self.assertNotIn("max_completion_tokens", request)
                    self.assertEqual(0.2, request["temperature"])

    def test_azure_gpt6_uses_same_supported_parameters(self):
        settings = {"OPENAI_API_KEY": "", "OPENAI_BASE_URL": "", "AZURE_OPENAI_ENDPOINT": "https://news.example/",
                    "AZURE_OPENAI_API_KEY": "test-only", "AZURE_OPENAI_DEPLOYMENT": "gpt-6-luna", "AZURE_OPENAI_API_VERSION": "test-version"}
        session = MagicMock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"choices": [{"message": {"content": "OK"}}]}
        with patch.object(azure_ai, "news_ai_settings", return_value=settings), patch.object(
            azure_ai, "_get_session", return_value=session
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual("OK", azure_ai._call_azure_openai([{"role": "user", "content": "test"}], max_tokens=128))
        request = session.post.call_args.kwargs["json"]
        self.assertEqual(128, request["max_completion_tokens"])
        for unsupported in ("max_tokens", "temperature", "top_p"):
            self.assertNotIn(unsupported, request)

    def test_azure_forbidden_is_reported_instead_of_an_empty_classification(self):
        settings = {"OPENAI_API_KEY": "", "OPENAI_BASE_URL": "", "AZURE_OPENAI_ENDPOINT": "https://news.example/",
                    "AZURE_OPENAI_API_KEY": "test-only", "AZURE_OPENAI_DEPLOYMENT": "news-model", "AZURE_OPENAI_API_VERSION": "test-version"}
        session = MagicMock()
        session.post.return_value.status_code = 403
        with patch.object(azure_ai, "news_ai_settings", return_value=settings), patch.object(azure_ai, "_get_session", return_value=session), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                azure_ai._call_azure_openai([{"role": "user", "content": "test"}])
        self.assertEqual("https://news.example/openai/deployments/news-model/chat/completions", session.post.call_args.args[0])

    def test_proxy_failure_is_sanitized_and_does_not_become_empty_success(self):
        class Forbidden(Exception):
            status_code = 403
        client = MagicMock()
        client.chat.completions.create.side_effect = Forbidden("must not log test-secret")
        settings = {"OPENAI_API_KEY": "test-secret", "OPENAI_BASE_URL": "https://proxy.example/v1", "OPENAI_MODEL": "test-model",
                    "AZURE_OPENAI_ENDPOINT": "", "AZURE_OPENAI_API_KEY": ""}
        log = io.StringIO()
        with patch.object(azure_ai, "news_ai_settings", return_value=settings), patch.object(azure_ai, "OpenAI", return_value=client) as factory, contextlib.redirect_stdout(log):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                azure_ai._call_azure_openai([{"role": "user", "content": "test"}])
        self.assertNotIn("test-secret", log.getvalue())
        self.assertEqual(120, factory.call_args.kwargs["timeout"])


if __name__ == "__main__":
    unittest.main()
