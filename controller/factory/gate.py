"""Evidence gate (concept §5.4, §8.5, §9.4; REQ-FAC-041). Pure and deterministic.

No LLM is involved: the gate is a function of the pinned requirements, the
evidence records and the review decisions.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .requirements import ref

# Evidence types that are not tied to a particular commit.
_SHA_INDEPENDENT = {"manual_review", "pr"}


@dataclass
class GateResult:
    evidence_ok: bool
    review_ok: bool
    head_sha: str | None
    missing: list[str] = field(default_factory=list)
    satisfied: list[str] = field(default_factory=list)

    @property
    def merge_ready(self) -> bool:
        return self.evidence_ok and self.review_ok

    def as_dict(self) -> dict:
        return {
            "evidence_ok": self.evidence_ok,
            "review_ok": self.review_ok,
            "merge_ready": self.merge_ready,
            "head_sha": self.head_sha,
            "missing": self.missing,
            "satisfied": self.satisfied,
        }


def _latest(evidence: list[dict]) -> dict[tuple, dict]:
    """Latest record per (requirement_ref, type, commit_sha); later ts/id wins."""
    out: dict[tuple, dict] = {}
    for e in sorted(evidence, key=lambda e: (e["ts"], e.get("id") or 0)):
        out[(e.get("requirement_ref"), e["type"], e.get("commit_sha"))] = e
    return out


def head_sha_of(evidence: list[dict]) -> str | None:
    with_sha = [e for e in evidence if e.get("commit_sha")]
    if not with_sha:
        return None
    return max(with_sha, key=lambda e: (e["ts"], e.get("id") or 0))["commit_sha"]


def _passes(latest: dict[tuple, dict], req_ref: str | None, etype: str, head: str | None) -> bool:
    if etype in _SHA_INDEPENDENT:
        candidates = [e for (r, t, _), e in latest.items() if r == req_ref and t == etype]
        if not candidates:
            return False
        newest = max(candidates, key=lambda e: (e["ts"], e.get("id") or 0))
        return newest["result"] == "pass"
    e = latest.get((req_ref, etype, head))
    return e is not None and e["result"] == "pass"


def evaluate(spec: dict, requirements: list[dict], evidence: list[dict], reviews: list[dict],
             author_identities: set[str] | None = None) -> GateResult:
    """Evaluate the gate for one work order.

    :param spec: compiled work-order spec (requirements, outputs_required).
    :param requirements: the pinned requirement rows (id, version, required_verification).
    :param evidence: evidence rows for the work order.
    :param reviews: review_decision rows for the work order.
    :param author_identities: identities that authored the change; their reviews never count.
    """
    authors = {a.lower() for a in (author_identities or set())}
    head = head_sha_of(evidence)
    latest = _latest(evidence)
    missing: list[str] = []
    satisfied: list[str] = []

    by_ref = {ref(r["id"], r["version"]): r for r in requirements}
    for req_ref in spec.get("requirements", []):
        req = by_ref.get(req_ref)
        if req is None:
            missing.append(f"{req_ref}: requirement version not found")
            continue
        for etype in req["required_verification"]:
            key = f"{req_ref}: {etype}"
            (satisfied if _passes(latest, req_ref, etype, head) else missing).append(key)

    for output in spec.get("outputs_required", []):
        key = f"output: {output}"
        (satisfied if _passes(latest, None, output, head) else missing).append(key)

    evidence_ok = not missing
    # Latest verdict per reviewer; a human approval by a non-author is required and no open change request.
    verdicts: dict[str, dict] = {}
    for r in sorted(reviews, key=lambda r: (r["ts"], r.get("id") or 0)):
        verdicts[r["reviewer"].lower()] = r
    human_approvals = [r for who, r in verdicts.items()
                       if r["reviewer_kind"] == "human" and r["verdict"] == "approve" and who not in authors]
    changes_requested = [r for r in verdicts.values() if r["verdict"] == "request_changes"]
    review_ok = bool(human_approvals) and not changes_requested
    if not human_approvals:
        missing_review = "review: approval by a human other than the author"
    elif changes_requested:
        missing_review = "review: open change requests"
    else:
        missing_review = None
    if missing_review:
        missing.append(missing_review)
    else:
        satisfied.append("review: human approval")
    return GateResult(evidence_ok=evidence_ok, review_ok=review_ok, head_sha=head, missing=missing, satisfied=satisfied)
