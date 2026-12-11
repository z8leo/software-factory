"""Work-order state machine (concept §8.4). Pure, deterministic, no I/O."""

from __future__ import annotations

from enum import StrEnum


class WO(StrEnum):
    DRAFT = "DRAFT"
    SPEC_APPROVED = "SPEC_APPROVED"
    COMPILED = "COMPILED"
    DISPATCHED = "DISPATCHED"
    RUNNING = "RUNNING"
    PR_OPEN = "PR_OPEN"
    VERIFIED = "VERIFIED"
    APPROVED = "APPROVED"
    MERGED = "MERGED"
    RELEASED = "RELEASED"
    # side branches
    BLOCKED_EVIDENCE = "BLOCKED_EVIDENCE"
    ESCALATED = "ESCALATED"
    STALE = "STALE"
    CANCELLED = "CANCELLED"


MAIN_LINE: tuple[WO, ...] = (
    WO.DRAFT, WO.SPEC_APPROVED, WO.COMPILED, WO.DISPATCHED, WO.RUNNING,
    WO.PR_OPEN, WO.VERIFIED, WO.APPROVED, WO.MERGED, WO.RELEASED,
)
TERMINAL: frozenset[WO] = frozenset({WO.RELEASED, WO.CANCELLED})
# Statuses in which a requirement change makes the work order stale (not yet merged).
STALEABLE: frozenset[WO] = frozenset({
    WO.DRAFT, WO.SPEC_APPROVED, WO.COMPILED, WO.DISPATCHED, WO.RUNNING,
    WO.PR_OPEN, WO.VERIFIED, WO.APPROVED, WO.BLOCKED_EVIDENCE, WO.ESCALATED,
})
ACTIVE_RUN: frozenset[WO] = frozenset({WO.DISPATCHED, WO.RUNNING, WO.PR_OPEN, WO.BLOCKED_EVIDENCE})

_T: dict[WO, set[WO]] = {
    WO.DRAFT: {WO.SPEC_APPROVED},
    WO.SPEC_APPROVED: {WO.COMPILED},
    WO.COMPILED: {WO.DISPATCHED},
    WO.DISPATCHED: {WO.RUNNING, WO.PR_OPEN, WO.ESCALATED},
    WO.RUNNING: {WO.PR_OPEN, WO.ESCALATED},
    WO.PR_OPEN: {WO.VERIFIED, WO.BLOCKED_EVIDENCE, WO.ESCALATED, WO.MERGED},
    WO.BLOCKED_EVIDENCE: {WO.VERIFIED, WO.ESCALATED, WO.MERGED},
    WO.VERIFIED: {WO.APPROVED, WO.BLOCKED_EVIDENCE, WO.MERGED},
    WO.APPROVED: {WO.MERGED, WO.BLOCKED_EVIDENCE},
    WO.MERGED: {WO.RELEASED},
    WO.RELEASED: set(),
    # A human resolves an escalation by re-dispatching (back to COMPILED) or
    # by continuing once a PR exists.
    WO.ESCALATED: {WO.COMPILED, WO.PR_OPEN, WO.RUNNING},
    # A stale work order is recompiled against the latest approved versions.
    WO.STALE: {WO.DRAFT},
    WO.CANCELLED: set(),
}
for _s in STALEABLE:
    _T[_s].add(WO.STALE)
for _s in WO:
    if _s not in TERMINAL and _s != WO.CANCELLED:
        _T[_s].add(WO.CANCELLED)

TRANSITIONS: dict[WO, frozenset[WO]] = {k: frozenset(v) for k, v in _T.items()}

# Transitions only a human may make (concept §5.2 gates).
HUMAN_ONLY: frozenset[tuple[WO, WO]] = frozenset({
    (WO.DRAFT, WO.SPEC_APPROVED),
    (WO.VERIFIED, WO.APPROVED),
    (WO.MERGED, WO.RELEASED),
    (WO.ESCALATED, WO.COMPILED),
    (WO.STALE, WO.DRAFT),
})


class TransitionError(ValueError):
    pass


def can_transition(src: str, dst: str) -> bool:
    return WO(dst) in TRANSITIONS[WO(src)]


def check_transition(src: str, dst: str) -> None:
    if not can_transition(src, dst):
        raise TransitionError(f"transition {src} → {dst} is not allowed")


def next_statuses(src: str) -> list[str]:
    order = {s: i for i, s in enumerate(WO)}
    return [s.value for s in sorted(TRANSITIONS[WO(src)], key=order.__getitem__)]
