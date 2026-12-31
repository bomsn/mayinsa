"""The neutral starting taxonomy every new project gets unless it asks for another.

One or two types per kind, named for what people actually save: rules the user set,
the backlog (ideas, plans, tasks), what shipped, findings and references, where a document
is, and ideas that failed. Each description says what belongs there, because the
catalog shows it to the agent deciding where a write goes. A rule's body holds its
reason: what a later session needs to apply it to a case it doesn't name, or to know
when it no longer holds.
"""

from __future__ import annotations

from . import Preset, TypeDef

PREFERENCE = ("How the user wants things done in this project (style, tools, process). "
              "One rule per aspect; in force once the user states it. Body: the user's "
              "reason, when they gave one.")
# What a decision's body holds; the GTM preset's hard decisions take the same sentence.
DECISION_BODY = ("Body: why (reasons and constraints), the options rejected and why, and "
                 "what would reopen it.")
DECISION = ("A settled choice (scope, architecture, vendor), current truth: to change it, "
            "update the item or supersede it. Summary: the choice in one line. " + DECISION_BODY)
FAILED = "failed-idea"
NAME = "name"
DOCUMENT = TypeDef(
    "document", "pointer", "Document",
    "Where a file, a page, a script or a person is, and what for. Points at it; never copies it.",
    subject_keys=("name",), priority=30, char_limit=200)

PRESET = Preset(
    name="default",
    description="Neutral types for any project: rules, a backlog, progress, notes, documents.",
    types=(
        TypeDef("preference", "rule", "Preference", PREFERENCE,
                subject_keys=("aspect",), priority=90, char_limit=400),
        TypeDef("decision", "rule", "Decision", DECISION,
                subject_keys=("topic",), priority=80, char_limit=400),
        TypeDef("idea", "item", "Idea",
                "A possibility worth keeping that nobody committed to yet. Score impact, effort "
                "and confidence (1-5) so rank can order the backlog.",
                priority=50),
        TypeDef("plan", "item", "Plan",
                "A committed approach or roadmap step; the reasoning goes in the body.",
                priority=50),
        TypeDef("task", "item", "Task",
                "A concrete piece of work to do; mark it done or dropped when it is finished.",
                priority=50),
        TypeDef("progress", "record", "Progress",
                "What shipped or changed, one fact per entry; the latest show in every pack.",
                priority=55),
        # One for the project and one for each area that wants its own, replaced each time, so
        # that progress reports don't pile up as memories.
        TypeDef("status", "record", "Where the work stands",
                "Where the work stands now and what comes next, in a few plain sentences. One for "
                "the project, or for an area: each save replaces the last.",
                priority=60, digest_n=3, content_schema={"one_each": True},
                merge_mode="canonical", everywhere=True),
        TypeDef(NAME, "note", "Name used here",
                "What a name used inside this project means, in one sentence: a part, a tool, a "
                "nickname. Shown wherever that name appears.",
                subject_keys=("name",), merge_mode="canonical", priority=30, char_limit=200,
                everywhere=True),
        TypeDef("research", "note", "Research",
                "A durable finding with its source, readable without the chat; surfaces on a "
                "matching hint or search.",
                priority=40),
        TypeDef("reference", "note", "Reference",
                "A long explanation or reference text, kept here (the text goes in the body); "
                "surfaces on a matching hint or search.",
                priority=35),
        # Keyed by the approach, so restating a failed idea updates it rather than adding a
        # copy. Without the conditions it failed under, it would also block the approach
        # where it would work (another version, more data, a different scale).
        TypeDef(FAILED, "note", "Failed idea",
                "Something that was tried and failed, or was rejected. Summary: what not to "
                "do and the short reason. Body: what was tried, why it failed, the "
                "conditions it failed under (versions, data, scale), and what to do instead.",
                subject_keys=("approach",), merge_mode="canonical", priority=45),
        DOCUMENT,
    ),
    count_hints=((FAILED, "{n} failed idea(s) recorded: before trying an approach, check "
                          "search_memory(project, query=<the approach>, "
                          "type=\"" + FAILED + "\")."),),
    decision_types=("decision",),
    failed_types=(FAILED,),
)
