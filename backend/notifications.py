"""
SOS Guardian - Multi-Channel Emergency Notification Service
Orchestrates emergency distress dispatches across SMS, Telegram, and Push.
Tracks per-channel delivery results and logs history in SQLite.
"""

import os
from providers.telegram_provider import telegram_provider, TelegramProvider
from providers.sms_provider import (
    get_sms_provider,
    format_emergency_sms,
    format_test_sms,
    Fast2SMSProvider,
    HttpSMSProvider,
    MockSMSProvider,
    TwilioSMSProvider
)
from providers.fcm_provider import fcm_provider
from database import log_notification, update_sos_event_status, get_contacts as db_get_contacts


def send_httpsms_alert(phone_numbers, message_text):
    """
    Dispatch cellular text messages directly to emergency contact phone numbers via httpSMS.
    Calls https://api.httpsms.com/v1/messages/send
    Headers: x-api-key: <HTTPSMS_API_KEY>, Content-Type: application/json, Accept: application/json.
    Ensures destination phone numbers are formatted in standard E.164 (e.g. +91 for Indian numbers).
    Safely falls back to mock simulation if credentials are unconfigured or missing.
    Returns single result dict (if phone_numbers is str) or list of result dicts.
    """
    provider = HttpSMSProvider()
    is_single = isinstance(phone_numbers, str)
    numbers = [phone_numbers] if is_single else list(phone_numbers or [])

    if not provider.is_configured():
        fallback = MockSMSProvider()
        results = []
        for raw_phone in numbers:
            phone_e164 = HttpSMSProvider.format_e164(str(raw_phone).strip())
            sim_res = fallback.send_sms(phone_e164, message_text)
            sim_res["fallback_reason"] = "httpSMS credentials missing; safely simulated via mock provider."
            results.append(sim_res)
        return results[0] if is_single and results else results

    results = []
    for raw_phone in numbers:
        phone_e164 = HttpSMSProvider.format_e164(str(raw_phone).strip())
        res = provider.send_sms(phone_e164, message_text)
        results.append(res)

    return results[0] if is_single and results else results


def format_escalation_sms(user_name, escalation_level, maps_url=None, latitude=None, longitude=None):
    """Format emergency escalation SMS when primary contacts do not acknowledge."""
    if latitude is not None and longitude is not None:
        pin_url = f"https://www.google.com/maps?q={latitude},{longitude}"
        loc_text = f"📍 Location:\n{pin_url}"
    elif maps_url:
        loc_text = f"📍 Location:\n{maps_url}"
    else:
        loc_text = "📍 Location: GPS Unavailable"

    return (
        f"🚨 SOS ESCALATION ALERT (Tier {escalation_level})!\n\n"
        f"CRITICAL: Distress signal from {user_name} was NOT yet acknowledged by initial contacts!\n\n"
        f"{loc_text}\n\n"
        f"Immediate assistance needed. Please check on this person or call emergency responders!"
    )


