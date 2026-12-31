"""Write-side hygiene: a deterministic validation gate so memory stays contained.

This is the mechanism that keeps memory clean enough to live forever, with NO AI:
we reject conversational cruft, first-person process narration, meta commentary,
raw secrets/PII, over-long blobs, and bare questions AT WRITE TIME (Vale-style
linting), rather than storing junk and cleaning later.

A rejection carries a machine-readable reason the calling agent can act on
(rephrase and retry, or say where a secret is kept instead of saving it).
"""

from __future__ import annotations

import math
import re
import unicodedata
from decimal import Decimal

from .. import names
from .errors import Rejected

# HTML comments and zero-width junk stripped entirely before storage.
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_WS = re.compile(r"[ \t\r\f\v]+")
_MULTI_NL = re.compile(r"\n{3,}")

# Conversational / process-narration / meta patterns. Each maps to a short reason.
# The highest false-positive phrases ("let me", "great question", filler preambles)
# are anchored to the START of the content or a line (re.MULTILINE), so a legitimate
# fact that merely QUOTES them mid-sentence (e.g. a CTA copy "'Let me see my report'")
# is not rejected — only actual leading chatter is. All are bypassable with allow_meta.
_BANNED: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bas (we|previously) discussed\b", re.I), "conversational back-reference"),
    (re.compile(r"\bas (mentioned|noted|shown) (above|earlier|before|previously)\b", re.I),
     "conversational back-reference"),
    (re.compile(r"""(?im)^\s*["']?(great|good|excellent) question\b""") , "conversational filler"),
    (re.compile(r"""(?im)^\s*["']?let me\b"""), "first-person process narration"),
    (re.compile(r"\bI'?ll\s+(now|go ahead|start|begin|update|add|create|write)\b", re.I),
     "first-person process narration"),
    (re.compile(r"\bI'?ve\s+(now|just|gone ahead|finished|updated|added|created)\b", re.I),
     "first-person process narration"),
    (re.compile(r"\bnow (I'?ll|I'?m|let'?s|we'?ll)\b", re.I), "first-person process narration"),
    (re.compile(r"\bin (this|the current) (session|conversation|chat|thread)\b", re.I),
     "ephemeral session reference"),
    (re.compile(r"(?im)^\s*here'?s what I\b"), "first-person process narration"),
    (re.compile(r"\bhope (this|that) helps\b", re.I), "conversational filler"),
    (re.compile(r"(?im)^\s*(sure|okay|ok|alright|got it|certainly)\b[\s,!.:-]"),
     "conversational filler preamble"),
    # Chat-context dependence: a memory must be self-contained — a fresh session with
    # NO chat history must fully understand it. Reject content that leans on the chat.
    (re.compile(r"\bthe (above|following|previous|aforementioned|former|latter)\b", re.I),
     "assumes chat context (back-reference) — name the subject so it stands alone"),
    (re.compile(r"\b(as (requested|asked|instructed)|you (asked|requested|mentioned)|per your request)\b", re.I),
     "assumes chat context (request reference) — store the durable fact, not the ask"),
    (re.compile(r"\bearlier in (this|the) (chat|thread|conversation|session)\b", re.I),
     "assumes chat context — write the fact self-contained"),
    (re.compile(
        r"(?im)^\s*(this|that|these|those|it|they)\s+"
        r"(is|was|are|were|works?|worked|should|would|means?|makes?|helps?|fixes?|breaks?|does|did|has|had|will)\b"),
     "starts with a bare 'this/it/they' — a fresh session can't tell what it refers to; name the subject"),
]

# Secret / credential shapes. Rejected by default; override with allow_sensitive=True.
_SECRETS: list[re.Pattern[str]] = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),          # OpenAI-style
    re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{20,}\b"),   # Anthropic-style
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),             # AWS access key id
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),         # GitHub token
    re.compile(rf"\b{re.escape(names.APP)}_ak_[A-Za-z0-9_-]{{32,}}(?![A-Za-z0-9_-])"),  # Mayinsa agent key
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), # Slack token
    re.compile(r"(?i)\b(postgres(?:ql)?|redis|mysql|mongodb(?:\+srv)?|amqp)://[^\s:@/]+:[^\s@/]+@"),  # conn string w/ creds
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),  # JWT
    re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|access[_-]?token|bearer)\b\s*[:=]\s*\S{6,}"),
]

