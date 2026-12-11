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
    heads: dict[str, str | None] = field(default_factory=dict)

    @property
    def merge_ready(self) -> bool:
        return self.evidence_ok and self.review_ok

    def as_dict(self) -> dict:
        return {
            "evidence_ok": self.evidence_ok,
            "review_ok": self.review_ok,
            "merge_ready": self.merge_ready,
            "head_sha": self.head_sha,
            "heads": self.heads,
            "missing": self.missing,
            "satisfied": self.satisfied,
        }


def _norm(evidence: list[dict], primary: str | None) -> list[dict]:
    """Evidence without a repo applies to the primary (first target) repository."""
    return [{**e, "repo": e.get("repo") or primary} for e in evidence]


def _latest(evidence: list[dict]) -> dict[tuple, dict]:
    """Latest record per (repo, requirement_ref, type, commit_sha); later ts/id wins."""
    out: dict[tuple, dict] = {}
    for e in sorted(evidence, key=lambda e: (e["ts"], e.get("id") or 0)):
        out[(e.get("repo"), e.get("requirement_ref"), e["type"], e.get("commit_sha"))] = e
    return out


def head_sha_of(evidence: list[dict], repo: str | None = None) -> str | None:
    with_sha = [e for e in evidence if e.get("commit_sha") and (repo is None or e.get("repo") == repo)]
    if not with_sha:
        return None
    return max(with_sha, key=lambda e: (e["ts"], e.get("id") or 0))["commit_sha"]


def _result(latest: dict[tuple, dict], repo: str | None, req_ref: str | None, etype: str,
            head: str | None) -> str | None:
    """'pass' / 'fail' / None (no evidence) for one repository."""
    if etype in _SHA_INDEPENDENT:
        candidates = [e for (rp, r, t, _), e in latest.items() if rp == repo and r == req_ref and t == etype]
        if not candidates:
            return None
        return max(candidates, key=lambda e: (e["ts"], e.get("id") or 0))["result"]
    e = latest.get((repo, req_ref, etype, head))
    return e["result"] if e else None


def evaluate(spec: dict, requirements: list[dict], evidence: list[dict], reviews: list[dict],
             author_identities: set[str] | None = None) -> GateResult:
    """Evaluate the gate for one work order.

    Per target repository (REQ-FAC-110 AC6): every required output must pass at that repository's
    head commit. Per pinned requirement: each required verification type must pass in at least one
    repository and must not be failing in any repository.

    :param spec: compiled work-order spec (requirements, outputs_required, repositories).
    :param requirements: the pinned requirement rows (id, version, required_verification).
    :param evidence: evidence rows for the work order.
    :param reviews: review_decision rows for the work order.
    :param author_identities: identities that authored the change; their reviews never count.
    """
    authors = {a.lower() for a in (author_identities or set())}
    repos = [r["name"] for r in spec.get("repositories") or []] or [None]
    multi = len(repos) > 1
    evidence = _norm(evidence, repos[0])
    heads = {r: head_sha_of(evidence, r) for r in repos}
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
            results = [_result(latest, r, req_ref, etype, heads[r]) for r in repos]
            ok = "pass" in results and "fail" not in results
            (satisfied if ok else missing).append(f"{req_ref}: {etype}")

    for output in spec.get("outputs_required", []):
        for r in repos:
            key = f"output: {output}" + (f" [{r}]" if multi else "")
            ok = _result(latest, r, None, output, heads[r]) == "pass"
            (satisfied if ok else missing).append(key)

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
        missing.append("review: approval by a human other than the author")
    if changes_requested:
        missing.append("review: open change requests (" + ", ".join(r["reviewer"] for r in changes_requested) + ")")
    if review_ok:
        satisfied.append("review: human approval")
    head = heads[repos[0]]
    return GateResult(evidence_ok=evidence_ok, review_ok=review_ok, head_sha=head, missing=missing,
                      satisfied=satisfied, heads={k: v for k, v in heads.items() if k})
