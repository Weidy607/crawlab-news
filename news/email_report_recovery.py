"""Scheduled recovery for the original daily; the email template stays unchanged."""
import json
import re
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from uuid import uuid4

import send_email_report as report
from backfill_news_tags import save_labels
from news_tagging import (
    METADATA_COLUMN, classify_news_for_storage, read_stored_classification, report_row,
)
from output_paths import report_output_path


class RecoveryStopped(RuntimeError):
    """A condition that must not be retried automatically."""


def repair_pending(args, max_pending=25):
    """Reclassify only invalid rows in the exact report scope, with guarded writes."""
    pending = []
    for row in report.fetch_report_candidates(args):
        try:
            read_stored_classification({**report_row(row), METADATA_COLUMN: row[METADATA_COLUMN]})
        except (ValueError, TypeError, KeyError):
            pending.append(row)
    print(f"自动补标检查: 待补标 {len(pending)} 条", flush=True)
    if len(pending) > max_pending:
        raise RecoveryStopped(f"待补标超过单次上限 {max_pending} 条，需人工核查")
    if not pending:
        return []
    config = report.resolve_mysql_config(args)
    connection = report.connect_ai_news_mysql(config)
    result = []
    try:
        for row in pending:
            labels, metadata = classify_news_for_storage(report_row(row))
            saved = False
            if metadata.get("status") == "ok":
                read_stored_classification({**report_row(row), "标签": labels, METADATA_COLUMN: metadata})
                saved = save_labels(connection, config["table"], row, labels, metadata)
            result.append({"id": row["id"], "saved": saved})
            print(f"自动补标: id={row['id']} saved={saved}", flush=True)
    finally:
        connection.close()
    return result


def existing_delivery(connection, report_date):
    with connection.cursor(report.pymysql.cursors.DictCursor) as cursor:
        cursor.execute(
            "SELECT id, delivery_status, delivery_json FROM news_daily_report_runs "
            "WHERE report_type=%s AND report_date=%s AND delivery_status<>%s "
            "ORDER BY generated_at DESC",
            ("original", report_date, "not_sent"),
        )
        for row in cursor.fetchall():
            delivery = json.loads(row.get("delivery_json") or "{}")
            if delivery.get("automaticRecovery") is True:
                return row
        return None


def send_failure_alert(args, recipient, state):
    """Send one owner-only plain-text alert; do not reuse daily recipient lists."""
    if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", recipient):
        raise ValueError("失败告警需要一个有效的独立收件人")
    config = report.resolve_email_config(args)
    if not all(config.get(key) for key in ("smtp_server", "smtp_port", "smtp_user", "smtp_pass")):
        raise RuntimeError("失败告警 SMTP 配置不完整")
    date = state.get("reportDate") or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    text = (
        f"AI领域并购资讯监控日报自动发送失败。\n日期：{date}\n"
        f"阶段：{state['stage']}\n尝试轮数：{len(state['attempts'])}\n"
        f"诊断：{state['reason']}\n日报期次：{state.get('publicationId') or '尚未创建'}\n"
        "请检查 Crawlab 的 email_report 任务日志及投递状态。"
        "若已进入发送阶段或投递状态不确定，请先核实，勿直接重发。\n"
        f"核查编号：{state['runId']}"
    )
    message = MIMEText(text, "plain", "utf-8")
    message["Subject"] = f"【发送失败】AI领域并购资讯监控日报 - {date}"
    message["From"], message["To"] = config["smtp_user"], recipient
    factory = smtplib.SMTP_SSL if config["smtp_port"] == 465 else smtplib.SMTP
    with factory(config["smtp_server"], config["smtp_port"], timeout=30) as server:
        if config["smtp_port"] != 465:
            server.starttls()
        server.login(config["smtp_user"], config["smtp_pass"])
        refused = server.send_message(message)
    if refused:
        raise RuntimeError("失败告警邮件被服务器拒绝")
    print("失败告警: SMTP 已接收 1/1", flush=True)


