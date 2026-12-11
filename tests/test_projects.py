"""REQ-FAC-110: projects with one or more Git repositories."""

import uuid

import pytest

from controller.factory import migrations
from controller.factory.config import Settings
from controller.factory.db import Database
from controller.factory.service import Factory, FactoryError

from .conftest import AGENT, HUMAN
from .helpers import approved_req
from .test_compiler import run_policies, write

APP = "https://github.com/acme/billing-app"
PIPES = "https://github.com/acme/billing-pipelines"


def two_repo_project(factory, git_cred=None):
    factory.create_project(HUMAN, "billing", "BILL", "Billing", APP, "main", git_cred, omnigent_project_id="omni-bill")
    factory.add_repo(HUMAN, "billing", PIPES, "develop")
    return factory.project("billing")


@pytest.mark.req("REQ-FAC-110")
def test_create_project_requires_key_name_and_repo(factory):
    p = two_repo_project(factory)
    assert (p["key"], p["name"]) == ("BILL", "Billing")
    assert [(r["name"], r["default_branch"]) for r in p["repos"]] == [("billing-app", "main"),
                                                                      ("billing-pipelines", "develop")]
    with pytest.raises(FactoryError, match="already used"):
        factory.create_project(HUMAN, "billing2", "BILL", "Dup key", APP)
    with pytest.raises(FactoryError, match="at least one"):
        factory.create_project(HUMAN, "empty", "EMPTY", "No repo", "")
    with pytest.raises(FactoryError, match="key"):
        factory.create_project(HUMAN, "badkey", "bad key", "x", APP)
    with pytest.raises(FactoryError, match="human"):
        factory.create_project(AGENT, "agentproj", "AGT", "x", APP)


@pytest.mark.req("REQ-FAC-110")
def test_repo_changes_are_events_and_last_repo_cannot_be_removed(factory):
    p = two_repo_project(factory)
    app_repo, pipes = p["repos"]
    factory.update_repo(HUMAN, "billing", pipes["id"], "main", 42)
    factory.remove_repo(HUMAN, "billing", pipes["id"])
    with pytest.raises(FactoryError, match="at least one repository"):
        factory.remove_repo(HUMAN, "billing", app_repo["id"])
    kinds = [e["kind"] for e in factory.events("project", "billing")][::-1]
    assert kinds == ["created", "repo_added", "repo_added", "repo_updated", "repo_removed"]
    with pytest.raises(FactoryError, match="already has"):
        factory.add_repo(HUMAN, "billing", APP)


@pytest.mark.req("REQ-FAC-110")
def test_migration_converts_products_to_projects(pg_url):
    schema = f"mig_{uuid.uuid4().hex[:8]}"
    s = Settings(pg_url=pg_url, db_schema=schema, seed_on_start=False)
    db = Database(s)
    try:
        first, rest = migrations.migration_files()[0], migrations.migration_files()[1:]
        with db.pool.connection() as conn:
            conn.execute(f"CREATE SCHEMA {schema}")
            conn.execute(f"CREATE TABLE {schema}.schema_migration (name text PRIMARY KEY, applied_at timestamptz "
                         "NOT NULL DEFAULT now())")
            conn.execute(first.read_text().replace("{schema}", schema))
            conn.execute(f"INSERT INTO {schema}.schema_migration (name) VALUES (%s)", (first.name,))
            conn.execute(f"INSERT INTO {schema}.product (id, name, repo_url, default_branch, git_credential_id, "
                         "created_by) VALUES ('legacy', 'Legacy', 'https://github.com/acme/legacy.git', 'trunk', 7, 'x')")
            conn.execute(f"INSERT INTO {schema}.requirement (id, version, product_id, title, risk_tier, "
                         "acceptance_criteria, required_verification, source, author) VALUES ('REQ-LEG-001', 1, "
                         "'legacy', 'Legacy thing', 'small', '[]', '[\"unit_test\"]', 's', 'x')")
            conn.execute(f"INSERT INTO {schema}.event (subject_type, subject_id, kind, actor) "
                         "VALUES ('requirement', 'REQ-LEG-001', 'created', 'x')")
            conn.commit()
            assert migrations.apply(conn, schema) == [p.name for p in rest]
        f = Factory(s, db)
        p = f.project("legacy")
        assert p["key"] == "LEG"
        assert [(r["name"], r["default_branch"], r["git_credential_id"]) for r in p["repos"]] == [("legacy", "trunk", 7)]
        assert f.requirements("legacy")[0]["id"] == "REQ-LEG-001"
        assert f.events(project_id="legacy")[0]["subject_id"] == "REQ-LEG-001"
    finally:
        with db.pool.connection() as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")
            conn.commit()
        db.close()


