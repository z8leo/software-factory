"""End-to-end controller flow with fake Omnigent/GitHub: intake → … → RELEASED."""

import pytest

from controller.factory.omnigent import OmnigentError
from controller.factory.service import Actor, ConcurrencyError, FactoryError

from .conftest import AGENT, HUMAN, OTHER_HUMAN
from .helpers import approved_req, compiled_wo


def evidence_for(factory, wo_id, sha, result="pass"):
    wo = factory.work_order(wo_id)
    return factory.record_evidence(Actor("ci@github"), wo_id, [
        {"requirement_ref": r, "type": "unit_test", "result": result, "commit_sha": sha} for r in wo["req_refs"]])


@pytest.mark.req("REQ-FAC-023")
def test_transitions_are_audited_and_optimistically_locked(factory):
    wo_id = compiled_wo(factory)
    evs = [(e["from_status"], e["to_status"], e["actor"]) for e in factory.events("work_order", wo_id)
           if e["kind"] == "transition"]
    assert evs[::-1] == [("DRAFT", "SPEC_APPROVED", HUMAN.identity), ("SPEC_APPROVED", "COMPILED", "factory-controller")]
    stale_copy = factory.work_order(wo_id)
    factory.cancel(HUMAN, wo_id, "first")
    from controller.factory.states import WO
    with factory.db.tx() as conn, pytest.raises((ConcurrencyError, ValueError)):
        factory._transition(conn, stale_copy, WO.CANCELLED, HUMAN.identity)


def test_spec_approval_is_human_only(factory):
    approved_req(factory)
    wi = factory.create_work_item(HUMAN, "software-factory", "Feature", req_ids=["REQ-FAC-900"])
    wo = factory.create_work_order(HUMAN, wi)
    with pytest.raises(FactoryError, match="human"):
        factory.approve_spec(AGENT, wo)


def test_medium_work_item_needs_requirements(factory):
    wi = factory.create_work_item(HUMAN, "software-factory", "Add a new dashboard page")
    with pytest.raises(FactoryError, match="link at least one requirement"):
        factory.create_work_order(HUMAN, wi)


@pytest.mark.req("REQ-FAC-030")
@pytest.mark.req("REQ-FAC-022")
def test_dispatch_creates_one_session_with_policies_before_message(factory, omnigent):
    wo_id = compiled_wo(factory)
    d = factory.dispatch(HUMAN, wo_id, omnigent)
    assert d["status"] == "ACTIVE" and d["omnigent_session_id"] == "sess1"
    create = omnigent.sessions["sess1"]["create"]
    assert create["title"] == wo_id
    assert create["repo_workspaces"] == ["https://github.com/z8leo/software-factory#main"]
    assert create["labels"]["factory.work_order"] == wo_id
    assert omnigent.calls[0] == "create" and omnigent.calls[-1] == "message"
    assert all(c.startswith("policy:") for c in omnigent.calls[1:-1]) and len(omnigent.calls) > 3
    assert wo_id in omnigent.messages["sess1"][0]
    wo = factory.work_order(wo_id)
    assert wo["status"] == "DISPATCHED" and wo["session_id"] == "sess1"
    # idempotent: a second dispatch returns the same dispatch, no new session
    again = factory.dispatch(HUMAN, wo_id, omnigent)
    assert again["id"] == d["id"] and omnigent.calls.count("create") == 1


@pytest.mark.req("REQ-FAC-030")
def test_dispatch_failure_keeps_compiled_and_retries_same_key(factory, omnigent):
    wo_id = compiled_wo(factory)
    omnigent.fail_create = OmnigentError("403 no access")
    with pytest.raises(FactoryError, match="dispatch failed"):
        factory.dispatch(HUMAN, wo_id, omnigent)
    detail = factory.work_order_detail(wo_id)
    assert detail["work_order"]["status"] == "COMPILED"
    assert detail["dispatches"][0]["status"] == "FAILED" and "403" in detail["dispatches"][0]["error"]
    omnigent.fail_create = None
    d = factory.dispatch(HUMAN, wo_id, omnigent)
    assert d["attempts"] == 2 and d["idempotency_key"] == detail["dispatches"][0]["idempotency_key"]


