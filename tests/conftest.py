"""Test fixtures: an embedded Postgres (pgserver) per test session, a fresh schema per test,
and fakes for Omnigent and GitHub so tests never touch the network."""

from __future__ import annotations

import itertools
import tempfile
import time
import uuid

import pytest

from controller.factory.config import Settings
from controller.factory.db import Database
from controller.factory.service import Actor, Factory

HUMAN = Actor("alice@example.com")
OTHER_HUMAN = Actor("bob@example.com")
AGENT = Actor("builder-agent@example.com")


@pytest.fixture(scope="session")
def pg_url():
    import pgserver

    srv = pgserver.get_server(tempfile.mkdtemp(prefix="factory-pg-"), cleanup_mode="stop")
    yield srv.get_uri()
    srv.cleanup()


class FakeOmnigent:
    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.policies: dict[str, list[dict]] = {}
        self.messages: dict[str, list[str]] = {}
        self.prs: dict[str, list[dict]] = {}
        self.calls: list[str] = []
        self.fail_create: Exception | None = None
        self._ids = itertools.count(1)

    def create_session(self, **kw) -> dict:
        self.calls.append("create")
        if self.fail_create:
            raise self.fail_create
        sid = f"sess{next(self._ids)}"
        self.sessions[sid] = {"id": sid, "status": "idle", "updated_at": time.time(), "agent_id": kw["agent_id"],
                              "agent_name": "claude-native-ui", "harness": "claude-native", "create": kw}
        return self.sessions[sid]

    def add_policy(self, session_id, policy):
        self.calls.append(f"policy:{policy['name']}")
        assert not self.messages.get(session_id), "policies must be attached before the first message"
        self.policies.setdefault(session_id, []).append(policy)
        return {"id": policy["name"]}

    def send_message(self, session_id, text):
        self.calls.append("message")
        self.messages.setdefault(session_id, []).append(text)
        return {"queued": True}

    def get_session(self, session_id):
        return self.sessions[session_id]

    def finish(self, session_id, text, status="idle", cost=None):
        """Simulate a session ending its turn with an assistant message."""
        self.sessions[session_id].update(status=status, items=[
            {"type": "message", "data": {"role": "assistant", "content": [{"type": "output_text", "text": text}]}}])
        if cost is not None:
            self.sessions[session_id]["total_cost_usd"] = cost

    def pull_requests(self, session_id):
        return self.prs.get(session_id, [])


class FakeGitHub:
    def __init__(self) -> None:
        self.prs: dict[str, dict] = {}       # branch (or "repo:branch") → PR
        self.issues: dict[str, list[dict]] = {}  # repo url → issues
        self.files: dict[int, list[str]] = {}
        self.checks: dict[str, list[dict]] = {}

    def open_pr(self, branch: str, number: int, sha: str, body: str = "## Verification report\nall green",
                files: list[str] | None = None, repo: str = "z8leo/software-factory") -> dict:
        pr = {"html_url": f"https://github.com/{repo}/pull/{number}", "number": number, "repo": repo,
              "state": "open", "draft": False, "merged_at": None, "body": body, "head": {"sha": sha, "ref": branch}}
        self.prs[f"{repo}:{branch}"] = pr
        self.files[number] = files or ["controller/factory/x.py", "tests/test_x.py"]
        self.checks[sha] = [{"name": "tests", "status": "completed", "conclusion": "success"}]
        return pr

    @staticmethod
    def _slug(repo_url):
        return "/".join(repo_url.rstrip("/").removesuffix(".git").split("/")[-2:])

    def find_pr(self, repo_url, branch):
        return self.prs.get(f"{self._slug(repo_url)}:{branch}")

    def get_pr(self, repo_url, number):
        return next((p for p in self.prs.values() if p["number"] == number and p["repo"] == self._slug(repo_url)),
                    None)

    def list_issues(self, repo_url, label):
        return [i for i in self.issues.get(repo_url, []) if label in [lb["name"] for lb in i.get("labels", [])]]

    def pr_files(self, repo_url, number):
        return self.files.get(number, [])

    def check_runs(self, repo_url, sha):
        return self.checks.get(sha, [])


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def omnigent():
    return FakeOmnigent()


@pytest.fixture
def factory(pg_url, github):
    schema = f"t_{uuid.uuid4().hex[:10]}"
    s = Settings(pg_url=pg_url, db_schema=schema, agent_identities=[AGENT.identity], seed_on_start=False,
                 databricks_host="https://example.cloud.databricks.com")
    db = Database(s)
    f = Factory(s, db, github=github)
    f.bootstrap()
    yield f
    with db.pool.connection() as conn:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")
        conn.commit()
    db.close()


@pytest.fixture(autouse=True)
def _req_property(request, record_property):
    """Expose @pytest.mark.req ids in the JUnit report for scripts/post_evidence.py."""
    for m in request.node.iter_markers("req"):
        record_property("req", m.args[0])