class NotificationService:
    """
    Central emergency notification orchestrator.
    Handles multichannel dispatch (Telegram, SMS, FCM) with full error recovery,
    per-recipient delivery tracking, and persistent database auditing.
    """

    def __init__(self, custom_sms_provider=None):
        self.telegram = telegram_provider
        self.fcm = fcm_provider
        self._custom_sms = custom_sms_provider

    @property
    def sms(self):
        """Dynamically fetch active SMS provider based on current environment or instance."""
        if self._custom_sms is not None:
            return self._custom_sms
        return get_sms_provider()

    def send_emergency_alerts(
        self,
        sos_event_id,
        user_name,
        trigger_type,
        latitude,
        longitude,
        maps_url,
        contacts=None,
        user_id=None,
        hardware_info=None
    ):
        """
        Dispatch emergency alerts to all configured contacts across all active channels.
        Pulls saved numbers from SQLite if contacts list is not explicitly passed.
        Logs every attempt in the database and updates overall SOS event status.
        """
        # Pull saved contacts directly from SQLite if not explicitly passed
        if contacts is None and user_id is not None:
            contacts = db_get_contacts(user_id)
        elif contacts is None:
            contacts = []
        else:
            contacts = list(contacts)

        if hardware_info is not None:
            raw_env_phones = os.getenv("ALERT_PHONE_NUMBER") or os.getenv("HTTPSMS_TO_NUMBER") or ""
            raw_env_tgs = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_DEFAULT_CHAT_ID") or ""
            env_phones = [p.strip() for p in raw_env_phones.split(",") if p.strip()]
            env_tgs = [t.strip() for t in raw_env_tgs.split(",") if t.strip()]

            existing_phones = set()
            for c in contacts:
                if c.get("phone"):
                    p_str = str(c.get("phone")).strip()
                    existing_phones.add(p_str)
                    existing_phones.add(HttpSMSProvider.format_e164(p_str))
            existing_tgs = {str(c.get("telegram_chat_id")).strip() for c in contacts if c.get("telegram_chat_id")}

            new_phones = [p for p in env_phones if p not in existing_phones and HttpSMSProvider.format_e164(p) not in existing_phones]
            new_tgs = [t for t in env_tgs if t not in existing_tgs]
            max_env = max(len(new_phones), len(new_tgs))
            for idx in range(max_env):
                contacts.append({
                    "id": None,
                    "name": "Configured Env Guardian" if idx == 0 else f"Configured Env Guardian #{idx + 1}",
                    "phone": new_phones[idx] if idx < len(new_phones) else None,
                    "telegram_chat_id": new_tgs[idx] if idx < len(new_tgs) else None
                })

        active_provider = os.getenv("SMS_PROVIDER", "mock").strip().lower()
        httpsms_ready = HttpSMSProvider().is_configured()
        telegram_ready = self.telegram.is_configured()
        print(
            f"📣 [NotificationService] Dispatching event_id={sos_event_id} user='{user_name}' "
            f"trigger='{trigger_type}' hardware={bool(hardware_info)} contacts={len(contacts)} "
            f"SMS_PROVIDER={active_provider} httpSMS_configured={httpsms_ready} "
            f"Telegram_configured={telegram_ready}",
            flush=True
        )
        if active_provider == "mock" and os.getenv("TESTING") != "true":
            print(
                "⚠️ [NotificationService] SMS_PROVIDER is set to 'mock'. Real SMS will NOT be sent! "
                "Set SMS_PROVIDER=httpsms in Render/Environment to enable live SMS.",
                flush=True
            )

        if not contacts:
            print(
                "⚠️ [NotificationService] NO CONTACTS AVAILABLE — skipping SMS/Telegram dispatch "
                "(add an emergency contact in the dashboard or set ALERT_PHONE_NUMBER / TELEGRAM_CHAT_ID).",
                flush=True
            )
            if sos_event_id:
                update_sos_event_status(sos_event_id, "no_contacts")
            return {
                "overall_status": "no_contacts",
                "total_contacts": 0,
                "dispatches": [],
                "summary": {
                    "sms_sent": 0,
                    "sms_simulated": 0,
                    "sms_failed": 0,
                    "telegram_sent": 0,
                    "telegram_simulated": 0,
                    "telegram_failed": 0
                }
            }

        sms_body = format_emergency_sms(
            user_name,
            trigger_type,
            maps_url=maps_url,
            latitude=latitude,
            longitude=longitude,
            hardware_info=hardware_info
        )
        telegram_body = TelegramProvider.format_emergency_message(
            user_name,
            trigger_type,
            latitude,
            longitude,
            maps_url,
            hardware_info=hardware_info
        )

        dispatches = []
        metrics = {
            "sms_sent": 0,
            "sms_simulated": 0,
            "sms_failed": 0,
            "telegram_sent": 0,
            "telegram_simulated": 0,
            "telegram_failed": 0
        }

        for contact in contacts:
            contact_id = contact.get("id")
            contact_name = contact.get("name", "Unknown Contact")
            phone = contact.get("phone")
            telegram_chat_id = contact.get("telegram_chat_id")

            contact_dispatch = {
                "contact_id": contact_id,
                "name": contact_name,
                "phone": phone,
                "telegram_chat_id": telegram_chat_id,
                "channels": {}
            }

            # ----------------------------------------------------
            # 1. SMS CHANNEL
            # ----------------------------------------------------
            if phone:
                try:
                    active_provider = os.getenv("SMS_PROVIDER", "mock").strip().lower()
                    if os.getenv("TESTING") == "true":
                        sms_result = MockSMSProvider().send_sms(phone, sms_body)
                    elif self._custom_sms is None and active_provider == "httpsms":
                        sms_result = send_httpsms_alert(phone, sms_body)
                    else:
                        sms_result = self.sms.send_sms(phone, sms_body)
                    sms_status = sms_result.get("status", "sent" if sms_result.get("success") else "failed")
                    sms_provider_name = sms_result.get("provider", "mock")
                    error_msg = sms_result.get("error")

                    if sms_status == "sent":
                        metrics["sms_sent"] += 1
                    elif sms_status == "simulated":
                        metrics["sms_simulated"] += 1
                    else:
                        metrics["sms_failed"] += 1

                    contact_dispatch["channels"]["sms"] = {
                        "status": sms_status,
                        "provider": sms_provider_name,
                        "error": error_msg
                    }

                    if sos_event_id:
                        log_notification(
                            sos_event_id=sos_event_id,
                            contact_id=contact_id,
                            channel="sms",
                            recipient=phone,
                            status=sms_status,
                            provider=sms_provider_name,
                            error_message=error_msg
                        )

                except Exception as ex:
                    print(f"⚠️ NotificationService SMS exception for contact #{contact_id}: {ex}")
                    metrics["sms_failed"] += 1
                    contact_dispatch["channels"]["sms"] = {
                        "status": "failed",
                        "provider": "unknown",
                        "error": str(ex)
                    }
                    if sos_event_id:
                        log_notification(
                            sos_event_id=sos_event_id,
                            contact_id=contact_id,
                            channel="sms",
                            recipient=phone,
                            status="failed",
                            provider="unknown",
                            error_message=str(ex)
                        )

            # ----------------------------------------------------
            # 2. TELEGRAM CHANNEL
            # ----------------------------------------------------
            if telegram_chat_id:
                try:
                    tg_result = self.telegram.send_message(telegram_chat_id, telegram_body)
                    tg_status = tg_result.get("status", "sent" if tg_result.get("success") else "failed")
                    tg_provider_name = tg_result.get("provider", "telegram")
                    tg_error = tg_result.get("error")

                    if tg_status == "sent":
                        metrics["telegram_sent"] += 1
                    elif tg_status == "simulated":
                        metrics["telegram_simulated"] += 1
                    else:
                        metrics["telegram_failed"] += 1

                    contact_dispatch["channels"]["telegram"] = {
                        "status": tg_status,
                        "provider": tg_provider_name,
                        "error": tg_error
                    }

                    if sos_event_id:
                        log_notification(
                            sos_event_id=sos_event_id,
                            contact_id=contact_id,
                            channel="telegram",
                            recipient=telegram_chat_id,
                            status=tg_status,
                            provider=tg_provider_name,
                            error_message=tg_error
                        )

                except Exception as ex:
                    print(f"⚠️ NotificationService Telegram exception for contact #{contact_id}: {ex}")
                    metrics["telegram_failed"] += 1
                    contact_dispatch["channels"]["telegram"] = {
                        "status": "failed",
                        "provider": "telegram",
                        "error": str(ex)
                    }
                    if sos_event_id:
                        log_notification(
                            sos_event_id=sos_event_id,
                            contact_id=contact_id,
                            channel="telegram",
                            recipient=telegram_chat_id,
                            status="failed",
                            provider="telegram",
                            error_message=str(ex)
                        )

            dispatches.append(contact_dispatch)

        # ----------------------------------------------------
        # AGGREGATE OVERALL STATUS
        # ----------------------------------------------------
        total_sent = metrics["sms_sent"] + metrics["telegram_sent"]
        total_simulated = metrics["sms_simulated"] + metrics["telegram_simulated"]
        total_failed = metrics["sms_failed"] + metrics["telegram_failed"]

        if total_sent > 0:
            overall_status = "notification_sent"
        elif total_simulated > 0:
            overall_status = "simulated"
        elif total_failed > 0:
            overall_status = "delivery_failed"
        else:
            overall_status = "received"

        if sos_event_id:
            update_sos_event_status(sos_event_id, overall_status)

        return {
            "overall_status": overall_status,
            "total_contacts": len(contacts),
            "dispatches": dispatches,
            "summary": metrics
        }

    def send_test_notification(self, contact, user_name="You"):
        """
        Test notifications for an individual contact without triggering emergency sirens.
        Allows immediate verification of contact details (SMS and Telegram).
        """
        results = {}
        phone = contact.get("phone")
        telegram_chat_id = contact.get("telegram_chat_id")

        if phone:
            test_sms = format_test_sms(user_name)
            active_provider = os.getenv("SMS_PROVIDER", "mock").strip().lower()
            if os.getenv("TESTING") == "true":
                results["sms"] = MockSMSProvider().send_sms(phone, test_sms)
            elif self._custom_sms is None and active_provider == "httpsms":
                results["sms"] = send_httpsms_alert(phone, test_sms)
            else:
                results["sms"] = self.sms.send_sms(phone, test_sms)

        if telegram_chat_id:
            test_tg = TelegramProvider.format_test_message(user_name)
            results["telegram"] = self.telegram.send_message(telegram_chat_id, test_tg)

        return results

    def send_escalation_alerts(
        self,
        sos_event_id,
        user_name,
        escalation_level,
        latitude,
        longitude,
        maps_url,
        contacts
    ):
        """
        Dispatch escalated emergency alerts to contacts when primary contacts fail to acknowledge.
        """
        if not contacts:
            return {
                "success": False,
                "message": "No contacts configured for escalation.",
                "dispatches": []
            }

        sms_body = format_escalation_sms(
            user_name,
            escalation_level,
            maps_url=maps_url,
            latitude=latitude,
            longitude=longitude
        )

        loc_html = f'<a href="{maps_url}">🗺️ Open in Google Maps</a>\n<code>Coordinates: {latitude}, {longitude}</code>' if maps_url else '<i>⚠️ Location unavailable</i>'
        telegram_body = (
            f"🚨 <b>SOS ESCALATION ALERT (Tier {escalation_level})!</b>\n\n"
            f"⚠️ <b>CRITICAL:</b> Distress signal from <b>{user_name}</b> was not yet acknowledged by initial contacts!\n\n"
            f"<b>📍 Emergency Location:</b>\n"
            f"{loc_html}\n\n"
            f"⚠️ <b>Action Required:</b> Please check on this person immediately or contact emergency responders!"
        )

        dispatches = []
        for contact in contacts:
            contact_id = contact.get("id")
            contact_name = contact.get("name", "Unknown Contact")
            phone = contact.get("phone")
            telegram_chat_id = contact.get("telegram_chat_id")

            contact_dispatch = {
                "contact_id": contact_id,
                "name": contact_name,
                "phone": phone,
                "telegram_chat_id": telegram_chat_id,
                "channels": {}
            }

            if phone:
                try:
                    active_provider = os.getenv("SMS_PROVIDER", "mock").strip().lower()
                    if os.getenv("TESTING") == "true":
                        res = MockSMSProvider().send_sms(phone, sms_body)
                    elif self._custom_sms is None and active_provider == "httpsms":
                        res = send_httpsms_alert(phone, sms_body)
                    else:
                        res = self.sms.send_sms(phone, sms_body)
                    st = res.get("status", "sent" if res.get("success") else "failed")
                    contact_dispatch["channels"]["sms"] = {"status": st, "provider": res.get("provider", "mock")}
                    if sos_event_id:
                        log_notification(
                            sos_event_id=sos_event_id,
                            contact_id=contact_id,
                            channel="sms_escalation",
                            recipient=phone,
                            status=st,
                            provider=res.get("provider", "mock")
                        )
                except Exception as ex:
                    contact_dispatch["channels"]["sms"] = {"status": "failed", "error": str(ex)}

            if telegram_chat_id:
                try:
                    res_tg = self.telegram.send_message(telegram_chat_id, telegram_body)
                    st_tg = res_tg.get("status", "sent" if res_tg.get("success") else "failed")
                    contact_dispatch["channels"]["telegram"] = {"status": st_tg, "provider": "telegram"}
                    if sos_event_id:
                        log_notification(
                            sos_event_id=sos_event_id,
                            contact_id=contact_id,
                            channel="telegram_escalation",
                            recipient=telegram_chat_id,
                            status=st_tg,
                            provider="telegram"
                        )
                except Exception as ex:
                    contact_dispatch["channels"]["telegram"] = {"status": "failed", "error": str(ex)}

            dispatches.append(contact_dispatch)

        return {
            "success": True,
            "escalation_level": escalation_level,
            "total_contacts": len(contacts),
            "dispatches": dispatches
        }

    def send_sms(self, phone, message):
        """Backward-compatible helper method."""
        if os.getenv("TESTING") == "true":
            return MockSMSProvider().send_sms(phone, message)
        active_provider = os.getenv("SMS_PROVIDER", "mock").strip().lower()
        if self._custom_sms is None and active_provider == "httpsms":
            return send_httpsms_alert(phone, message)
        return self.sms.send_sms(phone, message)


notification_service = NotificationService()
