"""Requirement model, validation and EARS lint (concept §6). Pure, no I/O."""

from __future__ import annotations

import re
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

RiskTier = Literal["small", "medium", "large", "legacy"]
Verification = Literal[
    "unit_test", "integration_test", "e2e_test", "eval", "security_scan", "manual_review", "bundle_validate"
]
RISK_ORDER: dict[str, int] = {"small": 0, "medium": 1, "large": 2, "legacy": 3}

REQ_ID_RE = re.compile(r"^REQ-[A-Z0-9]+-[0-9]{3,}$")
REF_RE = re.compile(r"^(REQ-[A-Z0-9]+-[0-9]{3,})@v([0-9]+)$")
# EARS: ubiquitous "THE SYSTEM SHALL", event "WHEN", unwanted "IF … THEN", state "WHILE", optional "WHERE".
_EARS_RE = re.compile(r"^\s*((WHEN|WHILE|WHERE|IF)\b.+\bTHE SYSTEM SHALL\b|THE SYSTEM SHALL\b)", re.DOTALL)


class AcceptanceCriterion(BaseModel):
    id: str = Field(pattern=r"^AC[0-9]+$")
    text: str = Field(min_length=10)


class RequirementIn(BaseModel):
    """One requirement version as authored (seed file, import form, API)."""

    id: str
    title: str = Field(min_length=5, max_length=200)
    area: str | None = None
    phase: int | None = Field(default=None, ge=1, le=3)
    risk_tier: RiskTier
    description: str | None = None
    acceptance_criteria: list[AcceptanceCriterion] = Field(min_length=1)
    non_goals: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    required_verification: list[Verification] = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)
    source: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not REQ_ID_RE.match(v):
            raise ValueError("id must look like REQ-<AREA>-<NNN>, e.g. REQ-FAC-020")
        return v

    @field_validator("depends_on")
    @classmethod
    def _deps(cls, v: list[str]) -> list[str]:
        for d in v:
            if not REQ_ID_RE.match(d):
                raise ValueError(f"depends_on entry {d!r} is not a requirement id")
        return v

    @field_validator("acceptance_criteria")
    @classmethod
    def _unique_ac(cls, v: list[AcceptanceCriterion]) -> list[AcceptanceCriterion]:
        ids = [a.id for a in v]
        if len(ids) != len(set(ids)):
            raise ValueError("acceptance criterion ids must be unique")
        return v


def lint(req: RequirementIn | dict) -> list[str]:
    """Return human-readable warnings (non-blocking)."""
    acs = req.acceptance_criteria if isinstance(req, RequirementIn) else req.get("acceptance_criteria", [])
    warnings: list[str] = []
    for ac in acs:
        ac_id, text = (ac.id, ac.text) if isinstance(ac, AcceptanceCriterion) else (ac["id"], ac["text"])
        if not _EARS_RE.match(text):
            warnings.append(f"{ac_id}: not in EARS form (WHEN/IF/WHILE/WHERE … THE SYSTEM SHALL …)")
    return warnings


def ref(req_id: str, version: int) -> str:
    return f"{req_id}@v{version}"


def parse_ref(value: str) -> tuple[str, int]:
    m = REF_RE.match(value.strip())
    if not m:
        raise ValueError(f"{value!r} is not a pinned requirement ref (REQ-…@vN)")
    return m.group(1), int(m.group(2))


def parse_seed(text: str) -> tuple[str | None, list[RequirementIn]]:
    """Parse the seed/import YAML format: either {product, requirements: [...]} or a bare list."""
    data = yaml.safe_load(text)
    product = None
    if isinstance(data, dict):
        product = data.get("product")
        items = data.get("requirements", [])
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("expected a YAML list of requirements or a mapping with 'requirements'")  # noqa: TRY004 (user input)
    reqs = [RequirementIn.model_validate({k: v for k, v in item.items() if k not in ("version", "status", "product")})
            for item in items]
    ids = [r.id for r in reqs]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"duplicate requirement ids: {sorted(dupes)}")
    return product, reqs


def dump_seed(product: str, rows: list[dict]) -> str:
    """Render requirement rows (latest versions) in the seed format."""
    out = []
    for r in rows:
        item = {
            "id": r["id"], "version": r["version"], "status": r["status"], "title": r["title"],
            "area": r.get("area"), "phase": r.get("phase"), "risk_tier": r["risk_tier"],
            "source": r["source"], "description": r.get("description"),
            "acceptance_criteria": r["acceptance_criteria"], "non_goals": r.get("non_goals") or [],
            "constraints": r.get("constraints") or [], "required_verification": r["required_verification"],
            "depends_on": r.get("depends_on") or [],
        }
        out.append({k: v for k, v in item.items() if v not in (None, [], "")})
    return yaml.safe_dump({"product": product, "requirements": out}, sort_keys=False, allow_unicode=True, width=110)
