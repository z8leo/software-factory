"""Deterministic risk-tier classification (concept §5.3, REQ-FAC-011). Pure, no I/O.

Rules are versioned with RULES_VERSION; change them through a PR. An LLM triage
agent may *suggest* a tier, but only these rules (or a recorded human override)
decide it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .requirements import RISK_ORDER

RULES_VERSION = "risk-rules/1"

_LARGE = re.compile(
    r"\b(auth(entication|orization)?|login|oauth|token|secret|credential|permission|acl|grant|"
    r"payment|billing|invoice|migration|migrate|schema change|drop table|delete data|pii|gdpr|"
    r"encrypt|security|production deploy|prod)\b",
    re.IGNORECASE,
)
_LEGACY = re.compile(r"\b(legacy|undocumented|reverse[- ]engineer)\b", re.IGNORECASE)
_SMALL = re.compile(
    r"\b(typo|docs?|documentation|readme|comment|test(s)?|flaky|lint|format(ting)?|"
    r"dependency|dependencies|bump|upgrade|rename|copy|wording)\b",
    re.IGNORECASE,
)
_LABEL_TIER = {"risk:small": "small", "risk:medium": "medium", "risk:large": "large", "risk:legacy": "legacy"}


@dataclass(frozen=True)
class RiskResult:
    tier: str
    reasons: list[str]


def classify(title: str, description: str = "", labels: list[str] | None = None,
             linked_requirement_tiers: list[str] | None = None) -> RiskResult:
    labels = labels or []
    linked = linked_requirement_tiers or []
    text = f"{title}\n{description}"
    reasons: list[str] = [RULES_VERSION]

    label_tiers = [_LABEL_TIER[lbl] for lbl in labels if lbl in _LABEL_TIER]
    if label_tiers:
        tier = max(label_tiers, key=RISK_ORDER.__getitem__)
        reasons.append(f"label → {tier}")
    elif m := _LEGACY.search(text):
        tier = "legacy"
        reasons.append(f"keyword '{m.group(0)}' → legacy")
    elif m := _LARGE.search(text):
        tier = "large"
        reasons.append(f"keyword '{m.group(0)}' → large")
    elif m := _SMALL.search(title):
        tier = "small"
        reasons.append(f"keyword '{m.group(0)}' in title → small")
    else:
        tier = "medium"
        reasons.append("default → medium (feature)")

    if linked:
        floor = max(linked, key=RISK_ORDER.__getitem__)
        if RISK_ORDER[floor] > RISK_ORDER[tier]:
            reasons.append(f"raised to linked requirement tier {floor}")
            tier = floor
    return RiskResult(tier=tier, reasons=reasons)
