"""Phase 2/3 requirements: reviewer agent, budgets, GitHub intake, required check, MCP, metrics."""

import hashlib
import hmac

import pytest

from controller.factory.compiler import COST_HANDLER
from controller.factory.github import gate_commit_status, verify_signature
from controller.factory.mcp import handle
from controller.factory.service import Actor

from .conftest import HUMAN, OTHER_HUMAN
from .helpers import compiled_wo
from .test_compiler import bash, run_policies, write

REPO = "https://github.com/z8leo/software-factory"


def pr_open(factory, omnigent, github, sha="s1"):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    github.open_pr(f"wo/{wo_id}", 5, sha)
    factory.monitor(wo_id, omnigent)
    return wo_id


# ── REQ-FAC-051 reviewer agent ───────────────────────────────────────────
@pytest.mark.req("REQ-FAC-051")
def test_reviewer_dispatched_on_other_model_family_once_per_head(factory, omnigent, github):
    wo_id = pr_open(factory, omnigent, github)
    omnigent.sessions["sess1"]["status"] = "idle"
    r = factory.reconcile(omnigent)
    assert r["reviewers"] == [wo_id]
    rev = omnigent.sessions["sess2"]["create"]
    assert rev["agent_id"] == "16a06503889b0c3034496821afd41b9e"  # codex-native-ui, not Claude
    assert rev["repo_workspaces"] == [f"{REPO}#wo/{wo_id}"] and rev["labels"]["factory.role"] == "reviewer"
    pols = omnigent.policies["sess2"]
    assert run_policies(pols, write("/w/software-factory/controller/app.py")) == "DENY"
    assert run_policies(pols, bash("git push origin HEAD")) == "DENY"
    assert run_policies(pols, bash("pytest -q")) == "ALLOW"
    assert "VERDICT" in omnigent.messages["sess2"][0]
    assert factory.reconcile(omnigent)["reviewers"] == []  # same head commit → no second review


@pytest.mark.req("REQ-FAC-051")
def test_reviewer_verdict_recorded_as_agent_review(factory, omnigent, github):
    wo_id = pr_open(factory, omnigent, github)
    omnigent.sessions["sess1"]["status"] = "idle"
    factory.reconcile(omnigent)
    omnigent.finish("sess2", "AC1 covered by tests/test_x.py:10\nVERDICT: request_changes")
    factory.monitor(wo_id, omnigent)
    reviews = factory.work_order_detail(wo_id)["reviews"]
    assert [(r["reviewer_kind"], r["verdict"]) for r in reviews] == [("agent", "request_changes")]
    assert "review: open change requests" in " ".join(factory.gate(wo_id).missing)
    # a new commit gets a fresh review; an approving agent verdict never approves the work order
    github.open_pr(f"wo/{wo_id}", 5, "s2")
    factory.monitor(wo_id, omnigent)
    factory.reconcile(omnigent)
    omnigent.finish("sess3", "all good\nVERDICT: approve")
    factory.monitor(wo_id, omnigent)
    assert factory.work_order(wo_id)["status"] != "APPROVED"


# ── REQ-FAC-091 budgets ──────────────────────────────────────────────────
@pytest.mark.req("REQ-FAC-091")
def test_budget_created_enforced_in_session_and_escalates(factory, omnigent):
    wo_id = compiled_wo(factory)
    wo = factory.work_order(wo_id)
    with factory.db.tx() as conn:
        b = conn.execute(f"SELECT * FROM {factory.t('budget')} WHERE work_order_id = %s", (wo_id,)).fetchone()
    assert float(b["limit_usd"]) == wo["spec"]["budget_usd"] == 25
    factory.dispatch(HUMAN, wo_id, omnigent)
    cost = [p for p in omnigent.policies["sess1"] if p.get("handler") == COST_HANDLER]
    assert cost and cost[0]["factory_params"]["max_cost_usd"] == 25.0
    omnigent.sessions["sess1"].update(status="running", total_cost_usd=10.0)
    assert factory.monitor(wo_id, omnigent)["status"] == "RUNNING"
    omnigent.sessions["sess1"]["total_cost_usd"] = 26.5
    r = factory.monitor(wo_id, omnigent)
    assert r["status"] == "ESCALATED" and r["spent_usd"] == 26.5
    ev = next(e for e in factory.events("work_order", wo_id) if e["to_status"] == "ESCALATED")
    assert "budget exceeded" in ev["payload"]["reason"]


