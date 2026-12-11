import pytest

from controller.factory.risk import classify

from .conftest import HUMAN, OTHER_HUMAN
from .helpers import approved_req


@pytest.mark.req("REQ-FAC-010")
def test_work_item_ids_and_intake_event(factory):
    a = factory.create_work_item(HUMAN, "software-factory", "Fix typo in README")
    b = factory.create_work_item(HUMAN, "software-factory", "Another doc fix")
    year = a.split("-")[1]
    assert a == f"WI-{year}-0001" and b == f"WI-{year}-0002"
    wi = factory.work_item(a)
    assert wi["status"] == "OPEN" and wi["created_by"] == HUMAN.identity
    ev = factory.events("work_item", a)
    assert ev[0]["kind"] == "intake" and ev[0]["actor"] == HUMAN.identity


@pytest.mark.req("REQ-FAC-010")
def test_duplicate_source_ref_is_not_duplicated(factory):
    a = factory.create_work_item(HUMAN, "software-factory", "Doc fix", source="github", source_ref="https://x/1")
    b = factory.create_work_item(HUMAN, "software-factory", "Doc fix", source="github", source_ref="https://x/1")
    assert a == b


@pytest.mark.req("REQ-FAC-011")
@pytest.mark.parametrize("title,labels,tier", [
    ("Fix typo in README", [], "small"),
    ("Bump httpx dependency", [], "small"),
    ("Add GitHub webhook intake", [], "medium"),
    ("Change OAuth token handling", [], "large"),
    ("Schema migration for work orders", [], "large"),
    ("Document the legacy billing system", [], "legacy"),
    ("Anything", ["risk:large"], "large"),
])
def test_rules(title, labels, tier):
    r = classify(title, "", labels)
    assert r.tier == tier and r.reasons[0].startswith("risk-rules/")


@pytest.mark.req("REQ-FAC-011")
def test_linked_requirement_floor_and_override(factory):
    approved_req(factory, "REQ-FAC-901", tier="large")
    wi = factory.create_work_item(HUMAN, "software-factory", "Fix typo", req_ids=["REQ-FAC-901"])
    assert factory.work_item(wi)["risk_tier"] == "large"
    factory.override_risk(OTHER_HUMAN, wi, "medium", "only touches the UI")
    assert factory.work_item(wi)["risk_tier"] == "medium"
    ev = factory.events("work_item", wi)[0]
    assert ev["kind"] == "risk_override" and ev["actor"] == OTHER_HUMAN.identity
