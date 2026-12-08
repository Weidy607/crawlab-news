import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "news"))
import email_report_recovery as recovery
import send_email_report as report
import news_tagging as tagging
from daily_report_fixtures import WINDOW


class ScheduledRecoveryTests(unittest.TestCase):
    def setUp(self):
        output = Path(__file__).resolve().parents[1] / "output" / "email-recovery-tests"
        output.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=output)
        self.addCleanup(self.temp.cleanup)
        self.audit = Path(self.temp.name) / "recovery.json"
        self.args = report.build_runtime_args(dry_run=False)
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = (1,)
        self.run = self.patch(report, "run_email_report", return_value=0)
        self.connect = self.patch(report, "connect_ai_news_mysql", return_value=self.connection)
        self.patch(report, "resolve_mysql_config", return_value={"table": "ai_news"})
        self.patch(report.daily_snapshot, "capture_window", return_value=dict(WINDOW))
        self.previous = self.patch(recovery, "existing_delivery", return_value=None)
        self.repair = self.patch(recovery, "repair_pending", return_value=[])
        self.alert = self.patch(recovery, "send_failure_alert")
        self.sleep = self.patch(recovery.time, "sleep")
        self.patch(recovery, "report_output_path", return_value=self.audit)
        capture = contextlib.redirect_stdout(io.StringIO())
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def patch(self, target, name, **kwargs):
        mocked = patch.object(target, name, **kwargs)
        result = mocked.start()
        self.addCleanup(mocked.stop)
        return result

    def invoke(self):
        return recovery.run_with_recovery(self.args, alert_to="owner@example.com")

    def test_pending_repair_recovers_before_a_single_send(self):
        self.repair.side_effect = [[{"id": 5, "saved": False}], [{"id": 5, "saved": True}]]
        self.assertEqual(0, self.invoke())
        self.run.assert_called_once_with(self.args)
        self.assertEqual(2, self.repair.call_count)
        self.sleep.assert_called_once_with(60)
        self.alert.assert_not_called()
        self.assertFalse(hasattr(self.args, "_recovery_window"))
        self.assertEqual("sent", json.loads(self.audit.read_text())["status"])

    def test_unrecoverable_classification_alerts_once_after_three_rounds(self):
        self.repair.return_value = [{"id": 5, "saved": False}]
        self.assertEqual(1, self.invoke())
        self.assertEqual(3, self.repair.call_count)
        self.assertEqual(2, self.sleep.call_count)
        self.run.assert_not_called()
        self.alert.assert_called_once()
        self.assertEqual("owner@example.com", self.alert.call_args.args[1])

    def test_pre_send_generation_failure_can_retry(self):
        self.run.side_effect = [1, 0]
        self.assertEqual(0, self.invoke())
        self.assertEqual(2, self.run.call_count)
        self.sleep.assert_called_once_with(60)

    def test_smtp_failure_or_exception_is_never_replayed(self):
        for raises in (False, True):
            with self.subTest(raises=raises):
                self.run.reset_mock()
                self.alert.reset_mock()
                self.sleep.reset_mock()
                def send(args):
                    args.daily_send_started = True
                    args.daily_report_id = "publication-after-smtp"
                    if raises:
                        raise TimeoutError("SMTP acknowledgement unknown")
                    return 1
                self.run.side_effect = send
                self.assertEqual(1, self.invoke())
                self.run.assert_called_once()
                self.sleep.assert_not_called()
                self.alert.assert_called_once()

    def test_existing_sent_edition_prevents_a_second_send(self):
        self.previous.return_value = {"id": "earlier", "delivery_status": "sent"}
        self.assertEqual(0, self.invoke())
        self.repair.assert_not_called()
        self.run.assert_not_called()
        self.alert.assert_not_called()

    def test_existing_ambiguous_or_partial_delivery_alerts_without_retry(self):
        for status in ("prepared", "partial", "uncertain", "failed"):
            with self.subTest(status=status):
                self.alert.reset_mock()
                self.previous.return_value = {"id": "earlier", "delivery_status": status}
                self.assertEqual(1, self.invoke())
                self.repair.assert_not_called()
                self.run.assert_not_called()
                self.sleep.assert_not_called()
                self.alert.assert_called_once()

    def test_concurrent_task_skips_without_sending_or_alerting(self):
        self.cursor.fetchone.return_value = (0,)
        self.assertEqual(0, self.invoke())
        self.run.assert_not_called()
        self.repair.assert_not_called()
        self.alert.assert_not_called()

    def test_lost_lock_connection_aborts_before_send(self):
        self.connection.ping.side_effect = [None, OSError("lost lock connection"), OSError("lost lock connection")]
        self.assertEqual(1, self.invoke())
        self.run.assert_not_called()
        self.sleep.assert_not_called()
        self.alert.assert_called_once()

    def test_failed_lock_acquisition_does_not_send_on_next_round_without_a_lock(self):
        self.cursor.fetchone.side_effect = [(None,), (0,)]
        self.assertEqual(0, self.invoke())
        self.assertEqual(2, self.connect.call_count)
        self.run.assert_not_called()
        self.repair.assert_not_called()

    def test_new_manual_publication_during_repair_prevents_automatic_send(self):
        self.previous.side_effect = [None, {"id": "manual", "delivery_status": "sent"}]
        self.assertEqual(1, self.invoke())
        self.run.assert_not_called()
        self.alert.assert_called_once()

    def test_dry_run_does_not_repair_lock_retry_or_alert(self):
        self.args.dry_run = True
        self.run.return_value = 1
        self.assertEqual(1, self.invoke())
        self.connect.assert_not_called()
        self.repair.assert_not_called()
        self.alert.assert_not_called()
        self.sleep.assert_not_called()

    def test_missing_owner_configuration_stops_before_any_send(self):
        with self.assertRaises(ValueError):
            recovery.run_with_recovery(self.args, alert_to="")
        self.run.assert_not_called()
        self.connect.assert_not_called()

    def test_alert_transport_failure_preserves_failed_task_status(self):
        self.repair.side_effect = recovery.RecoveryStopped("pending limit")
        self.alert.side_effect = TimeoutError("alert acknowledgement unknown")
        self.assertEqual(1, self.invoke())
        self.alert.assert_called_once()
        self.assertEqual("failed", json.loads(self.audit.read_text())["alert"])


