"""Kind rules: lifecycle statuses, write origin and typed ROI fields. Pure, no database."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mayinsa.core import kinds
from mayinsa.core.errors import Rejected


@pytest.mark.parametrize("kind", kinds.KINDS)
def test_every_status_is_accepted_only_by_its_own_kind(kind):
    for owner, statuses in kinds.STATUSES.items():
        for status in statuses:
            if kind == owner or status in kinds.STATUSES.get(kind, ()):
                assert kinds.check_status(kind, "t", status) == status
            else:
                with pytest.raises(Rejected):
                    kinds.check_status(kind, "t", status)
    assert kinds.check_status(kind, "t", None) is None


def test_defaults_follow_who_directed_the_write():
    assert kinds.default_status("rule", "user") == "active"
    assert kinds.default_status("rule", "agent") == "proposed"
    assert kinds.default_status("item", "agent") == "open"
    for kind in ("record", "note", "pointer"):
        assert kinds.default_status(kind, "user") is None


def test_callers_may_claim_only_user_or_agent():
    assert kinds.check_origin(None) == "user"
    for claimed in ("user", "agent"):
        assert kinds.check_origin(claimed) == claimed
    for forged in ("user_verified", "import", "system", "admin", ""):
        with pytest.raises(Rejected):
            kinds.check_origin(forged)


def test_every_roi_score_and_boundary():
    for name in kinds.ROI_FIELDS:
        for value in range(-1, 8):
            if 1 <= value <= 5:
                assert kinds.check_fields({name: value}, None) == {name: value}
            else:
                with pytest.raises(Rejected, match="1-5"):
                    kinds.check_fields({name: value}, None)
        for wrong in (True, 3.0, "3", [3]):
            with pytest.raises(Rejected):
                kinds.check_fields({name: wrong}, None)
    with pytest.raises(Rejected, match="unknown field 'scored_at'"):
        kinds.check_fields({"scored_at": "2026-01-01"}, None)


def test_scored_at_moves_only_when_a_score_changes():
    t1, t2 = datetime(2026, 10, 5, tzinfo=UTC), datetime(2026, 10, 6, tzinfo=UTC)
    first = kinds.merge_fields({}, {"impact": 3}, now=t1)
    assert first == {"impact": 3, "scored_at": "2026-10-05T00:00:00+00:00"}
    assert kinds.merge_fields(first, {"impact": 3}, now=t2) == first  # a replay
    rescored = kinds.merge_fields(first, {"impact": 4}, now=t2)
    assert rescored["scored_at"] == "2026-10-06T00:00:00+00:00"
    assert "scored_at" not in kinds.merge_fields(first, {"impact": None}, now=t2)
    custom = kinds.merge_fields({}, {"reach": 9}, now=t1)
    assert custom == {"reach": 9}


def test_types_can_declare_their_own_integer_fields():
    schema = {"typed_fields": {"reach": {"min": 0, "max": 100}}}
    assert kinds.check_fields({"reach": 0}, schema) == {"reach": 0}
    with pytest.raises(Rejected, match="0-100"):
        kinds.check_fields({"reach": 101}, schema)
    with pytest.raises(Rejected, match="allowed: confidence, effort, impact"):
        kinds.check_fields({"reach": 5}, None)


def test_merge_removes_cleared_fields_and_roi_needs_all_three():
    now = datetime(2026, 10, 5, tzinfo=UTC)
    merged = kinds.merge_fields({"impact": 4, "effort": 2}, {"effort": None, "confidence": 5},
                                now=now)
    assert merged == {"impact": 4, "confidence": 5, "scored_at": "2026-10-05T00:00:00+00:00"}
    assert kinds.roi(merged) is None
    assert kinds.roi({"impact": 4, "effort": 2, "confidence": 3}) == 6.0


@pytest.mark.parametrize("bad", [
    {"typed_fields": ["reach"]},
    {"typed_fields": {"reach": {"min": 0}}},
    {"typed_fields": {"reach": {"min": "0", "max": 10}}},
    {"typed_fields": {"reach": {"min": True, "max": 10}}},
    {"typed_fields": {"reach": {"min": 5, "max": 1}}},
    {"typed_fields": {"reach": 10}},
])
def test_malformed_field_declarations_are_refused_not_crashed_on(bad):
    with pytest.raises(Rejected):
        kinds.check_field_schema(bad)
    with pytest.raises(Rejected):
        kinds.check_fields({"impact": 3}, bad)


def test_builtin_scores_cannot_be_redeclared_and_roi_never_divides_by_zero():
    # a redeclared 0..5 effort would let a write store effort=0 and break every ranking
    with pytest.raises(Rejected, match="'effort' is a built-in score"):
        kinds.check_field_schema({"typed_fields": {"effort": {"min": 0, "max": 5}}})
    assert kinds.roi({"impact": 3, "effort": 0, "confidence": 2}) is None
    assert kinds.roi({"impact": 3, "effort": -1, "confidence": 2}) is None
