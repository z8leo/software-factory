"""A change end to end: intent → requirements chat → sign-off → build → review → release → done."""

import time

import pytest

from controller.factory.service import Actor, FactoryError
from controller.factory.stages import StageError, check

from .conftest import HUMAN, OTHER, REPO

BLOB = "blob-v1"


def start(factory, intent="Show the cost of each change on its board card"):
    return factory.create_change(HUMAN, "software-factory", intent)


def to_sign_off(factory, omnigent, github):
    cid = start(factory)
    ch = factory.change(cid)
    github.push_spec(REPO, ch["branch"], ch["spec_path"], "# spec\n- **R1** WHEN …", "c1", BLOB)
    omnigent.reply(factory.sessions(cid)[0]["omnigent_session_id"], "Spec written.\nSPEC READY")
    factory.tick()
    assert factory.change(cid)["stage"] == "SIGN_OFF"
    return cid


def test_stage_rules():
    check("SIGN_OFF", "BUILD")
    for src, dst in [("INTENT", "BUILD"), ("REQUIREMENTS", "BUILD"), ("BUILD", "DONE"), ("DONE", "BUILD")]:
        with pytest.raises(StageError):
            check(src, dst)


def test_intent_starts_requirements_agent_with_policies_first(factory, omnigent):
    cid = start(factory)
    ch = factory.change(cid)
    assert ch["stage"] == "REQUIREMENTS" and ch["pending_message"] is None
    assert ch["branch"] == f"change/{cid}" and ch["spec_path"] == f"specs/{cid}/requirements.md"
    create = omnigent.sessions["s1"]["create"]
    assert create["repo_workspaces"] == [f"{REPO}#main"] and create["git_credential_id"] == 77
    assert create["project_id"] == "omni-default" and create["labels"]["factory.role"] == "requirements"
    assert omnigent.calls[0] == "create" and omnigent.calls[-1] == "message:s1"
    assert all(c.startswith("policy:") for c in omnigent.calls[1:-1])
    brief = omnigent.messages("s1")[0]
    assert "<intent>" in brief and "Show the cost of each change" in brief and ch["spec_path"] in brief
    # the app stores no content: only a short title remains
    assert factory.change(cid)["title"].startswith("Show the cost")


def test_chat_is_relayed_and_read_live_from_the_session(factory, omnigent):
    cid = start(factory)
    omnigent.reply("s1", "Which projects? Should totals include cancelled changes?")
    factory.send_message(HUMAN, cid, "All projects. No, exclude cancelled.")
    assert omnigent.messages("s1")[-1] == "[alice@example.com] All projects. No, exclude cancelled."
    chat = factory.chat(cid)
    assert [m["who"] for m in chat] == ["human", "agent", "human"]
    assert chat[0]["text"] == "Show the cost of each change on its board card"  # intent, not the briefing
    with pytest.raises(FactoryError):
        factory.send_message(Actor("factory"), cid, "agents can't use the human chat")


def test_spec_in_repo_moves_to_sign_off_and_more_chat_reopens(factory, omnigent, github):
    cid = start(factory)
    omnigent.reply("s1", "Questions…")
    factory.tick()
    assert factory.change(cid)["stage"] == "REQUIREMENTS"  # idle, but no spec in the repo yet
    cid2 = to_sign_off(factory, omnigent, github)
    factory.send_message(HUMAN, cid2, "Also show the cost per stage")
    assert factory.change(cid2)["stage"] == "REQUIREMENTS"


def test_sign_off_is_human_and_pins_the_spec(factory, omnigent, github):
    cid = to_sign_off(factory, omnigent, github)
    with pytest.raises(FactoryError, match="human"):
        factory.sign_off(Actor("factory"), cid)
    factory.sign_off(OTHER, cid, "looks right")
    ch = factory.change(cid)
    assert (ch["stage"], ch["signed_off_by"], ch["spec_commit"], ch["spec_blob"]) == ("BUILD", OTHER.identity, "c1", BLOB)
    build = omnigent.sessions["s2"]
    assert build["create"]["repo_workspaces"] == [f"{REPO}#{ch['branch']}"]
    brief = omnigent.messages("s2")[0]
    assert "BUILD agent" in brief and "c1" in brief and OTHER.identity in brief
    assert [s["status"] for s in factory.sessions(cid)] == ["DONE", "ACTIVE"]


