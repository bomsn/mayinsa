"""Stdlib SMTP transactional email sender (AWS SES or standard STARTTLS/SMTPS).

Keeps zero external dependencies so the core local install never changes. Fails loudly
on invalid headers or SMTP errors rather than swallowing delivery failures.
"""

from __future__ import annotations

import email.utils
import logging
import smtplib
import ssl
from email.headerregistry import Address
from email.message import EmailMessage
from urllib.parse import urlsplit

from .. import names
from ..config import get_settings
from .errors import InvalidInput
from .letter import Letter

logger = logging.getLogger(names.APP)

_TIMEOUT_SECONDS = 10
_IMPLICIT_TLS_PORTS = (465, 2465)


def _clean_header(value: str, label: str) -> str:
    text = (value or "").strip()
    if not text or "\r" in text or "\n" in text:
        raise InvalidInput(f"invalid {label}")
    return text


def _format_sender(raw: str) -> tuple[str | Address, str]:
    cleaned = _clean_header(raw, "sender address")
    display, addr = email.utils.parseaddr(cleaned)
    if "@" not in addr or any(c in addr for c in " ,;<>\"'"):
        raise InvalidInput("invalid sender address")
    domain = addr.split("@", 1)[1]
    if display:
        return Address(display_name=display, addr_spec=addr), domain
    return addr, domain


def send_email(to_email: str, subject: str, text_body: str, html_body: str | None = None) -> None:
    """Send one transactional email over SMTPS (465/2465) or STARTTLS (587/25)."""
    settings = get_settings()
    if not settings.smtp_host:
        raise RuntimeError("SMTP_HOST is not configured")

    recipient = _clean_header(to_email, "recipient email")
    if "," in recipient or ";" in recipient or any(c.isspace() for c in recipient):
        raise InvalidInput("invalid recipient email")
    clean_subject = _clean_header(subject, "email subject")
    sender_hdr, sender_domain = _format_sender(settings.smtp_from)

    msg = EmailMessage()
    msg["From"] = sender_hdr
    msg["To"] = recipient
    msg["Subject"] = clean_subject
    msg["Date"] = email.utils.formatdate(localtime=False)
    msg["Message-ID"] = email.utils.make_msgid(domain=sender_domain)
    # Written by a program for one person: no "out of office" is sent back to it.
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    ctx = ssl.create_default_context()
    if settings.smtp_port in _IMPLICIT_TLS_PORTS:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port,
                              timeout=_TIMEOUT_SECONDS, context=ctx) as client:
            if settings.smtp_user:
                client.login(settings.smtp_user, settings.smtp_password or "")
            client.send_message(msg)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port,
                          timeout=_TIMEOUT_SECONDS) as client:
            client.ehlo()
            client.starttls(context=ctx)
            client.ehlo()
            if settings.smtp_user:
                client.login(settings.smtp_user, settings.smtp_password or "")
            client.send_message(msg)
    logger.info("sent transactional email")  # a subject can hold a code


def _send_letter(to_email: str, letter: Letter, address: str) -> None:
    """``address``: a page of this server, which also has the pictures."""
    at = urlsplit(address)
    send_email(to_email, letter.subject, letter.plain(), letter.drawn(f"{at.scheme}://{at.netloc}"))


def send_verification_email(to_email: str, verify_url: str, name: str | None = None) -> None:
    """Send an account verification link (24h expiry)."""
    product = names.DISPLAY_NAME
    _send_letter(to_email, Letter(
        f"Verify your {product} email address", f"Welcome, {name}." if name else "Welcome.",
        (f"Confirm your email address to activate your {product} workspace.",),
        why=f"You get this because this address was used to sign up for {product}.",
        button=("Verify email address", verify_url),
        after=("This link expires in 24 hours. If you did not create an account, you can ignore "
               "this email.",)), verify_url)


def send_password_reset_email(to_email: str, reset_url: str) -> None:
    """Send a password reset link (1h expiry)."""
    product = names.DISPLAY_NAME
    _send_letter(to_email, Letter(
        f"Reset your {product} password", "Choose a new password",
        (f"Someone requested a password reset for your {product} account.",),
        why=f"You get this because you have a {product} account.", picture="key",
        button=("Reset your password", reset_url),
        after=("This link expires in 1 hour. If you did not request this, you can safely ignore "
               "this email.",)), reset_url)
