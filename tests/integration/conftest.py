"""Integration fixtures. The session `db` fixture (once per store; on Postgres it skips
when no server is reachable) lives in tests/conftest.py so the scenario suite shares it."""

from __future__ import annotations

import uuid

import pytest


@pytest.fixture()
def project(db):
    """A throwaway project, torn down (cascade) after the test."""
    from mayinsa.core import service
    from tests.sql import tx

    slug = f"test-{uuid.uuid4().hex[:10]}"
    service.create_project(slug, title="integration test")
    yield slug
    with tx() as cur:
        cur.execute("DELETE FROM fg_projects WHERE slug = %s", (slug,))


@pytest.fixture()
def global_items():
    """Items written to the shared `global` project, removed (every version and link)
    after the test. Only the items the test made are touched."""
    made: list[int] = []
    yield made
    from tests.sql import tx

    global_id = "(SELECT id FROM fg_projects WHERE slug = 'global')"
    with tx() as cur:
        cur.execute(f"DELETE FROM fg_links WHERE project_id = {global_id} "
                    "AND (from_item = ANY(%s) OR to_item = ANY(%s))", (made, made))
        cur.execute(f"DELETE FROM fg_memories WHERE project_id = {global_id} "
                    "AND item_no = ANY(%s)", (made,))
