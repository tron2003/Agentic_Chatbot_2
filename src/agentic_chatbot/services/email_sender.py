"""
Sends account emails: confirm your address, reset your password.

Three ways to deliver, picked from the settings, first match wins:

1. ``BREVO_API_KEY``: Brevo's HTTP API over HTTPS (port 443). For hosts that
   block SMTP ports, like Render's free tier. Brevo's free plan sends 300 emails
   a day and works without a domain: ``EMAIL_FROM`` only has to be a sender
   address verified in Brevo.
2. ``SMTP_HOST``: any SMTP server (Postmark, SES, Mailgun, Gmail with an app
   password).
3. Neither: the message, link included, is written to the server log, so
   accounts work in development without an email service. Production refuses
   sign-ups without email (api/routes/auth.py says so in its error).

Sending never raises: the request still succeeds and the user can ask for the
email again. Failures are logged with the provider's reason.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import Literal

from agentic_chatbot.core.settings import get_settings

logger = logging.getLogger(__name__)

BREVO_URL = "https://api.brevo.com/v3/smtp/email"
Delivery = Literal["brevo", "smtp", "log"]


def delivery() -> Delivery:
    s = get_settings()
    if s.brevo_api_key.strip():
        return "brevo"
    if s.smtp_host.strip():
        return "smtp"
    return "log"


def email_configured() -> bool:
    return delivery() != "log"


def _sender() -> tuple[str, str]:
    """(address, display name). EMAIL_FROM may be "me@gmail.com" or "Reittiä <me@gmail.com>"."""
    s = get_settings()
    name_in_from, address = parseaddr(s.email_from)
    address = address or s.smtp_username or (f"no-reply@{s.smtp_host}" if s.smtp_host else "")
    return address, (s.email_from_name or name_in_from or s.app_name)


def _send_smtp(msg: EmailMessage) -> None:
    s = get_settings()
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
        if s.smtp_starttls:
            smtp.starttls()
        if s.smtp_username:
            smtp.login(s.smtp_username, s.smtp_password)
        smtp.send_message(msg)


async def _send_brevo(to: str, subject: str, text: str) -> None:
    import httpx

    address, name = _sender()
    if not address:
        raise RuntimeError("EMAIL_FROM is not set (it must be a sender verified in Brevo)")
    payload = {"sender": {"email": address, "name": name}, "to": [{"email": to}],
               "subject": subject, "textContent": text}
    headers = {"api-key": get_settings().brevo_api_key.strip(), "accept": "application/json"}
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(BREVO_URL, json=payload, headers=headers)
    if resp.status_code >= 400:
        # Brevo answers {"code": "...", "message": "..."}; the key itself never appears in it.
        try:
            reason = resp.json().get("message") or resp.text
        except ValueError:
            reason = resp.text
        raise RuntimeError(f"Brevo answered {resp.status_code}: {str(reason)[:200]}")


async def send_email(to: str, subject: str, text: str) -> None:
    """Send a plain-text email, or log it when no email service is configured. Never raises."""
    how = delivery()
    if how == "log":
        logger.warning("Email not sent (no BREVO_API_KEY or SMTP_HOST). To: %s | %s\n%s", to, subject, text)
        return
    try:
        if how == "brevo":
            await _send_brevo(to, subject, text)
        else:
            address, name = _sender()
            msg = EmailMessage()
            msg["From"] = formataddr((name, address)) if name else address
            msg["To"] = to
            msg["Subject"] = subject
            msg.set_content(text)
            await asyncio.to_thread(_send_smtp, msg)
        logger.info("Email sent via %s", how, extra={"subject": subject})
    except Exception as exc:  # noqa: BLE001 - the request still succeeds; the user can ask for the email again
        logger.error("Couldn't send email to %s via %s: %s", to, how, exc)
