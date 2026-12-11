import pytest

from controller.factory.requirements import RequirementIn, lint, parse_ref, parse_seed
from controller.factory.service import ARCHIVED_V1_REQUIREMENTS as SEED_V1
from controller.factory.service import SEED_PATH, FactoryError

from .conftest import AGENT, HUMAN
from .helpers import req


@pytest.mark.req("REQ-FAC-001")
def test_create_is_draft_v1_with_author(factory):
    rid, v = factory.save_requirement(HUMAN, req(), "software-factory")
    row = factory.requirement_versions(rid)[0]
    assert (v, row["status"], row["author"]) == (1, "DRAFT", HUMAN.identity)


@pytest.mark.req("REQ-FAC-001")
def test_edit_draft_in_place_and_approved_creates_new_version(factory):
    factory.save_requirement(HUMAN, req(title="first title"), "software-factory")
    factory.save_requirement(HUMAN, req(title="second title"), "software-factory")
    versions = factory.requirement_versions("REQ-FAC-900")
    assert [(v["version"], v["title"]) for v in versions] == [(1, "second title")]
    factory.approve_requirement(HUMAN, "REQ-FAC-900", 1)
    _, v = factory.save_requirement(HUMAN, req(title="third title"), "software-factory")
    versions = factory.requirement_versions("REQ-FAC-900")
    assert v == 2
    assert [(r["version"], r["status"], r["title"]) for r in versions] == [
        (2, "DRAFT", "third title"), (1, "APPROVED", "second title")]


@pytest.mark.req("REQ-FAC-001")
def test_approving_new_version_supersedes_old(factory):
    factory.save_requirement(HUMAN, req(), "software-factory")
    factory.approve_requirement(HUMAN, "REQ-FAC-900", 1)
    factory.save_requirement(HUMAN, req(title="changed title"), "software-factory")
    factory.approve_requirement(HUMAN, "REQ-FAC-900", 2)
    assert {r["version"]: r["status"] for r in factory.requirement_versions("REQ-FAC-900")} == {
        1: "SUPERSEDED", 2: "APPROVED"}


@pytest.mark.req("REQ-FAC-001")
def test_ears_lint():
    good = req(acs=("WHEN a user saves THE SYSTEM SHALL store it.", "IF x THEN THE SYSTEM SHALL reject it.",
                    "THE SYSTEM SHALL log everything."))
    assert lint(good) == []
    bad = req(acs=("The app should probably store things.",))
    assert lint(bad) and "AC1" in lint(bad)[0]


@pytest.mark.req("REQ-FAC-002")
def test_approval_recorded_and_agents_cannot_approve(factory):
    factory.save_requirement(HUMAN, req(), "software-factory")
    with pytest.raises(FactoryError, match="agent identity"):
        factory.approve_requirement(AGENT, "REQ-FAC-900", 1)
    factory.approve_requirement(HUMAN, "REQ-FAC-900", 1, "lgtm")
    row = factory.requirement_versions("REQ-FAC-900")[0]
    assert (row["status"], row["approved_by"]) == ("APPROVED", HUMAN.identity)
    trace = factory.traceability("REQ-FAC-900")
    assert [(a["approver"], a["subject_version"], a["decision"]) for a in trace["approvals"]] == [
        (HUMAN.identity, 1, "approved")]


@pytest.mark.req("REQ-FAC-002")
def test_unapproved_requirement_cannot_be_pinned(factory):
    factory.save_requirement(HUMAN, req(), "software-factory")
    wi = factory.create_work_item(HUMAN, "software-factory", "Feature", req_ids=["REQ-FAC-900"])
    with pytest.raises(FactoryError, match="no APPROVED version"):
        factory.create_work_order(HUMAN, wi)


@pytest.mark.req("REQ-FAC-003")
def test_seed_file_is_valid_and_imported_once(factory):
    assert parse_seed(SEED_PATH.read_text())[0] == "software-factory"   # live seed (may be empty)
    _, reqs = parse_seed(SEED_V1.read_text())
    assert len(reqs) >= 20 and all(r.id.startswith("REQ-FAC-") for r in reqs)
    assert all(not lint(r) for r in reqs), [(r.id, lint(r)) for r in reqs if lint(r)]
    with factory.db.tx() as conn:
        first = factory._seed(conn, SEED_V1)
    assert len(first) == len(reqs)
    factory.save_requirement(HUMAN, RequirementIn.model_validate(
        {**reqs[0].model_dump(), "title": "edited by a human"}), "software-factory")
    with factory.db.tx() as conn:
        assert factory._seed(conn, SEED_V1) == []
    assert factory.requirement_versions(reqs[0].id)[0]["title"] == "edited by a human"
    assert {r["status"] for r in factory.requirements()} == {"DRAFT"}


@pytest.mark.req("REQ-FAC-003")
def test_export_roundtrip(factory):
    factory.save_requirement(HUMAN, req(), "software-factory")
    product, reqs = parse_seed(factory.export_requirements("software-factory"))
    assert product == "software-factory" and reqs[0].id == "REQ-FAC-900"


def test_parse_ref():
    assert parse_ref("REQ-FAC-020@v3") == ("REQ-FAC-020", 3)
    with pytest.raises(ValueError):
        parse_ref("REQ-FAC-020")
