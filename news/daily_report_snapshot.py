"""Immutable daily publications shared by Crawlab email and the news dashboard.

The API migration owns the table. Preview/demo runs never call these writers.
No credentials, recipients or full source articles enter the public snapshot.
"""
import copy
import hashlib
import html
import json
import os
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4
from news_titles import publication_titles, title_is_usable


TABLE = "news_daily_report_runs"
SCHEMA_VERSION = 1


def reset_publication(args):
    # An args object may be reused for a preview after a send, or a second run.
    for name in ("daily_report_url", "daily_report_id", "daily_generated_at", "daily_email_html"):
        if hasattr(args, name):
            delattr(args, name)


def capture_window(connection, hours):
    """Freeze the existing DB calendar window, including across midnight."""
    import pymysql
    with connection.cursor(pymysql.cursors.DictCursor) as cursor:
        cursor.execute("""SELECT CURDATE() AS report_date,
            DATE_SUB(CURDATE(), INTERVAL %s DAY) AS window_start,
            DATE_ADD(CURDATE(), INTERVAL 1 DAY) AS window_end,
            NOW() AS selected_at, UTC_TIMESTAMP() AS selected_at_utc, @@session.time_zone AS time_zone,
            @@system_time_zone AS system_time_zone""", (hours // 24,))
        row = cursor.fetchone()
    if not row or not row.get("window_start") or not row.get("window_end"):
        raise RuntimeError("无法确定数据库日报日期窗口")
    return {key: str(value) for key, value in row.items()}


def report_url(report_id, item_key="", base_url=None):
    """The dashboard uses HashRouter; preserve deployment path prefixes."""
    base = (base_url if base_url is not None else os.getenv("NEWS_DASHBOARD_URL", "")).strip()
    parsed = urlsplit(base)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query):
        raise ValueError("请配置 NEWS_DASHBOARD_URL 为新闻看板的公开 HTTP(S) 地址（可含 #/news-monitoring）")
    route = urlsplit(parsed.fragment or "/news-monitoring")
    query = dict(parse_qsl(route.query))
    query.update(view="daily", reportId=report_id)
    query.pop("item", None)
    if item_key:
        query["item"] = item_key
    fragment = "/news-monitoring?" + urlencode(query)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", "", fragment))


def link_html(url, language="zh", item=False):
    if not url:
        return ""
    label = ("View this item" if item else "View this daily report") if language == "en" else ("在看板中查看本条" if item else "查看本期日报")
    return f'<p><a href="{html.escape(language_url(url, language), quote=True)}" style="color:#1d5f9f">{label} ↗</a></p>'


def language_url(url, language):
    parsed = urlsplit(url)
    route = urlsplit(parsed.fragment)
    query = dict(parse_qsl(route.query))
    query["lang"] = "en" if language == "en" else "cn"
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query,
                       route.path + "?" + urlencode(query)))


def make_publication(rows, args, report_type, titles, source_label, summary_points,
                     category_labels, region=lambda row: "unknown", intro=None):
    """Rows must already be selected, limited and in their final email order."""
    if report_type not in {"original", "global"}:
        raise ValueError("未知日报类型")
    window = getattr(args, "daily_window", None)
    if not window:
        raise ValueError("日报缺少实际查询日期窗口")
    report_id = str(uuid4())
    url = report_url(report_id)  # Validate link configuration before any write/send.
    prepared = copy.deepcopy(rows)
    items = []
    for index, row in enumerate(prepared, 1):
        item_titles = publication_titles(row)
        row["标题(中文)"], row["标题(英文)"] = item_titles["zh"], item_titles["en"]
        key = f"item-{index:04d}"
        row["daily_item_key"] = key
        row["daily_item_url"] = report_url(report_id, key)
        raw = row.get("email_report_metadata") or {}
        metadata = json.loads(raw) if isinstance(raw, str) else raw
        decision = metadata.get("decision") or {}
        summaries = {lang: list(summary_points(row, lang)) for lang in ("zh", "en")}
        for language, points in summaries.items():
            if not title_is_usable("\n".join(points), language):
                identity = row.get("news_id") or row.get("链接") or "unknown"
                raise ValueError(f"新闻 {identity} 的 {language} 摘要缺失或语言不符，请先补齐摘要翻译")
        items.append({
            "key": key, "newsId": row.get("news_id"),
            "title": item_titles,
            "url": str(row.get("链接") or ""), "source": source_label(row),
            "sourceRegion": region(row), "publishDate": str(row.get("发布日期") or ""),
            "category": decision.get("news_category") or "UNCLASSIFIED",
            "sector": decision.get("sector") or "UNCLASSIFIED",
            "labels": {lang: category_labels(row, lang) for lang in ("zh", "en")},
            "summary": summaries,
        })
    generated = datetime.now(timezone.utc).isoformat()
    payload = {"schemaVersion": SCHEMA_VERSION, "id": report_id, "reportType": report_type,
               "reportDate": window["report_date"], "generatedAt": generated,
               "windowStart": window["window_start"], "windowEnd": window["window_end"],
               "selectedAt": window["selected_at"], "databaseTimezone": window["time_zone"],
               "selectedAtUtc": datetime.fromisoformat(window["selected_at_utc"]).replace(tzinfo=timezone.utc).isoformat(),
               "databaseSystemTimezone": window["system_time_zone"],
               "title": titles, "intro": intro or {}, "items": items,
               "limit": args.limit, "hours": args.hours, "url": url}
    args.daily_report_url = url
    args.daily_report_id = report_id
    args.daily_generated_at = generated
    return prepared, payload


def save_publication(connection, payload, email_html, *, initial_status="prepared", automatic_recovery=False):
    """One insert; publications are never overwritten, even on the same day."""
    if initial_status not in {"prepared", "not_sent"}:
        raise ValueError("新日报只能标记为待发送或仅看板发布")
    snapshot = {**payload, "emailHtml": email_html}
    serialized = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"""INSERT INTO {TABLE}
                (id, report_type, report_date, generated_at, item_count,
                 snapshot_hash, snapshot_json, delivery_status, delivery_json)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (payload["id"], payload["reportType"], payload["reportDate"],
                 payload["generatedAt"], len(payload["items"]), digest, serialized,
                 initial_status, json.dumps({"attempted": False}) if initial_status == "not_sent"
                 else json.dumps({"automaticRecovery": True}) if automatic_recovery else "{}"))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return digest


def record_delivery(connection, report_id, result, *, automatic_recovery=False):
    total, accepted, uncertain = (result.get(key, 0) for key in ("total", "accepted", "uncertain"))
    status = "uncertain" if uncertain else "sent" if total and accepted == total else "partial" if accepted else "failed"
    # Only aggregates are persisted. Recipient addresses are intentionally omitted.
    delivery = {"total": total, "accepted": accepted, "uncertain": uncertain,
                "updatedAt": datetime.now(timezone.utc).isoformat()}
    if automatic_recovery:
        delivery["automaticRecovery"] = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"UPDATE {TABLE} SET delivery_status=%s, delivery_json=%s WHERE id=%s",
                           (status, json.dumps(delivery), report_id))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return status
