"""How an endpoint runs: the core call off the event loop, a refusal as its HTTP status, and
the project a caller's key names when the request leaves it out."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import HTTPException
from pydantic import BaseModel, BeforeValidator
from pydantic_core import PydanticUseDefault

from ..core import hygiene
from ..core.errors import Conflict, InvalidInput, MemError, NotFound, ServerOnly
from ..identity import current as current_caller
from . import turns


async def run(fn, *args, **kwargs):
    result = await call(fn, *args, **kwargs)
    if isinstance(result, BaseModel):
        return result.model_dump(by_alias=True)
    return result


async def call(fn, *args, **kwargs):
    """A core call off the event loop; a core refusal becomes its HTTP status."""
    try:
        return await turns.in_thread(fn, *args, **kwargs)
    except NotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except InvalidInput as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ServerOnly as e:
        raise HTTPException(status_code=501, detail=str(e)) from e
    except MemError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def default_project() -> str | None:
    caller = current_caller()
    return hygiene.given(caller.default_project) if caller else None


def project_of(given: str | None) -> str:
    project = hygiene.given(given) or default_project()
    if project is None:
        raise HTTPException(400, "pass project (or use an agent key with a default project)")
    return project


def _blank_is_default(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        raise PydanticUseDefault()
    return value


# A number some clients send as "" (they fill every optional field): "not given", as on
# MCP (tool_args.count), so the field takes its default instead of failing the call.
Count = Annotated[int, BeforeValidator(_blank_is_default)]
