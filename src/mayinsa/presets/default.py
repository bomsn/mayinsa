"""The neutral starting taxonomy every new project gets unless it asks for another.

One or two types per kind, named for what people actually save: rules the user set,
the backlog (ideas, plans, tasks), what shipped, findings and docs, and where a method
lives, and approaches that failed. Each description says what belongs there, because the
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
DEAD_END = "dead-end"

PRESET = Preset(
    name="default",
    description="Neutral types for any project: rules, a backlog, progress, notes, pointers.",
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
        TypeDef("research", "note", "Research",
                "A durable finding with its source, readable without the chat; surfaces on a "
                "matching hint or search.",
                priority=40),
        TypeDef("doc", "note", "Doc",
                "Reference material or a long explanation (the text goes in the body); "
                "surfaces on a matching hint or search.",
                priority=35),
        # Keyed by the approach, so restating a dead end updates it rather than adding a
        # copy. Without the conditions it failed under, a dead end would also block the
        # approach where it would work (another version, more data, a different scale).
        TypeDef(DEAD_END, "note", "Dead end",
                "An approach that was tried and failed or was rejected. Summary: what not to "
                "do and the short reason. Body: what was tried, why it failed, the "
                "conditions it failed under (versions, data, scale), and what to do instead.",
                subject_keys=("approach",), merge_mode="canonical", priority=45),
        TypeDef("runbook", "pointer", "Runbook",
                "Where a procedure lives (a skill, a script, a doc path). Points at the method; "
                "never copies it.",
                subject_keys=("name",), priority=30, char_limit=200),
    ),
    count_hints=((DEAD_END, "{n} dead end(s) recorded (approaches that failed): before trying "
                            "an approach, check search_memory(project, query=<the approach>, "
                            "type=\"dead-end\")."),),
    decision_types=("decision",),
    dead_end_types=(DEAD_END,),
)
