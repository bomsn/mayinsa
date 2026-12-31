"""Who is writing, as the server knows it: never what a request says about itself."""

from __future__ import annotations

from typing import NamedTuple

from .. import identity
from . import app_names, hygiene, render, slugs


class Writer(NamedTuple):
    agent: str | None  # the named agent, when the app or its key names one
    actor: str | None
    client: str | None
    origin: str  # 'user' when the person typed it themselves, else 'agent'
    is_owner: bool

    @property
    def name(self) -> str | None:
        """What others call it: the agent's handle, or the app when it gives none, by the name
        people know it by. The person has none."""
        if self.is_owner:
            return None
        label = render.client_label(self.client)
        shown = self.agent or app_names.known(label) or label
        return slugs.slugify_agent(shown) if shown else None


def current() -> Writer:
    """The person themselves, in the browser or on the command line (or a call inside this
    process, which has no caller), or an app on their behalf. An app that gives no name is
    still an app: it never passes for the person."""
    caller = identity.current()
    if caller is None:
        return Writer(None, None, None, "user", True)
    agent = hygiene.given(caller.agent)
    owner = agent is None and caller.client in (render.DASHBOARD_CLIENT, render.CLI_CLIENT)
    return Writer(agent, caller.actor, caller.client, "user" if owner else "agent", owner)
