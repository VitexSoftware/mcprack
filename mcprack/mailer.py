"""Minimal outbound-mail helper, used only for password-reset links.

Deliberately stdlib-only (smtplib/email) rather than pulling in Flask-Mail —
this is the one place mcprack sends email and it needs nothing beyond
"connect, optionally STARTTLS, optionally login, send".
"""

import html
import smtplib
from email.message import EmailMessage
from pathlib import Path

from flask import current_app

_MASCOT = Path(__file__).parent / "static" / "caterpillar-hero.png"


def smtp_configured():
    return bool(current_app.config["SMTP_HOST"])


def send_email(to_addr, subject, body, *, button_url=None, button_label=None):
    """Best-effort send. Returns True on success, False on any failure
    (logged, never raised) — callers must not let a broken mail server
    reveal whether an account/email exists."""
    cfg = current_app.config
    if not cfg["SMTP_HOST"]:
        current_app.logger.warning("send_email called but SMTP_HOST is not configured")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["SMTP_FROM"]
    msg["To"] = to_addr
    msg.set_content(body)
    _add_html_alternative(msg, body, button_url, button_label)

    try:
        with smtplib.SMTP(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=10) as smtp:
            if cfg["SMTP_USE_TLS"]:
                smtp.starttls()
            if cfg["SMTP_USERNAME"]:
                smtp.login(cfg["SMTP_USERNAME"], cfg["SMTP_PASSWORD"])
            smtp.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException):
        current_app.logger.exception("Failed to send email to %s", to_addr)
        return False


def _add_html_alternative(msg, body, button_url=None, button_label=None):
    """Attach an HTML alternative with the inline caterpillar mascot.

    The plain-text body stays the primary part; the mascot is embedded via
    a ``cid:`` reference so it shows without remote image loading. Falls
    back to text only if the image file is missing."""
    try:
        image = _MASCOT.read_bytes()
    except OSError:
        return
    paragraphs = "".join(
        f'<p style="margin:0 0 12px">{html.escape(par).replace(chr(10), "<br>")}</p>'
        for par in body.split("\n\n")
    )
    button = ""
    if button_url:
        button = (
            f'<p><a href="{html.escape(button_url, quote=True)}" '
            'style="display:inline-block;padding:10px 18px;background:#2f7d32;'
            'color:#fff;text-decoration:none;border-radius:6px">'
            f"{html.escape(button_label or button_url)}</a></p>"
        )
    msg.add_alternative(
        '<div style="font-family:sans-serif;max-width:560px;margin:auto">'
        '<img src="cid:mascot" alt="" width="560" '
        'style="max-width:100%;height:auto;border-radius:8px">'
        f"{paragraphs}{button}</div>",
        subtype="html",
    )
    msg.get_payload()[1].add_related(
        image, "image", "png", cid="<mascot>", disposition="inline"
    )
