"""The product's public names come from names.py alone: the pages a person reads and the
names a deployment shares with other software (cookies, Redis keys) are built from it,
so renaming the product is a change to that file, never a search."""

from __future__ import annotations

from pathlib import Path

from mayinsa import names

WEB = Path(__file__).resolve().parents[2] / "src" / "mayinsa" / "interfaces" / "web"


def test_every_page_takes_the_products_name_from_names():
    from mayinsa.interfaces import dashboard, oauth

    pages = [dashboard._page("login.html", nonce="n", error="", mode="login", heading="h",
                             subtitle="s", button="b", pw_auto="current-password",
                             switch_url="/", switch_text="t").body.decode("utf-8"),
             dashboard._page("dashboard.html").body.decode("utf-8"),
             oauth._consent_page("rid", "Claude", "https://claude.ai/cb", "a@example.com")]
    for page in pages:
        assert names.DISPLAY_NAME in page and "{{" not in page and "{product}" not in page
    assert f"> {names.DISPLAY_NAME}</a>" in pages[0]
    assert f"> {names.DISPLAY_NAME}</a>" in pages[1]
    assert f'id="avatar" class="avatar">{names.DISPLAY_NAME[0]}</span>' in pages[1]
    # the page sources hold placeholders, never a name
    for source in WEB.glob("*.html"):
        text = source.read_text(encoding="utf-8")
        assert names.DISPLAY_NAME not in text and "{{product}}" in text, source.name


def test_brand_mark_is_identical_across_app_docs_and_site():
    root = Path(__file__).resolve().parents[2]
    app_mark = (WEB / "mark.svg").read_bytes()
    docs_mark = (root / "docs" / "brand" / "mark-dark.svg").read_bytes()
    site_mark = root / "site" / "assets" / "mark.svg"
    assert app_mark == docs_mark
    if site_mark.exists():
        assert app_mark == site_mark.read_bytes()


def test_names_shared_with_other_software_are_the_products():
    """A development host's localhost cookie jar and a shared Redis hold other software's
    names too: ours are namespaced by the product's name."""
    from mayinsa import ratelimit
    from mayinsa.interfaces import dashboard, oauth

    assert oauth._SESSION_COOKIE == f"{names.APP}_session"
    assert dashboard._LOGIN_CSRF_COOKIE == f"{names.APP}_login_csrf"

    class Counter:
        keys: list[str] = []

        def incr(self, key):
            self.keys.append(key)
            return 1

        def expire(self, key, seconds):
            pass

    counter = Counter()
    assert ratelimit._under_limit(counter, "ip", "1.2.3.4", 5)
    assert counter.keys[0].startswith(f"{names.APP}:rl:ip:1.2.3.4:")


def test_the_shell_facing_settings_carry_the_name_and_nothing_else_does():
    assert (names.DATA_DIR_ENV, names.PROJECT_ENV) == (
        f"{names.APP.upper()}_DATA_DIR", f"{names.APP.upper()}_PROJECT")
    assert names.BINDING_FILE == f".{names.APP}.toml"
    assert names.APP not in names.FORMER_APPS


def test_phase4_onboarding_account_ui_and_marketing_pages_comply_with_csp():
    root = Path(__file__).resolve().parents[2]
    login_html = (WEB / "login.html").read_text(encoding="utf-8")
    dash_html = (WEB / "dashboard.html").read_text(encoding="utf-8")
    assert "https://mayinsa.com/terms" in login_html and "https://mayinsa.com/privacy" in login_html
    assert 'id="onboarding-card"' in dash_html and 'id="account-dialog"' in dash_html

    site_dir = root / "site"
    for name in ("index.html", "pricing.html", "terms.html", "privacy.html"):
        text = (site_dir / name).read_text(encoding="utf-8")
        assert "style=" not in text, f"inline style breaks strict CSP in {name}"
        # Only external <script src="/site.js" ...> is allowed; never inline script bodies.
        for tag in text.split("<script")[1:]:
            head = tag.split(">", 1)[0]
            assert 'src="/site.js"' in head, f"inline or foreign script in {name}"
        assert "Falako Ltd" in text
    for legal in ("terms.html", "privacy.html"):
        text = (site_dir / legal).read_text(encoding="utf-8")
        assert "info@mayinsa.com" in text
        assert "Falako Ltd" in text
