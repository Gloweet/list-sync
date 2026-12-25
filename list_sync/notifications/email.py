"""
SMTP email notifications for ListSync.

Per-list digests: a list's owner can opt in to be emailed when new books are
requested from their list, and/or once those books become visible in Komga.
"""

import logging
import smtplib
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional


def get_smtp_config() -> Dict[str, Any]:
    """Load SMTP settings from the database (ConfigManager), Gmail-friendly defaults."""
    try:
        from ..config import ConfigManager
        config = ConfigManager()

        enabled = config.get_setting('smtp_enabled', False)
        if isinstance(enabled, str):
            enabled = enabled.lower() in ('true', '1', 'yes')

        port = config.get_setting('smtp_port', 587)
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = 587

        username = config.get_setting('smtp_username', '') or ''
        return {
            "enabled": bool(enabled),
            "host": config.get_setting('smtp_host', 'smtp.gmail.com') or 'smtp.gmail.com',
            "port": port,
            "username": username,
            "password": config.get_setting('smtp_password', '') or '',
            "from_email": config.get_setting('smtp_from_email', '') or username,
        }
    except Exception as e:
        logging.debug(f"Could not load SMTP config from database: {e}")
        return {"enabled": False, "host": "smtp.gmail.com", "port": 587, "username": "", "password": "", "from_email": ""}


def _split_addresses(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [part.strip() for part in str(value).replace(";", ",").split(",") if part.strip()]


def send_email(
    to_email: str,
    subject: str,
    body: str,
    smtp_config: Optional[Dict[str, Any]] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
) -> bool:
    """Send a plain-text email over SMTP with STARTTLS. Returns True on success."""
    cfg = smtp_config or get_smtp_config()

    if not cfg.get("enabled"):
        logging.debug("SMTP notifications disabled - skipping email")
        return False
    if not (cfg.get("host") and cfg.get("username") and cfg.get("password") and to_email):
        logging.warning("SMTP not fully configured or recipient missing - skipping email")
        return False

    cc_list = _split_addresses(cc)
    bcc_list = _split_addresses(bcc)
    recipients = [to_email] + cc_list + bcc_list

    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = subject
    message["From"] = cfg.get("from_email") or cfg["username"]
    message["To"] = to_email
    if cc_list:
        message["Cc"] = ", ".join(cc_list)
    if bcc_list:
        message["Bcc"] = ", ".join(bcc_list)

    try:
        payload = message.as_string()
        # Bcc recipients receive the mail via the SMTP envelope, not a header.
        if "Bcc" in message:
            del message["Bcc"]
            payload = message.as_string()
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as server:
            server.starttls()
            server.login(cfg["username"], cfg["password"])
            server.sendmail(message["From"], recipients, payload)
        logging.info(f"📧 Sent email notification to {to_email} (cc={cc_list}, bcc={bcc_list}): {subject}")
        return True
    except Exception as e:
        logging.error(f"Failed to send email to {to_email}: {e}")
        return False


def _format_books(items: List[Dict[str, Any]]) -> str:
    lines = []
    for book in items:
        title = book.get("title", "Unknown")
        author = book.get("author")
        lines.append(f"- {title}" + (f" ({author})" if author else ""))
    return "\n".join(lines)


def send_new_books_digest(
    list_name: str, provider_label: str, recipient: str, items: List[Dict[str, Any]],
    cc: Optional[str] = None, bcc: Optional[str] = None,
) -> bool:
    """Digest sent when books from a list were just requested via Shelfmark."""
    if not items or not recipient:
        return False
    count = len(items)
    plural = "s" if count > 1 else ""
    subject = f"\U0001F4DA {count} nouveau{plural} livre{plural} récupéré{plural} de la liste « {list_name} »"
    body = (
        f"{count} livre{plural} de la liste « {list_name} » ({provider_label}) "
        f"{'ont' if count > 1 else 'a'} été récupéré{plural} :\n\n"
        f"{_format_books(items)}\n"
    )
    return send_email(recipient, subject, body, cc=cc, bcc=bcc)


def send_available_digest(
    list_name: str, recipient: str, items: List[Dict[str, Any]],
    cc: Optional[str] = None, bcc: Optional[str] = None,
) -> bool:
    """Digest sent once previously-requested books are visible in Komga."""
    if not items or not recipient:
        return False
    count = len(items)
    plural = "s" if count > 1 else ""
    subject = f"\U0001F4D6 {count} livre{plural} téléchargé{plural} et disponible{plural} dans Komga"
    body = (
        f"{count} livre{plural} de la liste « {list_name} » "
        f"{'sont' if count > 1 else 'est'} maintenant disponible{plural} dans Komga :\n\n"
        f"{_format_books(items)}\n"
    )
    return send_email(recipient, subject, body, cc=cc, bcc=bcc)
