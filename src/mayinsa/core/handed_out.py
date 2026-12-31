"""What an app was given, told to every extension: the pack it started with, and what it found by
itself. The answer is on its way already, so nothing here can fail it."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from .. import extensions
from ..models import ContextPack
from . import faults


def pack(project_id: str, area_id: str | None, given: ContextPack) -> None:
    _tell(lambda each: each.pack_was_given(project_id, area_id, given))


def items(project_id: str, item_nos: Iterable[int], *, in_full: bool) -> None:
    numbers = sorted(set(item_nos))
    if numbers:
        _tell(lambda each: each.items_were_given(project_id, numbers, in_full))


def _tell(tell: Callable[[extensions.Extension], None]) -> None:
    for each in extensions.installed():
        try:
            tell(each)
        except Exception as e:  # allow-broad: the app has it; at worst it hears it once more
            faults.report(faults.Fault.GIVEN, e)
