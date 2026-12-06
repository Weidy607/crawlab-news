"""Normalize and check stored headline languages before freezing a daily edition."""
import html
import re


def normalize_title(value):
    return html.unescape(str(value or "")).strip()


def title_is_usable(value, language):
    text = normalize_title(value)
    chinese = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if language == "en":
        return latin >= max(1, chinese * 3)
    # Allow product/company names such as OpenAI and Anthropic, while rejecting
    # the old word-replacement fallback (mostly English with a few Chinese words).
    untranslated = sum(len(word) for word in re.findall(r"[A-Za-z]+", text)
                       if word.islower() and len(word) > 2)
    return chinese > 0 and untranslated <= chinese * 3


def publication_titles(row):
    titles = {lang: normalize_title(row.get(f"标题({label})"))
              for lang, label in (("zh", "中文"), ("en", "英文"))}
    for language, title in titles.items():
        if not title_is_usable(title, language):
            identity = row.get("news_id") or row.get("链接") or "unknown"
            raise ValueError(f"新闻 {identity} 的 {language} 标题缺失或语言不符，请先补齐标题翻译")
    return titles