@pytest.mark.req("REQ-FAC-031")
def test_monitor_running_pr_open_and_evidence(factory, omnigent, github):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    omnigent.sessions["sess1"]["status"] = "running"
    assert factory.monitor(wo_id, omnigent)["status"] == "RUNNING"
    github.open_pr(f"wo/{wo_id}", 7, "abc123")
    r = factory.monitor(wo_id, omnigent)
    wo = factory.work_order(wo_id)
    assert wo["pr_number"] == 7 and wo["pr_url"].endswith("/pull/7")
    # pr, scope_check, unit_tests, verification_report collected; per-requirement unit_test still missing
    assert r["status"] == "BLOCKED_EVIDENCE"
    gate = factory.gate(wo_id)
    assert gate.missing == [f"{wo['req_refs'][0]}: unit_test", "review: approval by a human other than the author"]
    assert gate.head_sha == "abc123"


@pytest.mark.req("REQ-FAC-031")
def test_monitor_escalates_failed_session(factory, omnigent):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    omnigent.sessions["sess1"]["status"] = "failed"
    assert factory.monitor(wo_id, omnigent)["status"] == "ESCALATED"
    factory.reset_for_redispatch(HUMAN, wo_id, "try again")
    d2 = factory.dispatch(HUMAN, wo_id, omnigent)
    assert d2["omnigent_session_id"] == "sess2" and d2["idempotency_key"].endswith(":2")


@pytest.mark.req("REQ-FAC-031")
def test_monitor_escalates_idle_session_without_pr(factory, omnigent):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    omnigent.sessions["sess1"].update(status="idle", updated_at=0)
    assert factory.monitor(wo_id, omnigent)["status"] == "ESCALATED"


@pytest.mark.req("REQ-FAC-040")
def test_evidence_must_reference_pinned_requirement(factory, omnigent):
    wo_id = compiled_wo(factory)
    with pytest.raises(FactoryError, match="not pinned"):
        factory.record_evidence(HUMAN, wo_id, [{"requirement_ref": "REQ-FAC-999@v1", "type": "unit_test",
                                                "result": "pass"}])
    factory.record_evidence(Actor("ci@github"), wo_id, [{"requirement_ref": "REQ-FAC-900@v1", "type": "unit_test",
                                                         "result": "pass", "commit_sha": "s1"}])
    d = factory.work_order_detail(wo_id)
    assert d["evidence"][0]["reported_by"] == "ci@github"
    assert d["commits"][0]["sha"] == "s1"


@pytest.mark.req("REQ-FAC-041")
@pytest.mark.req("REQ-FAC-050")
@pytest.mark.req("REQ-FAC-060")
def test_full_flow_to_release(factory, omnigent, github):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    github.open_pr(f"wo/{wo_id}", 8, "sha1")
    assert factory.monitor(wo_id, omnigent)["status"] == "BLOCKED_EVIDENCE"
    res = evidence_for(factory, wo_id, "sha1")
    assert res["evidence_ok"] and not res["review_ok"]
    assert factory.work_order(wo_id)["status"] == "VERIFIED"
    # A failing test on a newer commit blocks again
    github.open_pr(f"wo/{wo_id}", 8, "sha2")
    evidence_for(factory, wo_id, "sha2", result="fail")
    assert factory.work_order(wo_id)["status"] == "BLOCKED_EVIDENCE"
    factory.monitor(wo_id, omnigent)
    evidence_for(factory, wo_id, "sha2")
    assert factory.work_order(wo_id)["status"] == "VERIFIED"
    # agent identities cannot record human reviews; the authoring session identity cannot review
    with pytest.raises(FactoryError):
        factory.record_review(AGENT, wo_id, "approve")
    with pytest.raises(FactoryError, match="authoring identity"):
        factory.record_review(Actor("omnigent-session:sess1"), wo_id, "approve", reviewer_kind="agent")
    factory.record_review(Actor("reviewer-bot"), wo_id, "approve", reviewer_kind="agent")
    assert factory.work_order(wo_id)["status"] == "VERIFIED"  # agent verdicts never approve
    factory.record_review(OTHER_HUMAN, wo_id, "approve", "looks good")
    assert factory.work_order(wo_id)["status"] == "APPROVED"
    github.prs[f"z8leo/software-factory:wo/{wo_id}"]["merged_at"] = "2026-12-11T12:00:00Z"
    assert factory.monitor(wo_id, omnigent)["status"] == "MERGED"
    with pytest.raises(FactoryError):
        factory.release(AGENT, wo_id)
    factory.release(HUMAN, wo_id, "deployed with databricks bundle deploy")
    assert factory.work_order(wo_id)["status"] == "RELEASED"
    assert factory.work_item(factory.work_order(wo_id)["work_item_id"])["status"] == "DONE"


@pytest.mark.req("REQ-FAC-041")
def test_scope_check_blocks_guardrail_edits(factory, omnigent, github):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    github.open_pr(f"wo/{wo_id}", 9, "sha9", files=["controller/app.py", ".github/workflows/ci.yml"])
    factory.monitor(wo_id, omnigent)
    evidence_for(factory, wo_id, "sha9")
    g = factory.gate(wo_id)
    assert not g.evidence_ok and "output: scope_check" in g.missing