def test_sign_off_needs_the_spec_on_the_branch(factory, omnigent, github):
    cid = to_sign_off(factory, omnigent, github)
    github.heads.clear()
    with pytest.raises(FactoryError, match="not on branch"):
        factory.sign_off(HUMAN, cid)


def build_to_review(factory, omnigent, github, files=None, spec_blob=BLOB, ci="success"):
    cid = to_sign_off(factory, omnigent, github)
    factory.sign_off(HUMAN, cid)
    ch = factory.change(cid)
    github.open_pr(REPO, ch["branch"], 12, "h1", files or ["controller/x.py", f"specs/{cid}/requirements.md"],
                   ch["spec_path"], spec_blob, ci)
    factory.tick()
    return cid


def test_pr_moves_to_review_and_green_gate_is_posted(factory, omnigent, github):
    cid = build_to_review(factory, omnigent, github)
    ch = factory.change(cid)
    assert ch["stage"] == "REVIEW" and ch["prs"][0]["number"] == 12
    assert ch["gate"]["ok"], ch["gate"]
    assert github.statuses[-1][:3] == ("z8leo/software-factory", "h1", "success")


@pytest.mark.parametrize("files,spec_blob,ci,failing", [
    (["controller/x.py", ".github/workflows/ci.yml"], BLOB, "success", "scope [software-factory]"),
    (["controller/x.py", "specs/CH-OTHER/requirements.md"], BLOB, "success", "scope [software-factory]"),
    (["controller/x.py"], "blob-EDITED", "success", "spec unchanged since sign-off"),
    (["controller/x.py"], BLOB, "failure", "CI [software-factory]"),
])
def test_gate_blocks(factory, omnigent, github, files, spec_blob, ci, failing):
    cid = build_to_review(factory, omnigent, github, files, spec_blob, ci)
    gate = factory.change(cid)["gate"]
    assert not gate["ok"] and failing in [c["name"] for c in gate["checks"] if not c["ok"]]
    assert github.statuses[-1][2] == "failure"


def test_merge_then_ci_release_then_done(factory, omnigent, github):
    cid = build_to_review(factory, omnigent, github)
    ch = factory.change(cid)
    github.merge(REPO, ch["branch"], "m1")
    factory.tick()
    assert factory.change(cid)["stage"] == "RELEASE"
    github.runs["m1"] = [{"name": "release", "status": "in_progress", "run_number": 3, "html_url": "run3"}]
    factory.tick()
    assert factory.change(cid)["release_run_url"] == "run3" and factory.change(cid)["stage"] == "RELEASE"
    github.runs["m1"] = [{"name": "release", "status": "completed", "conclusion": "success", "run_number": 3,
                          "html_url": "run3"}]
    factory.tick()
    assert factory.change(cid)["stage"] == "DONE"
    stages = [e["to_stage"] for e in factory.events(cid) if e["kind"] == "stage"][::-1]
    assert stages == ["REQUIREMENTS", "SIGN_OFF", "BUILD", "REVIEW", "RELEASE", "DONE"]


def test_failed_release_blocks(factory, omnigent, github):
    cid = build_to_review(factory, omnigent, github)
    github.merge(REPO, factory.change(cid)["branch"], "m2")
    factory.tick()
    github.runs["m2"] = [{"name": "release", "status": "completed", "conclusion": "failure", "run_number": 1,
                          "html_url": "r"}]
    factory.tick()
    ch = factory.change(cid)
    assert ch["stage"] == "RELEASE" and "release workflow failure" in ch["blocked_reason"]


def test_build_feedback_goes_to_build_agent(factory, omnigent, github):
    cid = build_to_review(factory, omnigent, github)
    factory.send_message(HUMAN, cid, "Please rename the column to 'Cost'")
    assert omnigent.messages("s2")[-1].endswith("Please rename the column to 'Cost'")


def test_idle_build_without_pr_blocks_and_retry_restarts(factory, omnigent, github):
    cid = to_sign_off(factory, omnigent, github)
    factory.sign_off(HUMAN, cid)
    omnigent.sessions["s2"].update(status="idle", updated_at=time.time() - 3600)
    factory.tick()
    assert "without opening a PR" in factory.change(cid)["blocked_reason"]
    factory.retry(HUMAN, cid)
    ch = factory.change(cid)
    assert ch["blocked_reason"] is None and "s3" in omnigent.sessions
    assert [s["status"] for s in factory.sessions(cid) if s["role"] == "build"] == ["ABANDONED", "ACTIVE"]


