"""Every email says the same with and without its drawing, and names nothing it doesn't have."""

from __future__ import annotations

import html
import re
from email.message import EmailMessage
from pathlib import Path

import pytest

from mayinsa import config
from mayinsa.core import letter, mailer
from mayinsa.core.letter import Foot, Letter

BASE = "https://memory.example"
WEB = Path(letter.__file__).parents[1] / "interfaces" / "web"
FULL = Letter("A <subject>", "A title & more", ("First line.", "Second <b>line</b>."),
              why="Because you asked.", picture="key", button=("Press \"it\"", f"{BASE}/go?a=1&b=2#half"),
              code="482913", after=("Afterwards.",), note="Not to miss.", link=("Or this", f"{BASE}/other"))
FOOT = Foot("Example Ltd", (("Privacy", f"{BASE}/privacy"),), "help@example.com")


def _seen(drawn: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", drawn.split("<body", 1)[1])).split())


def test_what_is_drawn_is_in_the_plain_text_too():
    plain, seen = FULL.plain(FOOT), _seen(FULL.drawn(BASE, FOOT))
    for said in (FULL.title, *FULL.lines, FULL.code, *FULL.after, FULL.note, FULL.why, "Press \"it\"",
                 "Or this", "Example Ltd", "Privacy", "help@example.com"):
        assert said in plain, said
        assert " ".join(said.split()) in seen, said
    for to in (FULL.button[1], FULL.link[1], FOOT.links[0][1]):
        assert to in plain
        assert f'href="{html.escape(to)}"' in FULL.drawn(BASE, FOOT)


def test_nothing_written_in_a_letter_becomes_markup():
    assert "<b>line</b>" not in FULL.drawn(BASE, FOOT)
    assert "<title>A &lt;subject&gt;</title>" in FULL.drawn(BASE, FOOT)


def test_a_letter_loads_only_the_pictures_everybody_gets():
    drawn = FULL.drawn(BASE, FOOT)
    assert re.findall(r'src="([^"]+)"', drawn) == [f"{BASE}/assets/mail/logo.png",
                                                   f"{BASE}/assets/mail/key.jpg"]
    assert "<script" not in drawn and "url(" not in drawn


@pytest.mark.parametrize("file", ["logo.png", *(f"{name}.jpg" for name in letter.PICTURES)])
def test_every_picture_is_there_and_small(file):
    size = (WEB / "mail" / file).stat().st_size
    assert 1_000 < size < 40_000


def test_the_preview_never_shows_the_code():
    hidden = FULL.drawn(BASE).split("mso-hide:all", 1)[1].split("</div>", 1)[0]
    assert "First line." in hidden and FULL.code not in hidden


def test_a_letter_is_small_enough_to_be_shown_whole():
    """Gmail cuts a message off at 102 KB."""
    assert len(FULL.drawn(BASE, FOOT).encode()) < 20_000


def test_what_leaves_has_both_versions_and_asks_for_no_automatic_answer(monkeypatch):
    sent: list[EmailMessage] = []

    class _Line:
        def __init__(self, *a, **k): ...
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): ...
        def send_message(self, message): sent.append(message)

    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", _Line)
    for name, value in (("SMTP_HOST", "smtp.example"), ("SMTP_PORT", "465"),
                        ("SMTP_FROM", "Example <hello@example.com>")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(mailer, "get_settings", config.load_settings)
    mailer.send_password_reset_email("somebody@example.org", f"{BASE}/reset-password?token=t0k")
    message, = sent
    assert [part.get_content_type() for part in message.iter_parts()] == ["text/plain", "text/html"]
    assert message["Auto-Submitted"] == "auto-generated"
    assert message["Message-ID"].endswith("@example.com>")
    plain, drawn = (part.get_content() for part in message.iter_parts())
    assert f"{BASE}/reset-password?token=t0k" in plain
    assert f"{BASE}/assets/mail/key.jpg" in drawn
