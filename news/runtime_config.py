"""Load optional local credentials; runtime environment variables take priority."""

import json
import os
from pathlib import Path


def load_local_environment():
    path = Path(__file__).resolve().with_name(".env.local.json")
    if not path.exists():
        return
    values = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(values, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in values.items()
    ):
        raise ValueError(".env.local.json must contain string keys and values")
    for key, value in values.items():
        os.environ.setdefault(key, value)


def news_ai_settings():
    """Select a complete news-only connection without changing shared settings."""
    keys = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL",
            "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY",
            "AZURE_OPENAI_DEPLOYMENT", "AZURE_OPENAI_API_VERSION")
    values = {key: os.environ[key] for key in keys if key in os.environ}
    proxy_keys = keys[:3]
    azure_keys = keys[3:]
    if any(os.getenv("NEWS_" + key, "").strip() for key in proxy_keys):
        missing = ["NEWS_" + key for key in proxy_keys if not os.getenv("NEWS_" + key, "").strip()]
        if missing:
            raise ValueError("新闻 AI 专用连接配置不完整: " + ", ".join(missing))
        values.update({key: os.environ["NEWS_" + key].strip() for key in proxy_keys})
        values.update({key: "" for key in azure_keys})
        return values
    if any(os.getenv("NEWS_" + key, "").strip() for key in azure_keys):
        missing = ["NEWS_" + key for key in azure_keys if not os.getenv("NEWS_" + key, "").strip()]
        if missing:
            raise ValueError("新闻 AI 专用连接配置不完整: " + ", ".join(missing))
        values.update({key: os.environ["NEWS_" + key].strip() for key in azure_keys})
        values.update(OPENAI_API_KEY="", OPENAI_BASE_URL="")
    return values