class PendingClassificationTests(unittest.TestCase):
    def setUp(self):
        self.args = report.build_runtime_args()
        self.row = {"id": 7, "title_zh": "企业软件融资", "content_full": "Develops enterprise software.", "tags": "分类待审核", tagging.METADATA_COLUMN: None}

    def test_repairs_only_pending_rows_and_guards_against_concurrent_source_changes(self):
        connection = MagicMock()
        with patch.object(report, "fetch_report_candidates", return_value=[dict(self.row, id=6), self.row]), patch.object(
            recovery, "read_stored_classification", side_effect=[{}, ValueError("pending"), {}]
        ), patch.object(recovery, "classify_news_for_storage", return_value=("AI", {"status": "ok"})) as classify, patch.object(
            report, "connect_ai_news_mysql", return_value=connection
        ), patch.object(report, "resolve_mysql_config", return_value={"table": "ai_news"}), patch.object(
            recovery, "save_labels", return_value=False
        ) as save:
            self.assertEqual([{"id": 7, "saved": False}], recovery.repair_pending(self.args))
        classify.assert_called_once()
        self.assertEqual(7, save.call_args.args[2]["id"])
        connection.close.assert_called_once()

    def test_bulk_pending_limit_never_silently_skips_articles(self):
        with patch.object(report, "fetch_report_candidates", return_value=[self.row] * 26), patch.object(
            recovery, "read_stored_classification", side_effect=ValueError("pending")
        ), patch.object(recovery, "classify_news_for_storage") as classify:
            with self.assertRaises(recovery.RecoveryStopped):
                recovery.repair_pending(self.args)
        classify.assert_not_called()


class FailureAlertTests(unittest.TestCase):
    def test_alert_is_plain_text_to_owner_only_and_does_not_expose_credentials(self):
        args = report.build_runtime_args(email_to="daily@example.com")
        state = {"reportDate": "2026-12-08", "stage": "发送前补标", "reason": "需人工检查", "attempts": [{}] * 3, "runId": "audit-id"}
        config = {"smtp_server": "smtp.example.com", "smtp_port": 465, "smtp_user": "sender@example.com", "smtp_pass": "secret-not-for-message"}
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value.send_message.return_value = {}
        with patch.object(report, "resolve_email_config", return_value=config), patch.object(recovery.smtplib, "SMTP_SSL", smtp), patch.object(
            report, "get_recipients_by_language", side_effect=AssertionError("Must not read normal recipients")
        ):
            recovery.send_failure_alert(args, "owner@example.com", state)
        message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        self.assertEqual("owner@example.com", message["To"])
        self.assertEqual("text/plain", message.get_content_type())
        self.assertIn("【发送失败】", str(message["Subject"]))
        body = message.get_payload(decode=True).decode("utf-8")
        self.assertNotIn("secret-not-for-message", body)
        self.assertNotIn("daily@example.com", body)


class DeliveryScopeTests(unittest.TestCase):
    def test_manual_test_send_does_not_suppress_a_scheduled_broadcast(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = [
            {"id": "manual-alice", "delivery_status": "sent", "delivery_json": '{"accepted":1}'},
            {"id": "automatic", "delivery_status": "sent", "delivery_json": '{"automaticRecovery":true,"accepted":10}'},
        ]
        self.assertEqual("automatic", recovery.existing_delivery(connection, "2026-12-08")["id"])
        cursor.fetchall.return_value = cursor.fetchall.return_value[:1]
        self.assertIsNone(recovery.existing_delivery(connection, "2026-12-08"))


if __name__ == "__main__":
    unittest.main()
