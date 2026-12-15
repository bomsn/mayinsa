"""Auth-page security headers — DB-free regression locks.

The CSP must NOT pin `form-action`: the login/consent/signup forms POST to our own
endpoints and then 302 to the EXTERNAL OAuth callback (claude.ai/chatgpt.com/…), and
browsers enforce `form-action` across the whole redirect chain — pinning it to 'self'
silently blocks the entire connect flow. XSS is already contained by html.escape +
`default-src 'none'`, so form-action would add only breakage.
"""

from __future__ import annotations

from mayinsa.interfaces.oauth import _CONSENT_PAGE, _SEC_HEADERS


def test_csp_does_not_pin_form_action():
    csp = _SEC_HEADERS["Content-Security-Policy"]
    assert "form-action" not in csp, "form-action pins break the OAuth redirect to the client"
    assert "default-src 'none'" in csp   # scripts/fetch still blocked -> XSS contained
    assert _SEC_HEADERS["X-Frame-Options"] == "DENY"


def test_consent_email_shielded_from_cloudflare_obfuscation():
    # Cloudflare's Email Obfuscation rewrites any email in the HTML and injects a decoder
    # script that our own CSP then blocks (showing "[email protected]"). The email_off
    # markers tell Cloudflare to leave this one alone.
    assert "<!--email_off-->{email}<!--/email_off-->" in _CONSENT_PAGE