@pytest.mark.req("REQ-FAC-110")
def test_work_order_targets_repos_and_policies_cover_each(factory):
    two_repo_project(factory)
    approved_req(factory, "REQ-BILL-001", tier="medium")
    wi = factory.create_work_item(HUMAN, "billing", "CSV export page", req_ids=["REQ-BILL-001"])
    wo_all = factory.work_order(factory.create_work_order(HUMAN, wi))
    assert wo_all["repos"] == ["billing-app", "billing-pipelines"]
    assert [r["name"] for r in wo_all["spec"]["repositories"]] == ["billing-app", "billing-pipelines"]
    pols = wo_all["policies"]
    assert run_policies(pols, write("/w/billing-pipelines/AGENTS.md")) == "DENY"
    assert run_policies(pols, write("/w/billing-app/.github/workflows/x.yml")) == "DENY"
    assert run_policies(pols, write("/w/billing-pipelines/jobs/etl.py")) == "ALLOW"
    one = factory.work_order(factory.create_work_order(HUMAN, wi, repos=["billing-pipelines"]))
    assert one["repos"] == ["billing-pipelines"] and one["spec"]["base_branch"] == "develop"
    with pytest.raises(FactoryError, match="unknown repositories"):
        factory.create_work_order(HUMAN, wi, repos=["nope"])


@pytest.mark.req("REQ-FAC-110")
def test_multi_repo_dispatch_prs_and_gate(factory, omnigent, github):
    two_repo_project(factory, git_cred=99)
    approved_req(factory, "REQ-BILL-001", tier="medium")
    wi = factory.create_work_item(HUMAN, "billing", "CSV export page", req_ids=["REQ-BILL-001"])
    wo_id = factory.create_work_order(HUMAN, wi)
    factory.approve_spec(HUMAN, wo_id)
    factory.dispatch(HUMAN, wo_id, omnigent)
    create = omnigent.sessions["sess1"]["create"]
    assert create["repo_workspaces"] == [f"{APP}#main", f"{PIPES}#develop"]
    assert create["project_id"] == "omni-bill" and create["git_credential_id"] == 99   # AC7
    branch = f"wo/{wo_id}"
    github.open_pr(branch, 1, "a1", repo="acme/billing-app")
    assert factory.monitor(wo_id, omnigent)["status"] == "BLOCKED_EVIDENCE"
    g = factory.gate(wo_id)
    assert "output: pr [billing-pipelines]" in g.missing and "output: pr [billing-app]" in g.satisfied
    github.open_pr(branch, 2, "p1", repo="acme/billing-pipelines")
    factory.monitor(wo_id, omnigent)
    wo = factory.work_order(wo_id)
    assert {p["repo"]: p["number"] for p in wo["prs"]} == {"billing-app": 1, "billing-pipelines": 2}
    from controller.factory.service import Actor
    factory.record_evidence(Actor("ci"), wo_id, [{"requirement_ref": "REQ-BILL-001@v1", "type": "unit_test",
                                                 "result": "pass", "commit_sha": "p1", "repo": "billing-pipelines"}])
    assert factory.work_order(wo_id)["status"] == "VERIFIED", factory.gate(wo_id).missing
    # a failing test in the other repository blocks the requirement again
    factory.record_evidence(Actor("ci"), wo_id, [{"requirement_ref": "REQ-BILL-001@v1", "type": "unit_test",
                                                 "result": "fail", "commit_sha": "a1", "repo": "billing-app"}])
    assert factory.work_order(wo_id)["status"] == "BLOCKED_EVIDENCE"
    with pytest.raises(FactoryError, match="not a target repository"):
        factory.record_evidence(Actor("ci"), wo_id, [{"type": "unit_tests", "result": "pass", "repo": "other"}])
    # merged only when every repository's PR is merged
    github.prs[f"acme/billing-app:{branch}"]["merged_at"] = "x"
    factory.monitor(wo_id, omnigent)
    assert factory.work_order(wo_id)["status"] != "MERGED"
    github.prs[f"acme/billing-pipelines:{branch}"]["merged_at"] = "x"
    assert factory.monitor(wo_id, omnigent)["status"] == "MERGED"
