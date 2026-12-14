"""
SOS Guardian - Authorized Email/Gmail Auth, Brute-Force Lockout & History Delete Tests
"""

import os
import sys
import uuid
import unittest
from unittest.mock import patch

BACKEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app import app, validate_email_address, validate_password_strength
from database import (
    initialize_database,
    create_user,
    get_user_by_email,
    create_sos_event,
    get_sos_event_by_id,
    get_notification_logs,
    log_notification,
    add_breadcrumb,
    get_breadcrumbs,
    get_connection,
    reset_login_failures
)
from werkzeug.security import generate_password_hash
from rate_limiter import rate_limiter


class TestAuthAndHistoryDelete(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._prev_testing = os.environ.get("TESTING")
        cls._prev_app_testing = app.config.get("TESTING")
        os.environ["TESTING"] = "true"
        initialize_database()
        cls.client = app.test_client()

    @classmethod
    def tearDownClass(cls):
        app.config["TESTING"] = cls._prev_app_testing
        if cls._prev_testing is None:
            os.environ.pop("TESTING", None)
        else:
            os.environ["TESTING"] = cls._prev_testing

    def setUp(self):
        rate_limiter.clear_all()
        app.config["TESTING"] = True

    def test_01_email_and_gmail_authorization_rules(self):
        """validate_email_address should catch typos, disposable domains, and invalid Gmail usernames."""
        with patch("app.socket.getaddrinfo") as mock_dns:
            mock_dns.return_value = [(2, 1, 6, "", ("142.250.190.5", 0))]

            # Typo hints (including dmail.com & gmial.com)
            ok, msg = validate_email_address("alice@gmial.com", verify_dns=True)
            self.assertFalse(ok)
            self.assertIn("gmail.com", msg)

            ok, msg = validate_email_address("jyothishgoud06@dmail.com", verify_dns=True)
            self.assertFalse(ok)
            self.assertIn("gmail.com", msg)

            # Non-Gmail domain must also be rejected when Gmail authorization is enforced
            ok, msg = validate_email_address("bob@yahoo.com", verify_dns=True)
            self.assertFalse(ok)
            self.assertIn("Unauthorized email domain", msg)

            # Disposable / fake domain
            ok, msg = validate_email_address("bob@mailinator.com", verify_dns=True)
            self.assertFalse(ok)
            self.assertIn("not allowed", msg)

            # Invalid short Gmail username (< 6 chars)
            ok, msg = validate_email_address("abc@gmail.com", verify_dns=True)
            self.assertFalse(ok)
            self.assertIn("Gmail", msg)

            # Invalid underscore in Gmail username
            ok, msg = validate_email_address("bad_user@gmail.com", verify_dns=True)
            self.assertFalse(ok)
            self.assertIn("Gmail", msg)

            # Valid authorized Gmail
            with patch("app.subprocess.run") as mock_dig:
                mock_dig.return_value.returncode = 0
                mock_dig.return_value.stdout = "5 gmail-smtp-in.l.google.com.\n"
                ok, msg = validate_email_address("jyothish.guardian@gmail.com", verify_dns=True)
                self.assertTrue(ok, f"Expected valid Gmail to pass, got: {msg}")

    def test_02_password_strength_enforcement(self):
        """Strict password validator must enforce length, case, digit, and special symbol."""
        self.assertFalse(validate_password_strength("password123", strict=True)[0])
        self.assertFalse(validate_password_strength("lowercase1!", strict=True)[0])
        self.assertFalse(validate_password_strength("NoDigits!!", strict=True)[0])
        self.assertFalse(validate_password_strength("NoSymbol123", strict=True)[0])
        self.assertTrue(validate_password_strength("Guardian@2026!", strict=True)[0])

    def test_03_register_without_otp_authorized_gmail(self):
        """Registration works in 1 step (no OTP) while enforcing strict email/password rules."""
        app.config["TESTING"] = False
        unique_gmail = f"guardian.{uuid.uuid4().hex[:10]}@gmail.com"

        with patch("app.socket.getaddrinfo") as mock_dns, patch("app.subprocess.run") as mock_dig:
            mock_dns.return_value = [(2, 1, 6, "", ("142.250.190.5", 0))]
            mock_dig.return_value.returncode = 0
            mock_dig.return_value.stdout = "5 gmail-smtp-in.l.google.com.\n"

            # Wrong / typo domain (e.g. @dmail.com) rejected even if DNS resolves
            typo_res = self.client.post("/api/auth/register", json={
                "name": "Test User",
                "email": "jyothishgoud06@dmail.com",
                "password": "Guardian@2026!"
            })
            self.assertEqual(typo_res.status_code, 400)
            self.assertIn("gmail.com", typo_res.get_json()["message"])

            # Non-Gmail domain rejected on registration
            yahoo_res = self.client.post("/api/auth/register", json={
                "name": "Test User",
                "email": "jyothishgoud06@yahoo.com",
                "password": "Guardian@2026!"
            })
            self.assertEqual(yahoo_res.status_code, 400)
            self.assertIn("Unauthorized email domain", yahoo_res.get_json()["message"])

            # Login with @dmail.com also rejected with helpful typo message
            login_typo_res = self.client.post("/api/auth/login", json={
                "email": "jyothishgoud06@dmail.com",
                "password": "Guardian@2026!"
            })
            self.assertEqual(login_typo_res.status_code, 400)
            self.assertIn("gmail.com", login_typo_res.get_json()["message"])

            # Weak password rejected
            bad_res = self.client.post("/api/auth/register", json={
                "name": "Test User",
                "email": unique_gmail,
                "password": "weak"
            })
            self.assertEqual(bad_res.status_code, 400)

            # Valid Gmail + strong password succeeds directly without OTP
            ok_res = self.client.post("/api/auth/register", json={
                "name": "Test User",
                "email": unique_gmail,
                "password": "Guardian@2026!"
            })
            self.assertEqual(ok_res.status_code, 201)
            self.assertTrue(ok_res.get_json()["success"])

            user = get_user_by_email(unique_gmail)
            self.assertIsNotNone(user)
            self.assertEqual(user["email_verified"], 1)

            # Clean up temporary user row
            conn = get_connection()
            conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))
            conn.commit()
            conn.close()

    def test_04_persistent_account_lockout_on_failed_logins(self):
        """5 wrong login attempts should persist account lockout in SQLite."""
        email = f"lockout_{uuid.uuid4().hex[:8]}@sosguardian.local"
        uid = create_user("Lock Test", email, generate_password_hash("Strong@123!"))

        try:
            for i in range(4):
                rate_limiter.clear_all()
                r = self.client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
                self.assertEqual(r.status_code, 401, f"Attempt #{i+1} should be 401")

            rate_limiter.clear_all()
            r5 = self.client.post("/api/auth/login", json={"email": email, "password": "WrongPassword!"})
            self.assertEqual(r5.status_code, 429)
            self.assertIn("locked", r5.get_json()["message"].lower())

            # Even with right password while locked, stays locked (429)
            rate_limiter.clear_all()
            r6 = self.client.post("/api/auth/login", json={"email": email, "password": "Strong@123!"})
            self.assertEqual(r6.status_code, 429)

            # Resetting failures unlocks account
            reset_login_failures(uid)
            rate_limiter.clear_all()
            r_ok = self.client.post("/api/auth/login", json={"email": email, "password": "Strong@123!"})
            self.assertEqual(r_ok.status_code, 200)
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            conn.commit()
            conn.close()

    def test_05_delete_sos_history_event_and_isolation(self):
        """DELETE /api/sos/history/<id> must enforce auth, ownership, and cascade cleanup."""
        u1 = create_user("Owner", f"owner_{uuid.uuid4().hex[:6]}@sosguardian.local", generate_password_hash("Pass@1234"))
        u2 = create_user("Other", f"other_{uuid.uuid4().hex[:6]}@sosguardian.local", generate_password_hash("Pass@1234"))
        try:
            event_id = create_sos_event(u1, 12.34, 76.60, "https://www.google.com/maps?q=12.34,76.60", "manual", "notification_sent")
            log_notification(event_id, None, "sms", "+919876543210", "sent", "mock")
            add_breadcrumb(event_id, 12.34, 76.60)

            # 1. Unauthenticated -> 401
            unauthed = app.test_client()
            self.assertEqual(unauthed.delete(f"/api/sos/history/{event_id}").status_code, 401)

            # 2. Other user -> 404
            with self.client.session_transaction() as sess:
                sess["user_id"] = u2
            self.assertEqual(self.client.delete(f"/api/sos/history/{event_id}").status_code, 404)
            self.assertIsNotNone(get_sos_event_by_id(event_id))

            # 3. Owner -> 200 + full cascade cleanup
            with self.client.session_transaction() as sess:
                sess["user_id"] = u1
            del_res = self.client.delete(f"/api/sos/history/{event_id}")
            self.assertEqual(del_res.status_code, 200)
            self.assertTrue(del_res.get_json()["success"])
            self.assertIsNone(get_sos_event_by_id(event_id))
            self.assertEqual(get_notification_logs(event_id), [])
            self.assertEqual(get_breadcrumbs(event_id), [])
        finally:
            conn = get_connection()
            conn.execute("DELETE FROM users WHERE id IN (?, ?)", (u1, u2))
            conn.commit()
            conn.close()


if __name__ == "__main__":
    unittest.main()
