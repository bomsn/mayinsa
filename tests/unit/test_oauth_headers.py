"""The security headers of the sign-in pages. No database needed.

The CSP must NOT pin `form-action`: the login/consent/signup forms POST to our own
endpoints and then 302 to the EXTERNAL OAuth callback (claude.ai/chatgpt.com/…), and
browsers enforce `form-action` across the whole redirect chain — pinning it to 'self'
silently blocks the entire connect flow. XSS is already contained by html.escape +
`default-src 'none'`, so form-action would add only breakage.
"""

from __future__ import annotations

from mayinsa.interfaces.oauth_pages import CONSENT_PAGE, SEC_HEADERS


def test_csp_does_not_pin_form_action():
    csp = SEC_HEADERS["Content-Security-Policy"]
    assert "form-action" not in csp, "form-action pins break the OAuth redirect to the client"
    assert "default-src 'none'" in csp   # scripts/fetch still blocked -> XSS contained
    assert SEC_HEADERS["X-Frame-Options"] == "DENY"


def test_a_browser_may_say_where_these_forms_were_sent_from():
    """Under "no-referrer" a browser posts a form with "Origin: null", which the same-origin
    check refuses: nobody could sign in or press Allow. Other sites still learn nothing."""
    assert SEC_HEADERS["Referrer-Policy"] == "same-origin"


def test_consent_email_shielded_from_cloudflare_obfuscation():
    # Cloudflare's Email Obfuscation rewrites any email in the HTML and injects a decoder
    # script that our own CSP then blocks (showing "[email protected]"). The email_off
    # markers tell Cloudflare to leave this one alone.
    assert "<!--email_off-->{email}<!--/email_off-->" in CONSENT_PAGE
