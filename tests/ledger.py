"""A published post, saved the way a skill saves one: an entry of the GTM preset's ledger."""

from __future__ import annotations

from typing import Any

from mayinsa.core import service


def post(project: str, date: str, platform: str, claim: str, **more: Any) -> Any:
    return service.remember(
        project=project, niche=f"gtm/{platform}", type="content-ledger", create_missing=True,
        content=" ".join([date, platform, f"claim={claim}", *(f"{k}={v}" for k, v in more.items())]),
        metadata={"date": date, "platform": platform, "claim": claim, **more})
