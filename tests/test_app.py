"""HTTP surface: pages render, forms drive the flow, identity comes from the Apps proxy headers."""

import importlib
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient

H = {"X-Forwarded-Email": "alice@example.com"}


@pytest.fixture(scope="module")
def client(pg_url):
    schema = f"app_{uuid.uuid4().hex[:8]}"
    os.environ.update(FACTORY_PG_URL=pg_url, FACTORY_DB_SCHEMA=schema, FACTORY_SEED_ON_START="true",
                      FACTORY_SEED_PATH=str(__import__("controller.factory.service", fromlist=["x"]).ARCHIVED_V1_REQUIREMENTS),
                      DATABRICKS_HOST="https://example.cloud.databricks.com",
                      FACTORY_AGENT_IDENTITIES="builder@agents")
    import controller.app as app_mod
    importlib.reload(app_mod)
    with TestClient(app_mod.app) as c:
        c.app_module = app_mod
        yield c


@pytest.mark.req("REQ-FAC-095")
@pytest.mark.req("REQ-FAC-003")
def test_pages_render_and_seed_loaded(client):
    assert client.get("/api/health").json()["ok"] is True
    for path in ["/", "/requirements", "/requirements?status=DRAFT", "/requirements/new", "/requirements/import",
                 "/work-items", "/work-orders", "/events", "/settings", "/requirements/REQ-FAC-020"]:
        r = client.get(path, headers=H)
        assert r.status_code == 200, (path, r.text[:500])
    home = client.get("/", headers=H).text
    assert "Requirements awaiting human approval" in home and "REQ-FAC-001" in home
    assert "REQ-FAC-020" in client.get("/requirements/export.yaml").text


@pytest.mark.req("REQ-FAC-090")
def test_identity_from_proxy_headers(client):
    assert client.get("/api/whoami", headers=H).json()["identity"] == "alice@example.com"


@pytest.mark.req("REQ-FAC-095")
@pytest.mark.req("REQ-FAC-071")
def test_ui_flow_requirement_to_compiled_work_order(client):
    r = client.post("/requirements", headers=H, data={
        "id": "REQ-FAC-950", "title": "Show build cost per work order", "risk_tier": "medium",
        "source": "test", "acceptance_criteria": "WHEN a work order finishes THE SYSTEM SHALL show its cost.",
        "required_verification": ["unit_test"], "product_id": "software-factory"}, follow_redirects=False)
    assert r.status_code == 303 and "REQ-FAC-950" in r.headers["location"]
    client.post("/requirements/REQ-FAC-950/approve", headers=H, data={"version": "1"})
    r = client.post("/work-items", headers=H, data={"title": "Cost per work order", "description": "show it",
                                                    "req_ids": ["REQ-FAC-950"], "product_id": "software-factory"},
                    follow_redirects=False)
    wi = r.headers["location"].split("/")[-1].split("?")[0]
    r = client.post(f"/work-items/{wi}/work-order", headers=H, follow_redirects=False)
    wo = re.search(r"WO-\d{4}-\d{4}", r.headers["location"]).group(0)
    client.post(f"/work-orders/{wo}/approve-spec", headers=H, data={"comment": "ok"})
    page = client.get(f"/work-orders/{wo}", headers=H).text
    assert "COMPILED" in page and "factory_deny_paths" in page and "Dispatch to Omnigent sandbox" in page
    api = client.get(f"/api/work-orders/{wo}").json()
    assert api["work_order"]["status"] == "COMPILED" and api["gate"]["evidence_ok"] is False
    trace = client.get("/requirements/REQ-FAC-950", headers=H).text
    assert wo in trace


