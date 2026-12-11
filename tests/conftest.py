"""Fixtures: embedded Postgres (pgserver), a fresh schema per test, fakes for Omnigent and GitHub."""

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
OTHER = Actor("bob@example.com")
REPO = "https://github.com/z8leo/software-factory"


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
        self.calls: list[str] = []
        self.fail_create: Exception | None = None
        self.visible_projects: set | None = None     # None = every project id is accepted
        self._ids = itertools.count(1)

    def create_session(self, **kw) -> dict:
        self.calls.append("create")
        if self.fail_create:
            raise self.fail_create
        if self.visible_projects is not None and kw.get("project_id") and kw["project_id"] not in self.visible_projects:
            from controller.factory.omnigent import OmnigentError
            raise OmnigentError("Omnigent POST /v1/sessions → 404: Project not found")
        sid = f"s{next(self._ids)}"
        self.sessions[sid] = {"id": sid, "status": "running", "updated_at": time.time(), "items": [],
                              "create": kw, "total_cost_usd": 0.0}
        return {"id": sid}

    def add_policy(self, session_id, policy):
        assert not self.sessions[session_id]["items"], "policies must be attached before the first message"
        self.calls.append(f"policy:{policy['name']}")
        self.policies.setdefault(session_id, []).append(policy)
        return {}

    def send_message(self, session_id, text):
        self.calls.append(f"message:{session_id}")
        self._item(session_id, "user", text)
        self.sessions[session_id]["status"] = "running"
        return {"queued": True}

    def reply(self, session_id, text, status="idle", cost=None):
        """The agent answers and goes idle."""
        self._item(session_id, "assistant", text)
        self.sessions[session_id].update(status=status, updated_at=time.time())
        if cost is not None:
            self.sessions[session_id]["total_cost_usd"] = cost

    def _item(self, sid, role, text):
        kind = "input_text" if role == "user" else "output_text"
        self.sessions[sid]["items"].append({"type": "message", "id": str(len(self.sessions[sid]["items"])),
                                            "data": {"role": role, "content": [{"type": kind, "text": text}]}})

    def get_session(self, session_id):
        return self.sessions[session_id]

    def pull_requests(self, session_id):
        return []

    def messages(self, sid):
        return [i["data"]["content"][0]["text"] for i in self.sessions[sid]["items"] if i["data"]["role"] == "user"]


class FakeGitHub:
    def __init__(self) -> None:
        self.heads: dict[tuple, str] = {}       # (repo slug, branch) → sha
        self.files: dict[tuple, dict] = {}      # (repo slug, path, ref) → {sha, text}
        self.prs: dict[tuple, dict] = {}        # (repo slug, branch) → PR
        self.pr_file_list: dict[tuple, list[str]] = {}
        self.checks: dict[str, list[dict]] = {}
        self.runs: dict[str, list[dict]] = {}
        self.statuses: list[tuple] = []

    @staticmethod
    def slug(url):
        return "/".join(url.rstrip("/").removesuffix(".git").split("/")[-2:])

    # test helpers
    def push_spec(self, repo, branch, path, text, sha, blob):
        self.heads[(self.slug(repo), branch)] = sha
        self.files[(self.slug(repo), path, branch)] = {"sha": blob, "text": text, "html_url": f"{repo}/blob/{branch}/{path}"}
        self.files[(self.slug(repo), path, sha)] = self.files[(self.slug(repo), path, branch)]

    def open_pr(self, repo, branch, number, head, files, spec_path=None, spec_blob=None, ci="success"):
        self.prs[(self.slug(repo), branch)] = {"html_url": f"{repo}/pull/{number}", "number": number, "state": "open",
                                               "merged_at": None, "merge_commit_sha": None, "head": {"sha": head}}
        self.pr_file_list[(self.slug(repo), number)] = files
        if spec_path:
            self.files[(self.slug(repo), spec_path, head)] = {"sha": spec_blob, "text": "spec", "html_url": ""}
        self.checks[head] = [{"name": "tests", "status": "completed", "conclusion": ci}]

    def merge(self, repo, branch, merge_sha):
        self.prs[(self.slug(repo), branch)].update(state="closed", merged_at="2026-12-11T10:00:00Z",
                                                   merge_commit_sha=merge_sha)

    # GitHubAPI
    def branch_head(self, repo_url, branch):
        return self.heads.get((self.slug(repo_url), branch))

    def file(self, repo_url, path, ref):
        return self.files.get((self.slug(repo_url), path, ref))

    def find_pr(self, repo_url, branch):
        return self.prs.get((self.slug(repo_url), branch))

    def pr_files(self, repo_url, number):
        return self.pr_file_list.get((self.slug(repo_url), number), [])

    def check_runs(self, repo_url, sha):
        return self.checks.get(sha, [])

    def workflow_runs(self, repo_url, sha):
        return self.runs.get(sha, [])

    def set_status(self, repo_url, sha, state, description, target_url):
        self.statuses.append((self.slug(repo_url), sha, state, description))


@pytest.fixture
def omnigent():
    return FakeOmnigent()


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def factory(pg_url, github, omnigent):
    schema = f"t_{uuid.uuid4().hex[:10]}"
    s = Settings(pg_url=pg_url, db_schema=schema, databricks_host="https://example.cloud.databricks.com",
                 omnigent_project_id="omni-default")
    db = Database(s)
    f = Factory(s, db, github=github, omnigent=omnigent, git_credential_id=77)
    f.bootstrap()
    yield f
    with db.pool.connection() as conn:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")
        conn.commit()
    db.close()
