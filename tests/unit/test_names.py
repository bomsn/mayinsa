"""The product's public names come from names.py alone: the pages a person reads and the
names a deployment shares with other software (cookies, Redis keys) are built from it,
so renaming the product is a change to that file, never a search."""

from __future__ import annotations

from pathlib import Path

from mayinsa import names

WEB = Path(__file__).resolve().parents[2] / "src" / "mayinsa" / "interfaces" / "web"


def test_every_page_takes_the_products_name_from_names():
    from mayinsa.interfaces import oauth_pages, web_pages

    pages = [web_pages.page("login.html", nonce="n", error="", mode="login", heading="h",
                            subtitle="s", button="b", pw_auto="current-password",
                            switch_url="/", switch_text="t").body.decode("utf-8"),
             oauth_pages.consent("rid", "Claude", "https://claude.ai/cb", "a@example.com")]
    for page in pages:
        assert names.DISPLAY_NAME in page and "{{" not in page and "{product}" not in page
    # the page sources hold placeholders, never a name
    for source in WEB.glob("*.html"):
        text = source.read_text(encoding="utf-8")
        assert names.DISPLAY_NAME not in text and "{{product}}" in text, source.name


def test_brand_mark_is_identical_across_app_and_docs():
    root = Path(__file__).resolve().parents[2]
    app_mark = (WEB / "mark.svg").read_bytes()
    docs_mark = (root / "docs" / "brand" / "mark-dark.svg").read_bytes()
    assert app_mark == docs_mark


def test_names_shared_with_other_software_are_the_products():
    """A development host's localhost cookie jar and a shared Redis hold other software's
    names too: ours are namespaced by the product's name."""
    from mayinsa import ratelimit
    from mayinsa.interfaces import account_pages, oauth

    assert oauth._SESSION_COOKIE == f"{names.APP}_session"
    assert account_pages._LOGIN_CSRF_COOKIE == f"{names.APP}_login_csrf"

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


def test_the_pages_carry_no_inline_style_and_no_address_of_the_hosted_service():
    for page in WEB.glob("*.html"):
        source = page.read_text(encoding="utf-8")
        assert "style=" not in source and "mayinsa.com" not in source, page.name
