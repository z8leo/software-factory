"""SDLC stages of a change: the board columns. Pure, no I/O."""

from __future__ import annotations

from enum import StrEnum


class Stage(StrEnum):
    INTENT = "INTENT"              # human typed an intent; requirements agent is starting
    REQUIREMENTS = "REQUIREMENTS"  # requirements agent and human talk; agent writes the spec in the repo
    SIGN_OFF = "SIGN_OFF"          # spec is on the branch; waiting for a human sign-off
    BUILD = "BUILD"                # build agent plans and implements against the signed spec
    REVIEW = "REVIEW"              # PR(s) open: CI, scope and spec-integrity gate; a human merges
    RELEASE = "RELEASE"            # merged; CI release workflow runs
    DONE = "DONE"
    CANCELLED = "CANCELLED"


BOARD: tuple[Stage, ...] = (Stage.INTENT, Stage.REQUIREMENTS, Stage.SIGN_OFF, Stage.BUILD, Stage.REVIEW,
                            Stage.RELEASE, Stage.DONE)
LABELS = {Stage.INTENT: "Intent", Stage.REQUIREMENTS: "Requirements", Stage.SIGN_OFF: "Sign-off",
          Stage.BUILD: "Build", Stage.REVIEW: "Review", Stage.RELEASE: "Release", Stage.DONE: "Done",
          Stage.CANCELLED: "Cancelled"}

_T: dict[Stage, set[Stage]] = {
    Stage.INTENT: {Stage.REQUIREMENTS},
    Stage.REQUIREMENTS: {Stage.SIGN_OFF},
    Stage.SIGN_OFF: {Stage.REQUIREMENTS, Stage.BUILD},   # more chat reopens requirements; human signs off
    Stage.BUILD: {Stage.REVIEW},
    Stage.REVIEW: {Stage.BUILD, Stage.RELEASE},          # PR closed without merge → back to build
    Stage.RELEASE: {Stage.DONE},
    Stage.DONE: set(),
    Stage.CANCELLED: set(),
}
for _s in BOARD[:-1]:
    _T[_s].add(Stage.CANCELLED)
TRANSITIONS = {k: frozenset(v) for k, v in _T.items()}

# Stage changes only a human may cause.
HUMAN_ONLY = frozenset({(Stage.SIGN_OFF, Stage.BUILD)})

# Which agent role a human chat message goes to, per stage.
CHAT_ROLE = {Stage.INTENT: "requirements", Stage.REQUIREMENTS: "requirements", Stage.SIGN_OFF: "requirements",
             Stage.BUILD: "build", Stage.REVIEW: "build"}


class StageError(ValueError):
    pass


def check(src: str, dst: str) -> None:
    if Stage(dst) not in TRANSITIONS[Stage(src)]:
        raise StageError(f"a change cannot move from {src} to {dst}")
