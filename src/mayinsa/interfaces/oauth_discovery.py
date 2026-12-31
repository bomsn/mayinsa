"""Where a connector finds out how to sign in here: the .well-known answers, and the leave
browsers ask for before they call from another site."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from . import sessions

router = APIRouter()

SCOPE = "mcp"
_WELL_KNOWN_AS = "/.well-known/oauth-authorization-server"
_WELL_KNOWN_PRM = "/.well-known/oauth-protected-resource"


def resource() -> str:
    return f"{sessions.issuer()}/mcp"


def www_authenticate(*, ended: bool = False) -> str:
    """``ended``: what the app holds no longer counts, so it has to sign in anew (RFC 6750)."""
    why = 'error="invalid_token", ' if ended else ""
    return f'Bearer {why}resource_metadata="{sessions.issuer()}{_WELL_KNOWN_PRM}"'


def cors(resp):
    # claude.ai / chatgpt.com fetch the discovery + token endpoints from the browser.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def _as_metadata() -> dict[str, Any]:
    iss = sessions.issuer()
    return {
        "issuer": iss,
        "authorization_endpoint": f"{iss}/authorize",
        "token_endpoint": f"{iss}/token",
        "registration_endpoint": f"{iss}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [SCOPE],
    }


def _prm_metadata() -> dict[str, Any]:
    return {
        "resource": resource(),
        "authorization_servers": [sessions.issuer()],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
    }


@router.get(_WELL_KNOWN_AS)
async def as_metadata():
    return cors(JSONResponse(_as_metadata()))


# Serve PRM at the root AND the RFC 9728 path-inserted form (clients differ).
@router.get(_WELL_KNOWN_PRM)
@router.get(_WELL_KNOWN_PRM + "/mcp")
async def prm_metadata():
    return cors(JSONResponse(_prm_metadata()))


@router.options(_WELL_KNOWN_AS)
@router.options(_WELL_KNOWN_PRM)
@router.options(_WELL_KNOWN_PRM + "/mcp")
@router.options("/register")
@router.options("/token")
async def cors_preflight():
    return cors(JSONResponse({}))
