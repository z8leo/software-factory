"""HTTP surface: board, intent box, chat relay, sign-off, settings, project switcher."""

import importlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from .conftest import REPO, FakeGitHub, FakeOmnigent

H = {"X-Forwarded-Email": "alice@example.com"}


@pytest.fixture(scope="module")
def client(pg_url):
    os.environ.update(FACTORY_PG_URL=pg_url, FACTORY_DB_SCHEMA=f"app_{uuid.uuid4().hex[:8]}",
                      DATABRICKS_HOST="https://example.cloud.databricks.com")
    import controller.app as app_mod
    importlib.reload(app_mod)
    with TestClient(app_mod.app) as c:
        f = app_mod.factory()
        f.omnigent, f.github = FakeOmnigent(), FakeGitHub()
        c.f = f
        yield c


def test_board_renders_with_columns_and_intent_box(client):
    html = client.get("/", headers=H).text
    for col in ["Intent", "Requirements", "Sign-off", "Build", "Review", "Release", "Done"]:
        assert f"<h3>{col} " in html
    assert 'name="intent"' in html and "How it works" in html
    for path in ["/settings", "/events", "/overview", "/api/health"]:
        assert client.get(path, headers=H).status_code == 200


def test_intent_chat_signoff_over_http(client):
    r = client.post("/changes", headers=H, data={"intent": "Add a dark mode to the board", "project_id": "software-factory"},
                    follow_redirects=False)
    cid = r.headers["location"].split("/")[2].split("?")[0]
    page = client.get(f"/changes/{cid}", headers=H).text
    assert "Conversation" in page and "with the requirements agent" in page
    om, gh, f = client.f.omnigent, client.f.github, client.f
    sid = f.sessions(cid)[0]["omnigent_session_id"]
    om.reply(sid, "Should dark mode follow the OS setting?")
    client.post(f"/changes/{cid}/messages", headers={**H, "accept": "application/json"}, data={"text": "Yes"})
    chat = client.get(f"/changes/{cid}/chat.json").json()
    assert [m["who"] for m in chat["messages"]] == ["human", "agent", "human"]
    ch = f.change(cid)
    gh.push_spec(REPO, ch["branch"], ch["spec_path"], "# Dark mode\n- **R1** …", "c9", "b9")
    om.reply(sid, "SPEC READY")
    client.post("/tick", headers=H)
    assert "Sign off spec" in client.get(f"/changes/{cid}", headers=H).text
    client.post(f"/changes/{cid}/signoff", headers=H, data={"comment": "ok"})
    assert f.change(cid)["stage"] == "BUILD" and f.change(cid)["signed_off_by"] == "alice@example.com"
    assert cid in client.get("/", headers=H).text


def test_project_settings_and_switcher(client):
    B = {"X-Forwarded-Email": "bob@example.com"}
    client.post("/projects", headers=B, data={"id": "shop", "name": "Shop", "repo_url": "https://github.com/acme/shop"})
    client.post("/projects/shop/repos", headers=B, data={"repo_url": "https://github.com/acme/shop-infra"})
    assert "shop-infra" in client.get("/settings", headers=B).text
    assert '<option value="shop" selected>' in client.get("/", headers=B).text      # switched on create
    client.get("/projects/select?project=&next=/", headers=B)
    assert '<option value="" selected>' in client.get("/", headers=B).text
    r = client.post("/changes", headers={**H}, data={"intent": "x"}, follow_redirects=False)
    assert "error=" in r.headers["location"]   # too short to be an intent
