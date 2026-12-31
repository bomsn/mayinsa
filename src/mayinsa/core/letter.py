"""How every email looks: one letter, said twice, as plain text and drawn.

Tables and styles on each element, because that is all the mail programs agree on. Pictures come
from this server under one address for everybody, so opening a letter tells nobody anything; a
letter reads the same without them. A link is always the real address, never one that counts.
"""

from __future__ import annotations

import html
from collections.abc import Iterator
from dataclasses import dataclass

from .. import names

_FONT = "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_INK, _SOFT, _DEEP, _PAPER, _NOTE = "#2a0c18", "#6b4350", "#2a0714", "#f1e4dc", "#fdeccb"
_TABLE = 'role="presentation" cellpadding="0" cellspacing="0" border="0"'
_WIDTH = 560

PICTURES = ("key", "letter", "lost", "connect")  # web/mail/


@dataclass(frozen=True)
class Foot:
    """Who sent it, at the end of every letter."""
    company: str = ""
    links: tuple[tuple[str, str], ...] = ()
    contact: str = ""


@dataclass(frozen=True)
class Letter:
    subject: str
    title: str
    lines: tuple[str, ...]
    why: str  # why this person gets it
    picture: str = "letter"
    button: tuple[str, str] | None = None  # its words, and where it leads
    code: str = ""
    after: tuple[str, ...] = ()
    note: str = ""  # the one thing not to miss
    link: tuple[str, str] | None = None

    def plain(self, foot: Foot = Foot()) -> str:
        parts = [self.title, *self.lines, self.code]
        parts += [f"{words}:\n{to}" for words, to in filter(None, (self.button,))]
        parts += [*self.after, self.note]
        parts += [f"{words}:\n{to}" for words, to in filter(None, (self.link,))]
        end = [self.why, foot.contact and f"Questions? Write to {foot.contact}", foot.company,
               *(f"{words}: {to}" for words, to in foot.links)]
        return "\n\n".join(filter(None, parts)) + "\n\n-- \n" + "\n".join(filter(None, end)) + "\n"

    def drawn(self, base: str, foot: Foot = Foot()) -> str:
        """``base``: where this server is reached, for the pictures."""
        name, art = html.escape(names.DISPLAY_NAME), html.escape(f"{base}/assets/mail")
        return (
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="color-scheme" content="light only">'
            '<meta name="supported-color-schemes" content="light">'
            f"<title>{html.escape(self.subject)}</title></head>"
            f'<body style="margin:0;padding:0;background:{_PAPER}">{_preview(self)}'
            f'<table {_TABLE} width="100%" bgcolor="{_PAPER}"><tr><td align="center" '
            f'style="padding:28px 12px 36px"><table {_TABLE} width="100%" '
            f'style="max-width:{_WIDTH}px">'
            f'<tr><td bgcolor="{_DEEP}" style="padding:20px 32px 18px;border-radius:20px 20px 0 0">'
            f'<img src="{art}/logo.png" width="184" height="58" alt="{name}" '
            f'style="display:block;border:0;{_FONT};font-size:26px;font-weight:800;color:#fff7f2">'
            f'</td></tr><tr><td bgcolor="#f6e3d8"><img src="{art}/{self.picture}.jpg" '
            f'width="{_WIDTH}" alt="" style="display:block;width:100%;height:auto;border:0"></td></tr>'
            f'<tr><td bgcolor="#ffffff" style="padding:32px 32px 34px;border-radius:0 0 20px 20px;'
            f'{_FONT};font-size:17px;line-height:1.55;color:{_INK}">{"".join(self._inside())}'
            f'</td></tr><tr><td style="padding:24px 32px 0;{_FONT};font-size:14px;line-height:1.6;'
            f'color:{_SOFT}">{"".join(self._end(foot))}</td></tr></table></td></tr></table>'
            "</body></html>")

    def _inside(self) -> Iterator[str]:
        e = html.escape
        yield (f'<h1 style="margin:0 0 14px;font-size:27px;line-height:1.2;font-weight:800;'
               f'letter-spacing:-.02em;color:{_INK}">{e(self.title)}</h1>')
        yield from (f'<p style="margin:0 0 14px">{e(line)}</p>' for line in self.lines)
        if self.code:
            yield (f'<table {_TABLE} width="100%" style="margin:22px 0"><tr><td align="center" '
                   f'bgcolor="{_NOTE}" style="padding:20px 12px;border-radius:14px;font-size:38px;'
                   f'line-height:1.1;font-weight:800;letter-spacing:9px;color:{_INK}">'
                   f"{e(self.code)}</td></tr></table>")
        if self.button:
            yield (f'<table {_TABLE} style="margin:24px 0"><tr><td bgcolor="#f7b02c" '
                   f'style="border-radius:14px"><a href="{e(self.button[1])}" style="display:'
                   f"inline-block;padding:16px 30px;{_FONT};font-size:18px;font-weight:700;"
                   f'color:{_INK};text-decoration:none">{e(self.button[0])}</a></td></tr></table>')
        yield from (f'<p style="margin:0 0 14px;color:{_SOFT}">{e(line)}</p>' for line in self.after)
        if self.note:
            yield (f'<table {_TABLE} width="100%" style="margin:20px 0"><tr><td bgcolor="{_NOTE}" '
                   f'style="padding:16px 18px;border-radius:14px;font-size:16px;line-height:1.5;'
                   f'color:{_INK}">{e(self.note)}</td></tr></table>')
        if self.link:
            yield (f'<p style="margin:18px 0 0"><a href="{e(self.link[1])}" style="color:{_INK};'
                   f'font-weight:600">{e(self.link[0])}</a></p>')

    def _end(self, foot: Foot) -> Iterator[str]:
        e, style = html.escape, f'style="color:{_SOFT}"'
        yield f'<p style="margin:0 0 10px">{e(self.why)}</p>'
        if foot.contact:
            yield (f'<p style="margin:0 0 10px">Questions? Write to <a href="mailto:'
                   f'{e(foot.contact)}" {style}>{e(foot.contact)}</a>.</p>')
        end = [e(foot.company)] if foot.company else []
        end += [f'<a href="{e(to)}" {style}>{e(words)}</a>' for words, to in foot.links]
        if end:
            yield f'<p style="margin:0">{" &nbsp; ".join(end)}</p>'


def _preview(letter: Letter) -> str:
    """What an inbox shows after the subject. The code stays out: a locked phone shows this too."""
    return ('<div style="display:none;max-height:0;overflow:hidden;mso-hide:all">'
            f'{html.escape(letter.lines[0])}{"&#847;&zwnj;&nbsp;" * 40}</div>')