@pytest.mark.req("REQ-FAC-041")
def test_merge_without_factory_approval_is_flagged(factory, omnigent, github):
    wo_id = compiled_wo(factory)
    factory.dispatch(HUMAN, wo_id, omnigent)
    pr = github.open_pr(f"wo/{wo_id}", 10, "s10")
    pr["merged_at"] = "2026-12-11T12:00:00Z"
    factory.monitor(wo_id, omnigent)
    assert factory.work_order(wo_id)["status"] == "MERGED"
    ev = next(e for e in factory.events("work_order", wo_id) if e["to_status"] == "MERGED")
    assert ev["payload"]["merged_without_factory_approval"] is True


@pytest.mark.req("REQ-FAC-081")
def test_new_requirement_version_marks_work_orders_stale_and_recompile(factory, omnigent):
    wo_id = compiled_wo(factory)
    from .helpers import req
    factory.save_requirement(HUMAN, req(title="tightened requirement"), "software-factory")
    stale = factory.approve_requirement(HUMAN, "REQ-FAC-900", 2)
    assert stale == [wo_id]
    wo = factory.work_order(wo_id)
    assert wo["status"] == "STALE" and "REQ-FAC-900@v1 superseded by REQ-FAC-900@v2" in wo["stale_reason"]
    factory.recompile(HUMAN, wo_id)
    wo = factory.work_order(wo_id)
    assert (wo["status"], wo["revision"], wo["req_refs"]) == ("DRAFT", 2, ["REQ-FAC-900@v2"])


@pytest.mark.req("REQ-FAC-080")
def test_reconcile_auto_dispatches_small_and_is_idempotent(factory, omnigent):
    wi = factory.create_work_item(HUMAN, "software-factory", "Fix typo in README",
                                  "README says 'factroy' in the first heading; fix the spelling.")
    wo_small = factory.create_work_order(HUMAN, wi)
    factory.approve_spec(HUMAN, wo_small)
    wo_medium = compiled_wo(factory)
    r1 = factory.reconcile(omnigent)
    assert r1["dispatched"] == [wo_small] and not r1["errors"]
    assert factory.work_order(wo_medium)["status"] == "COMPILED"  # supervised: humans dispatch
    r2 = factory.reconcile(omnigent)
    assert r2["dispatched"] == [] and omnigent.calls.count("create") == 1
    assert [m["work_order"] for m in r2["monitored"]] == [wo_small]


@pytest.mark.req("REQ-FAC-090")
def test_every_action_is_attributed(factory, omnigent):
    wo_id = compiled_wo(factory)
    factory.dispatch(OTHER_HUMAN, wo_id, omnigent)
    actors = {e["actor"] for e in factory.events(limit=500)}
    assert {HUMAN.identity, OTHER_HUMAN.identity, "factory-controller"} <= actors


@pytest.mark.req("REQ-FAC-092")
def test_self_project_registered(factory):
    p = factory.project("software-factory")
    assert p["key"] == "FAC"
    assert [(r["name"], r["repo_url"], r["default_branch"]) for r in p["repos"]] == [
        ("software-factory", "https://github.com/z8leo/software-factory", "main")]


@pytest.mark.req("REQ-FAC-030")
@pytest.mark.req("REQ-FAC-080")
def test_human_dispatch_request_is_executed_by_reconciler(factory, omnigent):
    wo_id = compiled_wo(factory)
    with pytest.raises(FactoryError, match="human"):
        factory.request_dispatch(AGENT, wo_id)
    d1 = factory.request_dispatch(HUMAN, wo_id)
    d2 = factory.request_dispatch(HUMAN, wo_id)
    assert d1["id"] == d2["id"] and d1["status"] == "REQUESTED"
    r = factory.reconcile(omnigent)
    assert r["dispatched"] == [wo_id] and omnigent.calls.count("create") == 1
    d = factory.work_order_detail(wo_id)["dispatches"]
    assert len(d) == 1 and d[0]["status"] == "ACTIVE" and d[0]["created_by"] == HUMAN.identity
    assert factory.reconcile(omnigent)["dispatched"] == []


@pytest.mark.req("REQ-FAC-020")
def test_small_item_without_requirements_needs_a_description(factory):
    wi = factory.create_work_item(HUMAN, "software-factory", "first run", labels=["risk:small"])
    with pytest.raises(FactoryError, match="describe the change"):
        factory.create_work_order(HUMAN, wi)
