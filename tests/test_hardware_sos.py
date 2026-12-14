"""
SOS Guardian - ESP32 Hardware SOS Endpoint Verification Tests
Tests unauthenticated POST /api/sos hardware payloads, notification formatting,
database persistence, CORS headers, and active alert dashboard exposure.
"""

import os
import sys
import json
import unittest
import urllib.error
from io import BytesIO
from unittest.mock import patch, MagicMock

BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import app
from database import (
    initialize_database,
    get_sos_event_by_id,
    get_notification_logs,
    get_user_by_email,
    create_user,
    add_contact,
    get_contacts
)
from providers.sms_provider import format_emergency_sms, HttpSMSProvider
from providers.telegram_provider import TelegramProvider
from rate_limiter import rate_limiter


class TestHardwareSOS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._prev_testing = os.environ.get("TESTING")
        os.environ["TESTING"] = "true"
        initialize_database()

        test_email = "esp32_hw_tester@sosguardian.local"
        user = get_user_by_email(test_email)
        if not user:
            from werkzeug.security import generate_password_hash
            cls.user_id = create_user("ESP32 Tester", test_email, generate_password_hash("TestPass123!"))
        else:
            cls.user_id = user["id"]

        if not get_contacts(cls.user_id):
            add_contact(cls.user_id, "HW Guardian", "9876543210", telegram_chat_id="123456789", priority=1)

    @classmethod
    def tearDownClass(cls):
        if cls._prev_testing is None:
            os.environ.pop("TESTING", None)
        else:
            os.environ["TESTING"] = cls._prev_testing

    def setUp(self):
        rate_limiter.clear_all()
        self.client = app.test_client()

    def test_01_esp32_fall_detected_unauthenticated(self):
        """Unauthenticated ESP32 FALL_DETECTED payload should return 200 and log hardware alert."""
        payload = {
            "device": "ESP32-SOS-01",
            "trigger": "FALL_DETECTED",
            "accel": 24.50
        }
        with patch.dict(os.environ, {"HARDWARE_USER_ID": str(self.user_id)}):
            res = self.client.post("/api/sos", json=payload)

        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["device"], "ESP32-SOS-01")
        self.assertEqual(data["trigger"], "FALL_DETECTED")
        self.assertAlmostEqual(data["accel"], 24.50)
        self.assertTrue(data["timestamp"])
        self.assertIn("event_id", data)

        event = get_sos_event_by_id(data["event_id"])
        self.assertIsNotNone(event)
        self.assertEqual(event["device_id"], "ESP32-SOS-01")
        self.assertEqual(event["hardware_trigger"], "FALL_DETECTED")
        self.assertAlmostEqual(event["accel_reading"], 24.50)
        self.assertEqual(event["trigger_type"], "fall_detection")

        logs = get_notification_logs(data["event_id"])
        self.assertGreaterEqual(len(logs), 1)

    def test_02_esp32_manual_button_unauthenticated(self):
        """Unauthenticated ESP32 MANUAL_BUTTON payload should return 200 with ok status."""
        payload = {
            "device": "ESP32-SOS-01",
            "trigger": "MANUAL_BUTTON",
            "accel": 9.81
        }
        with patch.dict(os.environ, {"HARDWARE_USER_ID": str(self.user_id)}):
            res = self.client.post("/api/sos", json=payload)

        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["device"], "ESP32-SOS-01")
        self.assertEqual(data["trigger"], "MANUAL_BUTTON")
        self.assertEqual(data["event"]["trigger_type"], "manual")

    def test_03_missing_optional_and_malformed_fields_graceful(self):
        """Missing optional fields or malformed accel/JSON must not raise HTTP 500."""
        with patch.dict(os.environ, {"HARDWARE_USER_ID": str(self.user_id)}):
            # 1. Empty JSON object
            r1 = self.client.post("/api/sos", json={})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.get_json()["status"], "ok")

            # 2. Only device field, invalid accel
            r2 = self.client.post("/api/sos", json={"device": "ESP32-SOS-02", "accel": "NaN_bad"})
            self.assertEqual(r2.status_code, 200)
            d2 = r2.get_json()
            self.assertEqual(d2["status"], "ok")
            self.assertEqual(d2["device"], "ESP32-SOS-02")
            self.assertIsNone(d2["accel"])

            # 3. Malformed JSON with application/json header
            r3 = self.client.post(
                "/api/sos",
                data="{not valid json",
                content_type="application/json"
            )
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.get_json()["status"], "ok")

    def test_04_hardware_alert_message_formatting(self):
        """Formatted SMS and Telegram alerts must contain device, trigger, accel (m/s^2), and timestamp."""
        hw_info = {
            "device": "ESP32-SOS-01",
            "trigger": "FALL_DETECTED",
            "accel": 24.50,
            "timestamp": "2026-12-13 10:50:00 UTC"
        }
        sms = format_emergency_sms(
            "Jyothish",
            "fall_detection",
            maps_url=None,
            latitude=None,
            longitude=None,
            hardware_info=hw_info
        )
        self.assertIn("ESP32-SOS-01", sms)
        self.assertIn("FALL_DETECTED", sms)
        self.assertIn("24.50 m/s²", sms)
        self.assertIn("2026-12-13 10:50:00 UTC", sms)

        tg = TelegramProvider.format_emergency_message(
            "Jyothish",
            "fall_detection",
            None,
            None,
            None,
            hardware_info=hw_info
        )
        self.assertIn("ESP32-SOS-01", tg)
        self.assertIn("FALL_DETECTED", tg)
        self.assertIn("24.50 m/s²", tg)
        self.assertIn("2026-12-13 10:50:00 UTC", tg)

    def test_05_cors_and_active_alert_dashboard_endpoint(self):
        """CORS headers and GET /api/sos/active should expose recent hardware alerts."""
        with patch.dict(os.environ, {"HARDWARE_USER_ID": str(self.user_id)}):
            post_res = self.client.post("/api/sos", json={
                "device": "ESP32-SOS-01",
                "trigger": "FALL_DETECTED",
                "accel": 24.50
            })
        self.assertEqual(post_res.status_code, 200)
        self.assertEqual(post_res.headers.get("Access-Control-Allow-Origin"), "*")
        created_id = post_res.get_json()["event_id"]

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id

        active_res = self.client.get("/api/sos/active")
        self.assertEqual(active_res.status_code, 200)
        active_data = active_res.get_json()
        self.assertTrue(active_data["active"])
        self.assertEqual(active_data["event"]["id"], created_id)
        self.assertEqual(active_data["event"]["device_id"], "ESP32-SOS-01")

    @patch("urllib.request.urlopen")
    def test_06_httpsms_transient_retry_on_429(self, mock_urlopen):
        """HttpSMSProvider should retry transient 429/5xx errors and succeed on retry."""
        http_429 = urllib.error.HTTPError(
            url="https://api.httpsms.com/v1/messages/send",
            code=429,
            msg="Too Many Requests",
            hdrs={},
            fp=BytesIO(b'{"message": "rate limit"}')
        )
        ok_resp = MagicMock()
        ok_resp.read.return_value = json.dumps({
            "status": "success",
            "data": {"id": "msg_retry_ok"}
        }).encode("utf-8")
        ok_resp.__enter__.return_value = ok_resp

        mock_urlopen.side_effect = [http_429, ok_resp]
        provider = HttpSMSProvider(api_key="uk_test_key", from_number="+916363703957")
        res = provider.send_sms("9876543210", "🚨 SOS EMERGENCY ALERT!")

        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["message_id"], "msg_retry_ok")
        self.assertEqual(mock_urlopen.call_count, 2)

    def test_07_hand_gesture_sos_parity(self):
        """Authenticated hand_gesture trigger should dispatch notifications like manual trigger."""
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id

        res = self.client.post("/api/sos", json={
            "trigger_type": "hand_gesture",
            "latitude": 12.3470,
            "longitude": 76.6080
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["event"]["trigger_type"], "hand_gesture")
        self.assertGreater(data["notifications"]["total_contacts"], 0)
        self.assertEqual(data["notifications"]["overall_status"], "simulated")

    @patch("urllib.request.urlopen")
    def test_08_hardware_dispatches_live_telegram_and_httpsms_back_to_back(self, mock_urlopen):
        """
        Back-to-back FALL_DETECTED and MANUAL_BUTTON ESP32 triggers must both dispatch
        live httpSMS + Telegram notifications using DB + env fallback recipients without cooldown blocking.
        """
        def _fake_urlopen(req, timeout=15):
            resp = MagicMock()
            resp.status = 200
            if "api.telegram.org" in req.full_url:
                resp.read.return_value = json.dumps({
                    "ok": True,
                    "result": {"message_id": 4321}
                }).encode("utf-8")
            else:
                resp.read.return_value = json.dumps({
                    "status": "success",
                    "data": {"id": "httpsms_hw_ok"}
                }).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        mock_urlopen.side_effect = _fake_urlopen

        app.config["TESTING"] = False
        try:
            with patch.dict(os.environ, {
                "TESTING": "false",
                "SMS_PROVIDER": "httpsms",
                "HTTPSMS_API_KEY": "uk_test_hw_key",
                "HTTPSMS_FROM_NUMBER": "+916363703957",
                "TELEGRAM_BOT_TOKEN": "123456:TEST_DYNAMIC_TG_TOKEN",
                "HARDWARE_USER_ID": str(self.user_id),
                "ALERT_PHONE_NUMBER": "9988776655",
                "TELEGRAM_CHAT_ID": "99887766"
            }):
                r_fall = self.client.post("/api/sos", json={
                    "device": "ESP32-SOS-01",
                    "trigger": "FALL_DETECTED",
                    "accel": 24.50
                })
                r_manual = self.client.post("/api/sos", json={
                    "device": "ESP32-SOS-01",
                    "trigger": "MANUAL_BUTTON",
                    "accel": 9.81
                })
        finally:
            app.config["TESTING"] = True

        self.assertEqual(r_fall.status_code, 200)
        self.assertEqual(r_manual.status_code, 200)
        for body in (r_fall.get_json(), r_manual.get_json()):
            summary = body["notifications"]["summary"]
            self.assertGreaterEqual(summary["sms_sent"], 1)
            self.assertGreaterEqual(summary["telegram_sent"], 1)

        called_urls = [call[0][0].full_url for call in mock_urlopen.call_args_list]
        self.assertTrue(any("api.httpsms.com/v1/messages/send" in u for u in called_urls))
        self.assertTrue(any("api.telegram.org/bot123456:TEST_DYNAMIC_TG_TOKEN/sendMessage" in u for u in called_urls))

    def test_09_hardware_fallback_real_contacts_when_target_empty(self):
        """If resolved hardware user has 0 contacts in production, fallback to saved real contacts."""
        import uuid
        from database import get_connection
        from werkzeug.security import generate_password_hash

        empty_email = f"empty_hw_{uuid.uuid4().hex[:8]}@gmail.com"
        empty_uid = create_user("Empty HW User", empty_email, generate_password_hash("Strong@123!"))
        app.config["TESTING"] = False
        try:
            with patch.dict(os.environ, {
                "SMS_PROVIDER": "mock",
                "HARDWARE_USER_ID": str(empty_uid),
                "ALERT_PHONE_NUMBER": "",
                "TELEGRAM_CHAT_ID": ""
            }):
                os.environ.pop("TESTING", None)
                res = self.client.post("/api/sos", json={
                    "device": "ESP32-SOS-01",
                    "trigger": "MANUAL_BUTTON",
                    "accel": 10.1
                })
        finally:
            os.environ["TESTING"] = "true"
            app.config["TESTING"] = True
            from database import delete_sos_event
            conn = get_connection()
            ev_ids = [r[0] for r in conn.execute("SELECT id FROM sos_events WHERE user_id = ?", (empty_uid,)).fetchall()]
            conn.close()
            for eid in ev_ids:
                delete_sos_event(empty_uid, eid)
            conn = get_connection()
            conn.execute("DELETE FROM users WHERE id = ?", (empty_uid,))
            conn.commit()
            conn.close()

        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertGreater(data["notifications"]["total_contacts"], 0)
        self.assertNotEqual(data["notifications"]["overall_status"], "no_contacts")


if __name__ == "__main__":
    unittest.main()