# A bare long hex run reads like an API key in a one-line summary, but in a long-form
# body it is usually a commit SHA or checksum quoted as evidence, so only summaries check it.
_LONG_HEX = re.compile(r"\b[A-Fa-f0-9]{40,}\b")

_INTERROGATIVE_START = re.compile(
    r"^(who|what|when|where|why|how|which|is|are|do|does|did|can|could|should|would|will)\b",
    re.I,
)


# Structured values (metadata, fields) are small records, not documents: a nesting this
# deep is never meaningful, and walking or encoding a deeper one would exhaust the stack.
MAX_JSON_DEPTH = 32


def json_problem(value) -> str | None:
    """Why a structured value can't be stored, or None: a NUL anywhere (dict keys
    included; Postgres text can't hold one), a number JSON has no spelling for (NaN or
    infinite: Python's parser reads them, Postgres refuses them, SQLite would keep them
    and every later export of the file would fail), or nesting deeper than
    MAX_JSON_DEPTH. Iterative, so no input can overflow the stack."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            return f"nested more than {MAX_JSON_DEPTH} levels deep"
        if isinstance(item, float):
            if not math.isfinite(item):
                return "holds a number JSON can't hold (NaN or infinite)"
        elif isinstance(item, str):
            if "\x00" in item:
                return "contains a NUL character"
        elif isinstance(item, dict):
            stack.extend((k, depth + 1) for k in item)
            stack.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend((v, depth + 1) for v in item)
    return None


def as_stored(value):
    """A structured value as the store keeps it, numbers included: Postgres' jsonb keeps
    a number as a numeric and hands back an integer for any whole one (``1e16`` is
    10000000000000000) and no signed zero, and the SQLite store spells numbers the same
    way. A write takes this form before anything is computed from it (its dedup key, its
    subject), so a value means one thing before and after it is stored, on either store.
    Call after json_problem (a NaN or an infinity has no form to take)."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        # a numeric's scale is the written digits after the point, less the exponent
        # (Python writes the shortest repr, which is what both stores read): none left
        # means a whole number, which jsonb hands back as an integer
        number = Decimal(repr(value))
        if number.as_tuple().exponent >= 0:
            return int(number)
        return 0.0 if value == 0 else value
    if isinstance(value, dict):
        return {k: as_stored(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [as_stored(v) for v in value]
    return value


def given(value):
    """An optional argument as given, or None when it was sent empty. Some clients fill
    every optional field ("" or []) instead of leaving it out; an empty selector means
    "not given", never "the value named ''"."""
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, (list, tuple)) and not value:
        return None
    return value


def clean_query(text: str | None) -> str | None:
    """Search text as the database can take it: a NUL can't be part of any stored text,
    so it can't be part of a match either."""
    return text.replace("\x00", "") if text else text


def normalize(content: str) -> str:
    """Strip markup noise and collapse whitespace, preserving readable structure."""
    text = _HTML_COMMENT.sub("", content)
    text = text.replace("​", "").replace("﻿", "").replace("\x00", "")
    # Collapse runs of spaces/tabs but keep single newlines; cap blank-line runs.
    lines = [_WS.sub(" ", ln).rstrip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = _MULTI_NL.sub("\n\n", text)
    return text.strip()


def lint(
    content: str,
    *,
    char_limit: int | None,
    max_chars: int,
    allow_sensitive: bool,
    allow_meta: bool = False,
) -> None:
    """Raise Rejected if the content is not a clean, durable, declarative fact.

    ``allow_sensitive`` bypasses the secret/credential check (for legitimate quoted
    credential-shaped data). ``allow_meta`` bypasses the conversational-cruft and
    bare-question checks (for the rare legitimate fact a strict pattern misclassifies).
    Length is always enforced.
    """
    if not content:
        raise Rejected("empty after normalization")

    hard_cap = min(char_limit, max_chars) if char_limit else max_chars
    if len(content) > hard_cap:
        raise Rejected(f"too long: {len(content)} chars > limit {hard_cap}")

    if not allow_sensitive:
        _check_secrets(content, (*_SECRETS, _LONG_HEX))

    if allow_meta:
        return

    for pat, reason in _BANNED:
        m = pat.search(content)
        if m:
            raise Rejected(f"{reason}: '{m.group(0).strip()}' — store the durable fact, not the chatter")

    # A single bare question is not a memory; store the answer.
    stripped = content.strip()
    if stripped.endswith("?") and "\n" not in stripped and _INTERROGATIVE_START.match(stripped):
        raise Rejected("looks like a question; store the answer/fact, not the question")


def strip_invisible(text: str) -> str:
    """Strip invisible format controls (Cf), non-whitespace C0/C1 control chars (Cc),
    and invisible combining joiners/variation selectors."""
    return "".join(
        c for c in text
        if not (unicodedata.category(c) == "Cf"
                or (unicodedata.category(c) == "Cc" and c not in ("\t", "\n", "\r"))
                or ord(c) == 0x034F
                or 0xFE00 <= ord(c) <= 0xFE0F
                or 0xE0100 <= ord(c) <= 0xE01EF)
    )


def has_control_chars(text: str) -> bool:
    """True when text contains any non-whitespace C0/C1 control character (e.g. ESC, BEL, BS).
    For an extension that keeps words of its own, as ``has_secret``."""
    return any(unicodedata.category(c) == "Cc" and c not in ("\t", "\n", "\r") for c in text)


def has_secret(text: str) -> bool:
    """True when text matches a credential/secret pattern (which is never kept)."""
    cleaned = strip_invisible(text)
    return any(pat.search(cleaned) for pat in _SECRETS)


def _check_secrets(text: str, patterns) -> None:
    for pat in patterns:
        if pat.search(text):
            raise Rejected(
                "looks like a secret or credential: leave it out, and say where it is kept instead"
            )


TITLE_MAX_CHARS = 80


def clean_title(title: str | None, *, allow_sensitive: bool) -> str | None:
    """A memory's short name: one line of at most ``TITLE_MAX_CHARS`` characters. Too long is
    refused, never cut: the writer knows which words matter. Blank means no title."""
    if title is None:
        return None
    clean = " ".join(normalize(title).split())
    if len(clean) > TITLE_MAX_CHARS:
        raise Rejected(f"title too long: {len(clean)} chars > limit {TITLE_MAX_CHARS}")
    if not allow_sensitive:
        _check_secrets(clean, _SECRETS)
    return clean or None


SAID_MAX_CHARS = 1_000


def clean_said(said: str | None, *, allow_sensitive: bool) -> str | None:
    """What the person said, exactly as they wrote it: never reworded, never cut. Longer than
    ``SAID_MAX_CHARS`` it is a whole message, and nobody could tell which part is meant."""
    if said is None or not said.strip():
        return None
    if "\x00" in said:
        raise Rejected("said contains a NUL character")
    if len(said) > SAID_MAX_CHARS:
        raise Rejected(f"said too long: {len(said)} chars > limit {SAID_MAX_CHARS}. Copy only "
                       "the sentences this comes from")
    if not allow_sensitive:
        _check_secrets(said, _SECRETS)
    return said.strip()


def clean_body(body: str | None, *, max_chars: int, allow_sensitive: bool) -> str | None:
    """The long-form body, stored exactly as written (rationale, plans, quoted evidence).

    It skips the summary's conversational lint: "the following options", "this is
    because" and first-person reasoning are normal in a write-up. Only size and live
    secrets are checked. Blank means no body.
    """
    if body is None or not body.strip():
        return None
    if "\x00" in body:
        raise Rejected("body contains a NUL character")
    if len(body) > max_chars:
        raise Rejected(f"body too long: {len(body)} chars > limit {max_chars}")
    if not allow_sensitive:
        _check_secrets(body, _SECRETS)
    return body
