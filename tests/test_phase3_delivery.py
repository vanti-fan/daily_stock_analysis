"""Offline contracts for generation vs Telegram acceptance and duplicate safety."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from src.dashboard_delivery import deliver_telegram


class Phase3Delivery(unittest.TestCase):
    def setUp(self):
        resources = tempfile.TemporaryDirectory()
        self.addCleanup(resources.cleanup)
        self.path = Path(resources.name)
        for name in ("a.png", "c.png", "full-report.md"):
            (self.path / name).write_bytes(name.encode())
        self.manifest = {
            "mode": "LIVE", "batch_id": "fixed-b56", "markdown": "full-report.md",
            "expected_png": ["a.png", "b.png", "c.png"], "rendered_png": ["a.png", "c.png"],
            "status": "PARTIAL",
        }

    def ledger(self):
        return json.loads((self.path / "telegram-delivery.json").read_text())

    def test_render_gap_and_duplicate_run_do_not_resend(self):
        upload, fallback = Mock(return_value=True), Mock(return_value=True)
        for _ in range(2):
            self.assertTrue(deliver_telegram(self.path, self.manifest, send_document=upload,
                                            send_fallback=fallback, fallback_text="fixture"))
        self.assertEqual([args.args[0] for args in upload.call_args_list], ["a.png", "c.png", "full-report.md"])
        fallback.assert_not_called()
        self.assertEqual(self.ledger()["status"], "PARTIAL")
        self.assertEqual(self.ledger()["unsent_png"], ["b.png"])
        self.assertEqual(self.ledger()["phone_receipt"], "NOT_VERIFIED")

    def test_transport_uncertainty_uses_text_fallback_once(self):
        upload, fallback = Mock(side_effect=TimeoutError), Mock(return_value=True)
        for _ in range(2):
            self.assertTrue(deliver_telegram(self.path, self.manifest, send_document=upload,
                                            send_fallback=fallback, fallback_text="fixture"))
        self.assertEqual(upload.call_count, 3)
        fallback.assert_called_once_with("fixture")
        self.assertTrue(self.ledger()["fallback_accepted"])
        self.assertEqual(self.ledger()["attempts"]["full-report.md"], "UNCONFIRMED")

    def test_inflight_and_total_failure_do_not_retry(self):
        (self.path / "telegram-delivery.json").write_text(json.dumps({
            "batch_id": self.manifest["batch_id"], "attempts": {"a.png": "IN_FLIGHT"},
        }))
        upload, fallback = Mock(return_value=False), Mock(return_value=False)
        self.assertFalse(deliver_telegram(self.path, self.manifest, send_document=upload,
                                         send_fallback=fallback, fallback_text="fixture"))
        self.assertEqual([args.args[0] for args in upload.call_args_list], ["c.png", "full-report.md"])
        self.assertEqual(self.ledger()["status"], "FAILED")

    def test_replay_and_no_notify_never_touch_transport(self):
        upload, fallback = Mock(), Mock()
        for mode, enabled in (("REPLAY", True), ("LIVE", False)):
            self.assertFalse(deliver_telegram(self.path, {**self.manifest, "mode": mode},
                                             send_document=upload, send_fallback=fallback, enabled=enabled))
        upload.assert_not_called()
        fallback.assert_not_called()
        self.assertFalse((self.path / "telegram-delivery.json").exists())

    def test_notification_routes_only_telegram_and_respects_suppression(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from src.notification import NotificationChannel, NotificationService

        notifier = NotificationService.__new__(NotificationService)
        notifier.send_to_context = Mock(return_value=False)
        notifier.should_broadcast_static_channels = Mock(return_value=True)
        notifier._available_channels = [NotificationChannel.TELEGRAM, NotificationChannel.EMAIL]
        notifier.get_channels_for_route = Mock(return_value=notifier._available_channels)
        notifier._markdown_to_image_channels = {"telegram"}
        notifier.evaluate_noise_control = Mock(return_value=SimpleNamespace(should_send=True))
        notifier._send_to_static_channel = Mock(return_value=True)
        notifier.send_to_telegram = Mock()
        notifier.record_noise_control = Mock()
        notifier.release_noise_control = Mock()
        candidate = SimpleNamespace(directory=self.path, manifest=self.manifest)
        with patch("src.financial_dashboard.enabled", return_value=True), \
             patch("src.financial_dashboard.send_file", return_value=True) as documents:
            result = notifier.send_with_results("combined fixture", route_type="report", telegram_dashboard=candidate)
            self.assertTrue(result.success)
            self.assertEqual(documents.call_count, 3)
            self.assertEqual(notifier._send_to_static_channel.call_count, 1)
            self.assertIs(notifier._send_to_static_channel.call_args.args[0], NotificationChannel.EMAIL)
            notifier.evaluate_noise_control.return_value = SimpleNamespace(should_send=False, message="offline suppressed")
            result = notifier.send_with_results("combined fixture", route_type="report", telegram_dashboard=candidate)
            self.assertEqual(result.status, "noise_suppressed")
            self.assertEqual(documents.call_count, 3)
        notifier.send_to_telegram.assert_not_called()
