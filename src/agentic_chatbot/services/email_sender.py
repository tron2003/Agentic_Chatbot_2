"""
Sends account emails: confirm your address, reset your password.

With ``SMTP_HOST`` set, mail goes through that server (any provider with SMTP:
Resend, Postmark, SES, Mailgun, Gmail with an app password). Without it the
message, link included, is written to the server log, so accounts work in
development without an email service. Production refuses to start sign-ups
without SMTP (api/routes/auth.py says so in its error).
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage

from agentic_chatbot.core.settings import get_settings

logger = logging.getLogger(__name__)


def email_configured() -> bool:
    return bool(get_settings().smtp_host.strip())


def _send_smtp(msg: EmailMessage) -> None:
    s = get_settings()
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
        if s.smtp_starttls:
            smtp.starttls()
        if s.smtp_username:
            smtp.login(s.smtp_username, s.smtp_password)
        smtp.send_message(msg)


async def send_email(to: str, subject: str, text: str) -> None:
    """Send a plain-text email, or log it when no SMTP server is configured. Never raises."""
    s = get_settings()
    if not email_configured():
        logger.warning("Email not sent (SMTP_HOST is not set). To: %s | %s\n%s", to, subject, text)
        return
    msg = EmailMessage()
    msg["From"] = s.email_from or s.smtp_username or f"no-reply@{s.smtp_host}"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    try:
        await asyncio.to_thread(_send_smtp, msg)
    except Exception as exc:  # noqa: BLE001 - the request still succeeds; the user can ask for the email again
        logger.error("Couldn't send email to %s: %s", to, exc)
