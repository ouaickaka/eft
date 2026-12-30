"""ResourceAccess: send feedback emails through iCloud SMTP (write path; read-only IMAP remains separate)."""

from __future__ import annotations

import json
import logging
import smtplib
import ssl
from email.message import EmailMessage

from eft.utilities import config
from eft.utilities.config import require_secret

log = logging.getLogger(__name__)
SENT_FILE = "feedback_sent.json"


def _sent_path():
    return config.DATA_DIR / SENT_FILE


def load_sent() -> dict:
    try:
        data = json.loads(_sent_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_sent(sent: dict) -> None:
    _sent_path().write_text(json.dumps(sent, indent=1) + "\n")


def send_feedback(msg_id: str, to_address: str, subject: str, body: str) -> bool:
    """Send one feedback request once per reply. Returns True when sent or already sent."""
    sent = load_sent()
    if msg_id in sent:
        return False
    if not config.MAIL.get("send_feedback", False):
        return False
    if config.stop_file().exists():
        log.info("STOP is set: feedback email not sent")
        return False
    message = EmailMessage()
    message["From"] = config.OWNER_EMAIL
    message["To"] = to_address
    message["Subject"] = subject
    message.set_content(body)
    password = require_secret("icloud")
    host = str(config.MAIL.get("smtp_host", "smtp.mail.me.com"))
    port = int(config.MAIL.get("smtp_port", 465))
    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=context) as smtp:
            smtp.login(config.MAILBOX_USER, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(config.MAILBOX_USER, password)
            smtp.send_message(message)
    sent[msg_id] = {"to": to_address, "subject": subject}
    _save_sent(sent)
    log.info("feedback request sent to %s", to_address)
    return True
