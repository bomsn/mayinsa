"""User accounts core: bcrypt hashing, create/authenticate, guards (the swap-seam API)."""

from __future__ import annotations

import uuid

import pytest

from mayinsa.core import accounts
from mayinsa.core.errors import InvalidInput
from mayinsa.db import tx

pytestmark = pytest.mark.postgres_only  # accounts are a server feature, Postgres only


@pytest.fixture()
def email(db):
    e = f"u-{uuid.uuid4().hex[:10]}@example.com"
    yield e
    with tx() as cur:
        cur.execute("DELETE FROM fg_users WHERE email = %s", (e,))


def test_create_and_authenticate(email):
    u = accounts.create_user(email, "correct horse battery", name="Alice")
    assert u["email"] == email and u["id"] and u["name"] == "Alice"

    good = accounts.authenticate(email, "correct horse battery")
    assert good and good["id"] == u["id"] and "password_hash" not in good
    assert accounts.authenticate(email, "wrong password") is None


def test_password_is_hashed_not_plaintext(email):
    accounts.create_user(email, "supersecretpw")
    with tx() as cur:
        cur.execute("SELECT password_hash FROM fg_users WHERE email = %s", (email,))
        h = cur.fetchone()["password_hash"]
    assert "supersecretpw" not in h and h.startswith("$2")  # bcrypt hash


def test_duplicate_email_rejected(email):
    accounts.create_user(email, "password123")
    with pytest.raises(InvalidInput):
        accounts.create_user(email, "password123")


def test_weak_password_and_bad_email_rejected(email):
    with pytest.raises(InvalidInput):
        accounts.create_user(email, "short")
    with pytest.raises(InvalidInput):
        accounts.create_user("not-an-email", "password123")


def test_disable_blocks_login(email):
    accounts.create_user(email, "password123")
    accounts.set_active(email, False)
    assert accounts.authenticate(email, "password123") is None
    accounts.set_active(email, True)
    assert accounts.authenticate(email, "password123") is not None


def test_set_password(email):
    accounts.create_user(email, "password123")
    accounts.set_password(email, "a-new-password")
    assert accounts.authenticate(email, "password123") is None
    assert accounts.authenticate(email, "a-new-password") is not None


def test_overlong_password_rejected_not_crashed(email):
    # bcrypt raises on >72 bytes; create_user must turn that into a clean InvalidInput,
    # not an unhandled ValueError that would surface as a 500 on signup.
    with pytest.raises(InvalidInput):
        accounts.create_user(email, "a" * 73)
    # a multi-byte password over 72 bytes (but under 72 chars) is also rejected
    with pytest.raises(InvalidInput):
        accounts.create_user(email, "é" * 40)  # 80 bytes UTF-8


def test_authenticate_unknown_user_returns_none(email):
    # No such account: must return None (and still run one bcrypt, so the time tells nobody).
    assert accounts.authenticate(f"nobody-{uuid.uuid4().hex}@example.com", "whatever123") is None