def test_rule_violations_are_shown_not_500(client):
    r = client.post("/requirements/REQ-FAC-001/approve", headers={"X-Forwarded-Email": "builder@agents"},
                    data={"version": "1"}, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"] and "agent" in r.headers["location"]
    r = client.post("/api/work-orders/WO-1999-0001/evidence", json={"items": []})
    assert r.status_code == 409 and "unknown work order" in r.json()["error"]


@pytest.mark.req("REQ-FAC-095")
def test_stylesheet_is_relative_and_served(client):
    html = client.get("/", headers=H).text
    assert 'href="/static/style.css' in html  # absolute http:// URLs are blocked behind the HTTPS proxy
    css = client.get("/static/style.css")
    assert css.status_code == 200 and "--accent" in css.text


@pytest.mark.req("REQ-FAC-111")
@pytest.mark.req("REQ-FAC-110")
def test_project_switcher_scopes_and_remembers(client):
    B = {"X-Forwarded-Email": "bob@example.com"}
    r = client.post("/projects", headers=B, data={"id": "shop", "key": "SHOP", "name": "Shop",
                                                  "repo_url": "https://github.com/acme/shop"}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"]
    home = client.get("/", headers=B).text
    assert 'name="project"' in home and "All projects" in home and "SHOP · Shop" in home        # AC1
    assert '<option value="shop" selected>' in home                                             # switched
    # AC4 next id uses the project key; AC3 forms default to the selected project
    form = client.get("/requirements/new", headers=B).text
    assert 'value="REQ-SHOP-001"' in form and '<option value="shop" selected>' in form
    client.post("/requirements", headers=B, data={
        "id": "REQ-SHOP-001", "title": "Basket survives reload", "risk_tier": "small", "source": "t",
        "acceptance_criteria": "WHEN a user reloads THE SYSTEM SHALL keep the basket.",
        "required_verification": ["unit_test"], "project_id": "shop"})
    # AC2 scoped lists; remembered per user (new request, same identity)
    reqs = client.get("/requirements", headers=B).text
    assert "REQ-SHOP-001" in reqs and "REQ-FAC-001" not in reqs
    assert "REQ-FAC-001" not in client.get("/", headers=B).text
    client.get("/projects/select?project=&next=/", headers=B)
    assert "REQ-FAC-001" in client.get("/requirements", headers=B).text                         # all projects
    client.get("/projects/select?project=shop&next=/", headers=B)
    # AC5 opening an item of another project switches the selection
    client.get("/requirements/REQ-FAC-001", headers=B)
    assert '<option value="software-factory" selected>' in client.get("/", headers=B).text
    # other users keep their own selection
    assert '<option value="" selected>' in client.get("/", headers=H).text


@pytest.mark.req("REQ-FAC-110")
def test_settings_manage_repos(client):
    B = {"X-Forwarded-Email": "bob@example.com"}
    client.post("/projects/shop/repos", headers=B, data={"repo_url": "https://github.com/acme/shop-infra"})
    page = client.get("/settings", headers=B).text
    assert "shop-infra" in page
    f = client.app_module.factory()
    repo = next(r for r in f.project("shop")["repos"] if r["name"] == "shop-infra")
    client.post(f"/projects/shop/repos/{repo['id']}", headers=B, data={"action": "remove"})
    last = f.project("shop")["repos"][0]
    r = client.post(f"/projects/shop/repos/{last['id']}", headers=B, data={"action": "remove"},
                    follow_redirects=False)
    assert "error=" in r.headers["location"] and len(f.project("shop")["repos"]) == 1


@pytest.mark.req("REQ-FAC-100")
@pytest.mark.req("REQ-FAC-012")
def test_mcp_and_webhook_endpoints(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert {t["name"] for t in r.json()["result"]["tools"]} == {"get_work_order", "get_requirement"}
    assert client.post("/api/webhooks/github", content=b"{}", headers={"x-github-event": "issues"}).status_code == 401
    assert client.get("/metrics", headers=H).status_code == 200


def test_overview_page(client):
    r = client.get("/overview")
    assert r.status_code == 200 and "Work-order lifecycle" in r.text and "Guardrails in depth" in r.text
    assert 'href="/overview"' in client.get("/", headers=H).text
