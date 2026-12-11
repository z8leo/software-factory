from __future__ import annotations

from controller.factory.requirements import RequirementIn

from .conftest import HUMAN


def req(rid: str = "REQ-FAC-900", tier: str = "medium", verification=("unit_test",), title: str = "A test requirement",
        acs=("WHEN x happens THE SYSTEM SHALL do y.",)) -> RequirementIn:
    return RequirementIn(
        id=rid, title=title, risk_tier=tier, source="test",
        acceptance_criteria=[{"id": f"AC{i}", "text": t} for i, t in enumerate(acs, 1)],
        required_verification=list(verification),
    )


def approved_req(factory, rid="REQ-FAC-900", tier="medium", verification=("unit_test",)) -> str:
    factory.save_requirement(HUMAN, req(rid, tier, verification), "software-factory")
    factory.approve_requirement(HUMAN, rid, 1)
    return rid


def compiled_wo(factory, rid="REQ-FAC-900", tier="medium", verification=("unit_test",), title="Add a feature") -> str:
    approved_req(factory, rid, tier, verification)
    wi = factory.create_work_item(HUMAN, "software-factory", title, "details", req_ids=[rid])
    wo = factory.create_work_order(HUMAN, wi)
    factory.approve_spec(HUMAN, wo)
    return wo