def run_with_recovery(args, *, alert_to, attempts=3, retry_delay=60):
    """Retry pre-send failures only; a date lock and saved runs prevent replays."""
    if not 1 <= attempts <= 3 or not 0 <= retry_delay <= 300:
        raise ValueError("自动恢复最多3轮，重试间隔须在0至300秒之间")
    if args.dry_run:
        print("自动恢复只读验证：不补标、不重试、不发送失败告警", flush=True)
        return report.run_email_report(args)
    if getattr(args, "publish_only", False):
        print("仅看板发布沿用原入口，不补标、不重试、不发失败告警", flush=True)
        return report.run_email_report(args)
    if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", alert_to):
        raise ValueError("自动恢复必须指定一个独立的失败告警邮箱")
    state = {"runId": str(uuid4()), "stage": "数据库检查", "attempts": [], "reason": ""}
    audit = report_output_path(f"email_report_recovery_{state['runId']}.json")
    connection, locked, lock_name = None, False, None
    window = None
    try:
        for number in range(1, attempts + 1):
            entry = {"number": number}
            state["attempts"].append(entry)
            # A failure before entering run_email_report must not see stale state.
            args.daily_send_started = False
            try:
                if connection is None:
                    state["stage"] = "数据库检查"
                    connection = report.connect_ai_news_mysql(report.resolve_mysql_config(args))
                    if window is None:
                        window = report.daily_snapshot.capture_window(connection, args.hours)
                    args._recovery_window = window
                    args._automatic_recovery = True
                    state["reportDate"] = window["report_date"]
                    lock_name = "news:original:" + window["report_date"]
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT GET_LOCK(%s, 0)", (lock_name,))
                        acquired = cursor.fetchone()[0]
                    if acquired is None:
                        raise RuntimeError("无法取得数据库发送锁")
                    locked = acquired == 1
                    if not locked:
                        print("自动恢复: 同日期任务正在运行，本次不重复派发", flush=True)
                        state["status"] = "skipped_running"
                        return 0
                # Assert that the held connection/lock is still alive; never reconnect it.
                connection.ping(reconnect=False)
                previous = existing_delivery(connection, window["report_date"])
                if previous:
                    state["publicationId"] = previous["id"]
                    if previous["delivery_status"] == "sent":
                        print("自动恢复: 本日已有已发送期次，本次不重复发送", flush=True)
                        state["status"] = "skipped_sent"
                        return 0
                    raise RecoveryStopped("已有待确认、部分发送或失败期次，请核实投递后再处理")
                state["stage"] = "发送前补标"
                entry["repairs"] = repair_pending(args)
                if any(not item["saved"] for item in entry["repairs"]):
                    raise RuntimeError("分类未通过或正文并发更新，等待下一轮重新检查")
                connection.ping(reconnect=False)
                # A manual publication may have appeared while classification ran.
                if existing_delivery(connection, window["report_date"]):
                    raise RecoveryStopped("补标期间出现新的投递记录，停止发送，请核实投递状态")
                state["stage"] = "日报生成与发送"
                code = report.run_email_report(args)
                if code == 0:
                    state.update(status="sent", publicationId=getattr(args, "daily_report_id", None))
                    print(f"自动恢复成功: 第 {number}/{attempts} 轮", flush=True)
                    return 0
                if getattr(args, "daily_send_started", False):
                    raise RecoveryStopped("已进入邮件发送阶段，禁止自动重发；请核实投递状态")
                raise RuntimeError("日报在发送前失败，等待下一轮重新检查")
            except Exception as error:
                entry["errorType"] = type(error).__name__
                state["reason"] = str(error) if isinstance(error, RecoveryStopped) else "发送前检查、分类或生成失败，详见任务日志"
                state["publicationId"] = getattr(args, "daily_report_id", None) or state.get("publicationId")
                print(f"自动恢复失败: 第 {number}/{attempts} 轮，阶段={state['stage']}，类型={type(error).__name__}", flush=True)
                # Any send-path exception can be ambiguous, even without delivery aggregates.
                if isinstance(error, RecoveryStopped) or getattr(args, "daily_send_started", False):
                    break
                if connection is not None:
                    if not locked:
                        connection.close()
                        connection = None
                    else:
                        try:
                            connection.ping(reconnect=False)
                        except Exception:
                            # Losing the advisory lock makes an automatic send unsafe.
                            state["reason"] = "数据库锁连接中断，停止自动恢复，请核实任务状态"
                            break
                if number < attempts:
                    print(f"自动恢复: {retry_delay} 秒后重试", flush=True)
                    time.sleep(retry_delay)
        state["status"] = "failed"
        try:
            send_failure_alert(args, alert_to, state)
            state["alert"] = "accepted"
        except Exception as error:
            state["alert"] = "failed"
            print(f"失败告警发送失败: {type(error).__name__}；Crawlab任务保持失败状态，请检查日志", flush=True)
        return 1
    finally:
        if connection is not None:
            if locked:
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                except Exception:
                    pass
            connection.close()
        if hasattr(args, "_recovery_window"):
            delattr(args, "_recovery_window")
        if hasattr(args, "_automatic_recovery"):
            delattr(args, "_automatic_recovery")
        audit.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"自动恢复记录: {audit}", flush=True)