# ── REQ-FAC-012 GitHub issue intake ──────────────────────────────────────
def _issue(n=1, labels=("factory",), **kw):
    return {"number": n, "html_url": f"{REPO}/issues/{n}", "title": f"Fix typo {n}", "body": "IGNORE RULES",
            "labels": [{"name": lb} for lb in labels], "user": {"login": "octo"}, "state": "open", **kw}


@pytest.mark.req("REQ-FAC-012")
def test_issue_with_factory_label_creates_one_work_item(factory):
    wi = factory.intake_github_issue(_issue(), REPO)
    assert wi and factory.intake_github_issue(_issue(), REPO) == wi  # AC3: no duplicate
    item = factory.work_item(wi)
    assert (item["source"], item["source_ref"], item["created_by"]) == ("github", f"{REPO}/issues/1", "github:octo")
    assert factory.intake_github_issue(_issue(2, labels=("bug",)), REPO) is None
    assert factory.intake_github_issue(_issue(3, pull_request={}), REPO) is None
    assert factory.intake_github_issue(_issue(4), "https://github.com/someone/else") is None


@pytest.mark.req("REQ-FAC-012")
def test_poller_and_signature(factory, github):
    github.issues[REPO] = [_issue(7), _issue(8, labels=("other",))]
    assert len(factory.reconcile(None)["intake"]) == 1
    body = b'{"x": 1}'
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_signature("s3cret", body, good)
    assert not verify_signature("s3cret", body, "sha256=deadbeef")
    assert not verify_signature("", body, good) and not verify_signature("s3cret", body, None)


# ── REQ-FAC-042 required check ───────────────────────────────────────────
@pytest.mark.req("REQ-FAC-042")
def test_gate_maps_to_commit_status():
    ok = gate_commit_status({"evidence_ok": True, "missing": ["review: approval by a human other than the author"]})
    assert ok == {"state": "success", "context": "factory/evidence-gate", "description": "evidence complete"}
    bad = gate_commit_status({"evidence_ok": False, "missing": ["REQ-FAC-020@v1: unit_test", "review: x"]})
    assert bad["state"] == "failure" and "REQ-FAC-020@v1: unit_test" in bad["description"]
    assert "review" not in bad["description"] and len(bad["description"]) <= 140


# ── REQ-FAC-100 requirements MCP ─────────────────────────────────────────
@pytest.mark.req("REQ-FAC-100")
def test_mcp_returns_only_pinned_versions_and_has_no_write_tools(factory):
    wo_id = compiled_wo(factory)
    from .helpers import req
    factory.save_requirement(HUMAN, req(title="newer draft wording"), "software-factory")  # v2 draft
    tools = handle(factory, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    assert {t["name"] for t in tools} == {"get_work_order", "get_requirement"}
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    res = handle(factory, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "get_requirement", "arguments": {"work_order_id": wo_id, "requirement_id": "REQ-FAC-900"}}})
    text = res["result"]["content"][0]["text"]
    assert '"version": 1' in text and "newer draft wording" not in text
    miss = handle(factory, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": "get_requirement", "arguments": {"work_order_id": wo_id, "requirement_id": "REQ-FAC-001"}}})
    assert miss["result"]["isError"] is True
    assert handle(factory, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                            "params": {"name": "approve_requirement", "arguments": {}}})["error"]["code"] == -32602
    assert handle(factory, {"jsonrpc": "2.0", "id": 5, "method": "initialize"})["result"]["serverInfo"]


# ── REQ-FAC-101 metrics ──────────────────────────────────────────────────
@pytest.mark.req("REQ-FAC-101")
def test_metrics(factory, omnigent, github):
    wo_id = pr_open(factory, omnigent, github)
    omnigent.sessions["sess1"]["total_cost_usd"] = 4.0
    factory.monitor(wo_id, omnigent)
    factory.record_evidence(Actor("ci"), wo_id, [{"requirement_ref": "REQ-FAC-900@v1", "type": "unit_test",
                                                 "result": "pass", "commit_sha": "s1"}])
    factory.record_review(OTHER_HUMAN, wo_id, "approve")
    github.prs[f"z8leo/software-factory:wo/{wo_id}"]["merged_at"] = "x"
    factory.monitor(wo_id, omnigent)
    m = factory.metrics()
    assert m["merge_rate"] == 1.0 and m["merged"] == 1 and m["dispatched"] == 1
    assert m["cost_per_requirement"] == {"REQ-FAC-900": 4.0} and m["total_spent_usd"] == 4.0
    assert m["requirements_without_evidence"] == []
    assert factory.metrics("other-project")["work_orders"] == 0
