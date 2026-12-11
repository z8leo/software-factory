"""GitHub REST client used by the orchestrator.

Reads branches, spec files, PRs, check runs and workflow runs; the only write is the
``factory/gate`` commit status. Uses the factory's GitHub token (secret scope
``software-factory``, key ``github-token``) or works unauthenticated on public repos.
"""

from __future__ import annotations

import base64
import os
import re
from typing import Protocol

import httpx

_REPO_RE = re.compile(r"github\.com[:/]+([^/]+)/([^/#]+?)(?:\.git)?(?:[#/].*)?$")
STATUS_CONTEXT = "factory/gate"


def owner_repo(repo_url: str) -> tuple[str, str]:
    m = _REPO_RE.search(repo_url)
    if not m:
        raise ValueError(f"not a GitHub repository URL: {repo_url}")
    return m.group(1), m.group(2)


class GitHubAPI(Protocol):
    def branch_head(self, repo_url: str, branch: str) -> str | None: ...
    def file(self, repo_url: str, path: str, ref: str) -> dict | None: ...
    def find_pr(self, repo_url: str, branch: str) -> dict | None: ...
    def pr_files(self, repo_url: str, number: int) -> list[str]: ...
    def check_runs(self, repo_url: str, sha: str) -> list[dict]: ...
    def workflow_runs(self, repo_url: str, sha: str) -> list[dict]: ...
    def set_status(self, repo_url: str, sha: str, state: str, description: str, target_url: str | None) -> None: ...


class GitHubClient:
    def __init__(self, token: str | None = None, api: str = "https://api.github.com") -> None:
        self.token = token if token is not None else os.getenv("FACTORY_GITHUB_TOKEN")
        self._api = api

    def _headers(self) -> dict:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _get(self, path: str, params: dict | None = None):
        r = httpx.get(f"{self._api}{path}", params=params, headers=self._headers(), timeout=20)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def branch_head(self, repo_url: str, branch: str) -> str | None:
        o, r = owner_repo(repo_url)
        b = self._get(f"/repos/{o}/{r}/branches/{branch}")
        return (b or {}).get("commit", {}).get("sha")

    def file(self, repo_url: str, path: str, ref: str) -> dict | None:
        """{'sha': <blob sha>, 'text': <decoded content>, 'html_url': …} or None."""
        o, r = owner_repo(repo_url)
        f = self._get(f"/repos/{o}/{r}/contents/{path}", {"ref": ref})
        if not f or isinstance(f, list):
            return None
        text = base64.b64decode(f.get("content") or "").decode("utf-8", "replace")
        return {"sha": f["sha"], "text": text, "html_url": f.get("html_url")}

    def find_pr(self, repo_url: str, branch: str) -> dict | None:
        o, r = owner_repo(repo_url)
        prs = self._get(f"/repos/{o}/{r}/pulls", {"head": f"{o}:{branch}", "state": "all"}) or []
        return prs[0] if prs else None

    def pr_files(self, repo_url: str, number: int) -> list[str]:
        o, r = owner_repo(repo_url)
        return [f["filename"] for f in self._get(f"/repos/{o}/{r}/pulls/{number}/files", {"per_page": 100}) or []]

    def check_runs(self, repo_url: str, sha: str) -> list[dict]:
        o, r = owner_repo(repo_url)
        return (self._get(f"/repos/{o}/{r}/commits/{sha}/check-runs", {"per_page": 100}) or {}).get("check_runs", [])

    def workflow_runs(self, repo_url: str, sha: str) -> list[dict]:
        o, r = owner_repo(repo_url)
        return (self._get(f"/repos/{o}/{r}/actions/runs", {"head_sha": sha, "per_page": 50}) or {}).get(
            "workflow_runs", [])

    def set_status(self, repo_url: str, sha: str, state: str, description: str, target_url: str | None) -> None:
        if not self.token:
            return
        o, r = owner_repo(repo_url)
        body = {"state": state, "context": STATUS_CONTEXT, "description": description[:140]}
        if target_url:
            body["target_url"] = target_url
        httpx.post(f"{self._api}/repos/{o}/{r}/statuses/{sha}", json=body, headers=self._headers(),
                   timeout=20).raise_for_status()
