"""Seeded, ground-truth-first generators: the same seed always yields the same history.

Text is built so distinct items are lexically distinct. Near-identical templates would
trip trigram duplicate detection and fail a scenario for the wrong reason. Rewordings
are generated deliberately, never by accident.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import dataclass

_VERBS = ["Launch", "Publish", "Run", "Ship", "Pilot", "Test", "Build", "Start"]
_ANGLES = ["AI citation data", "pricing teardown", "churn interview", "onboarding checklist",
           "competitor audit", "benchmark report", "free audit tool", "founder story"]
_AREAS = ["Reddit", "LinkedIn", "the blog", "Hacker News", "the newsletter", "YouTube",
          "partner webinars", "the docs site"]
_GOALS = ["win early buyers", "cut support load", "rank for buyer queries",
          "earn press mentions", "lift trial conversion", "grow the waitlist",
          "recruit design partners", "prove the category"]
_CADENCE = ["weekly", "monthly", "one-off", "biweekly"]

# Reworded the way a person restates an idea weeks later: same subject, new phrasing.
_REWORD = {"Launch": "Kick off", "Publish": "Put out", "Run": "Do", "Ship": "Release",
           "Pilot": "Trial", "Test": "Try", "Build": "Make", "Start": "Begin"}


@dataclass(frozen=True)
class Idea:
    verb: str
    cadence: str
    angle: str
    area: str
    goal: str
    detail: str  # the concrete specifics that make two real ideas differ

    @property
    def text(self) -> str:
        return (f"{self.verb} a {self.cadence} {self.angle} series on {self.area} to "
                f"{self.goal}, starting with {self.detail}.")

    @property
    def reworded(self) -> str:
        return (f"{_REWORD[self.verb]} a {self.cadence} series about {self.angle} for "
                f"{self.area}, aiming to {self.goal}; first up: {self.detail}.")


def ideas(n: int, seed: int) -> list[Idea]:
    """``n`` ideas with pairwise-distinct (angle, area) subjects, in a seeded order."""
    rng = random.Random(seed)
    combos = list(itertools.product(_ANGLES, _AREAS))
    rng.shuffle(combos)
    if n > len(combos):
        raise ValueError(f"at most {len(combos)} distinct ideas")
    return [Idea(rng.choice(_VERBS), rng.choice(_CADENCE), angle, area, rng.choice(_GOALS),
                 " ".join(_word(rng) for _ in range(3)))
            for angle, area in combos[:n]]


_ONSETS = "b d f g k l m n p r s t v z br dr gl kr pl st tr".split()
_VOWELS = "a e i o u ai ou".split()


def _word(rng: random.Random) -> str:
    return "".join(rng.choice(_ONSETS) + rng.choice(_VOWELS) for _ in range(rng.randint(2, 3)))


def notes(n: int, seed: int, words: int = 10) -> list[str]:
    """``n`` mutually dissimilar notes (pseudo-word sentences), unique by construction."""
    rng = random.Random(seed)
    out: list[str] = []
    seen: set[str] = set()
    while len(out) < n:
        text = "Observed " + " ".join(_word(rng) for _ in range(words)) + "."
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


@dataclass(frozen=True)
class Scored:
    idea: Idea
    impact: int | None
    effort: int | None
    confidence: int | None

    @property
    def roi(self) -> float | None:
        if None in (self.impact, self.effort, self.confidence):
            return None
        return self.impact * self.confidence / self.effort

    @property
    def fields(self) -> dict[str, int]:
        if self.roi is None:
            return {}
        return {"impact": self.impact, "effort": self.effort, "confidence": self.confidence}


def scored_backlog(n_scored: int, n_unscored: int, seed: int) -> list[Scored]:
    """Ideas with 1-5 impact/effort/confidence whose ROI values are all distinct, so the
    expected order needs no tie-break rule, plus some never scored at all."""
    rng = random.Random(seed)
    triples = list(itertools.product(range(1, 6), repeat=3))
    rng.shuffle(triples)
    picked, seen = [], set()
    for impact, effort, confidence in triples:
        roi = impact * confidence / effort
        if roi not in seen:
            seen.add(roi)
            picked.append((impact, effort, confidence))
        if len(picked) == n_scored:
            break
    pool = ideas(n_scored + n_unscored, seed)
    out = [Scored(pool[i], *picked[i]) for i in range(n_scored)]
    out += [Scored(pool[n_scored + i], None, None, None) for i in range(n_unscored)]
    rng.shuffle(out)
    return out


def long_form_body() -> str:
    """A realistic hour-of-discussion write-up: the prose patterns the summary lint
    rejects (they're normal in rationale), a git SHA, lists, and ~7k characters."""
    sections = [
        "## Context\nThe following options were considered after the call with two "
        "design partners. This is because last quarter's outreach under-performed and "
        "the team wants a repeatable channel before hiring.",
        "## Options\n- Weekly Reddit data posts: cheap, fast feedback, karma-gated.\n"
        "- LinkedIn carousel series: slower, but reaches buyers directly.\n"
        "- A free audit tool: highest effort, compounding SEO value.",
        "## Decision\nIt works best to start with the Reddit series and reuse each post as a "
        "LinkedIn carousel. The former gives signal in days; the latter converts.",
        "## Evidence\nBaseline numbers came from commit "
        "3f9c2a7be41d08c6f5a1e2d3c4b5a6978877665a in the analytics repo.",
        "## Open questions\n- Who owns the weekly cadence?\n- What counts as a win after "
        "four weeks?",
    ]
    filler = ("These notes record the reasoning so a later session can pick it up without "
              "the call. ")
    body = "\n\n".join(sections)
    while len(body) < 7000:
        body += "\n\n" + filler * 6
    return body