def test_invisible_omnigent_project_is_skipped(factory, omnigent):
    omnigent.visible_projects = set()          # the agents' identity sees no project
    cid = start(factory)
    assert factory.change(cid)["stage"] == "REQUIREMENTS"
    assert omnigent.sessions["s1"]["create"]["project_id"] is None


def test_start_failures_retry_automatically_then_need_a_human(factory, omnigent):
    from controller.factory.omnigent import OmnigentError
    omnigent.fail_create = OmnigentError("503 busy")
    cid = start(factory)
    with factory.db.tx() as conn:   # pretend the failure was a while ago
        conn.execute(f"UPDATE {factory.t('agent_session')} SET updated_at = now() - interval '5 minutes'")
    omnigent.fail_create = None
    factory.tick()
    assert factory.change(cid)["stage"] == "REQUIREMENTS" and factory.change(cid)["blocked_reason"] is None
    omnigent.fail_create = OmnigentError("503 busy")
    cid2 = start(factory)
    for _ in range(3):
        with factory.db.tx() as conn:
            conn.execute(f"UPDATE {factory.t('agent_session')} SET updated_at = now() - interval '5 minutes'")
        factory.tick()
    assert len([s for s in factory.sessions(cid2) if s["status"] == "FAILED"]) == 3   # gives up after 3
    assert factory.change(cid2)["stage"] == "INTENT" and "could not start" in factory.change(cid2)["blocked_reason"]


def test_agent_start_failure_is_retried_by_the_loop(factory, omnigent):
    from controller.factory.omnigent import OmnigentError
    omnigent.fail_create = OmnigentError("503")
    cid = start(factory)
    ch = factory.change(cid)
    assert ch["stage"] == "INTENT" and "could not start" in ch["blocked_reason"] and ch["pending_message"]
    omnigent.fail_create = None
    factory.retry(HUMAN, cid)
    assert factory.change(cid)["stage"] == "REQUIREMENTS"
    assert "<intent>" in omnigent.messages("s1")[0]


def test_multi_repo_build_and_review(factory, omnigent, github):
    factory.add_repo(HUMAN, "software-factory", "https://github.com/z8leo/factory-infra", "develop")
    cid = to_sign_off(factory, omnigent, github)
    factory.sign_off(HUMAN, cid)
    ch = factory.change(cid)
    assert omnigent.sessions["s2"]["create"]["repo_workspaces"] == [
        f"{REPO}#{ch['branch']}", "https://github.com/z8leo/factory-infra#develop"]
    github.open_pr(REPO, ch["branch"], 1, "h1", ["a.py"], ch["spec_path"], BLOB)
    github.open_pr("https://github.com/z8leo/factory-infra", ch["branch"], 2, "i1", ["infra.tf"])
    factory.tick()
    ch = factory.change(cid)
    assert ch["stage"] == "REVIEW" and {p["repo"] for p in ch["prs"]} == {"software-factory", "factory-infra"}
    github.merge(REPO, ch["branch"], "m1")
    factory.tick()
    assert factory.change(cid)["stage"] == "REVIEW"   # waits for every repo
    github.merge("https://github.com/z8leo/factory-infra", ch["branch"], "m2")
    factory.tick()
    assert factory.change(cid)["stage"] == "RELEASE"


def test_cancel_and_lock(factory, omnigent):
    cid = start(factory)
    factory.cancel(HUMAN, cid)
    assert factory.change(cid)["stage"] == "CANCELLED"
    with factory.db.pool.connection() as other:
        other.execute("SELECT pg_advisory_lock(74746567)")
        assert "skipped" in factory.tick()
        other.execute("SELECT pg_advisory_unlock(74746567)")


def test_projects(factory):
    with pytest.raises(FactoryError, match="at least one"):
        repo = factory.project("software-factory")["repos"][0]
        factory.remove_repo(HUMAN, "software-factory", repo["id"])
    factory.create_project(HUMAN, "shop", "Shop", "https://github.com/acme/shop")
    assert factory.project("shop")["repos"][0]["name"] == "shop"
    with pytest.raises(FactoryError):
        factory.create_project(HUMAN, "shop", "dup", "https://github.com/acme/shop")
    factory.select_project(HUMAN.identity, "shop")
    assert factory.selected_project(HUMAN.identity) == "shop"
