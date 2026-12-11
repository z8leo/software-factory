import itertools

import pytest

from controller.factory.states import MAIN_LINE, WO, TransitionError, can_transition, check_transition


@pytest.mark.req("REQ-FAC-023")
def test_main_line_is_allowed_in_order():
    for a, b in itertools.pairwise(MAIN_LINE):
        assert can_transition(a, b), (a, b)


@pytest.mark.req("REQ-FAC-023")
@pytest.mark.parametrize("src,dst", [("DRAFT", "COMPILED"), ("COMPILED", "PR_OPEN"), ("RUNNING", "APPROVED"),
                                     ("MERGED", "DRAFT"), ("RELEASED", "CANCELLED"), ("CANCELLED", "DRAFT"),
                                     ("PR_OPEN", "APPROVED")])
def test_illegal_transitions(src, dst):
    with pytest.raises(TransitionError):
        check_transition(src, dst)


@pytest.mark.req("REQ-FAC-023")
def test_side_states():
    assert can_transition("PR_OPEN", "BLOCKED_EVIDENCE") and can_transition("BLOCKED_EVIDENCE", "VERIFIED")
    assert can_transition("RUNNING", "ESCALATED") and can_transition("ESCALATED", "COMPILED")
    assert can_transition("PR_OPEN", "STALE") and can_transition("STALE", "DRAFT")
    assert not can_transition("MERGED", "STALE")  # merged work is history, not stale
    for s in WO:
        if s not in (WO.RELEASED, WO.CANCELLED):
            assert can_transition(s, "CANCELLED")
