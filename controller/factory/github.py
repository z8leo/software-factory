"""Read-only GitHub REST client for the run monitor (D7).

Works unauthenticated for public repositories (60 requests/hour); set
FACTORY_GITHUB_TOKEN (an app secret) for private repos or higher limits.
The controller never writes to GitHub: merges are a codeowner action.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Protocol

import httpx

_REPO_RE = re.compile(r"github\.com[:/]+([^/]+)/([^/#]+?)(?:\.git)?(?:[#/].*)?$")


def owner_repo(repo_url: str) -> tuple[str, str]:
    m = _REPO_RE.search(repo_url)
    if not m:
        raise ValueError(f"not a GitHub repository URL: {repo_url}")
    return m.group(1), m.group(2)


class GitHubAPI(Protocol):
    def find_pr(self, repo_url: str, branch: str) -> dict | None: ...
    def get_pr(self, repo_url: str, number: int) -> dict | None: ...
    def pr_files(self, repo_url: str, number: int) -> list[str]: ...
    def check_runs(self, repo_url: str, sha: str) -> list[dict]: ...
    def list_issues(self, repo_url: str, label: str) -> list[dict]: ...


class GitHubClient:
    def __init__(self, token: str | None = None, api: str = "https://api.github.com") -> None:
        self._token = token if token is not None else os.getenv("FACTORY_GITHUB_TOKEN")
        self._api = api

    def _get(self, path: str, params: dict | None = None):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        r = httpx.get(f"{self._api}{path}", params=params, headers=headers, timeout=20)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def find_pr(self, repo_url: str, branch: str) -> dict | None:
        owner, repo = owner_repo(repo_url)
        prs = self._get(f"/repos/{owner}/{repo}/pulls", {"head": f"{owner}:{branch}", "state": "all"}) or []
        return prs[0] if prs else None

    def get_pr(self, repo_url: str, number: int) -> dict | None:
        owner, repo = owner_repo(repo_url)
        return self._get(f"/repos/{owner}/{repo}/pulls/{number}")

    def pr_files(self, repo_url: str, number: int) -> list[str]:
        owner, repo = owner_repo(repo_url)
        files = self._get(f"/repos/{owner}/{repo}/pulls/{number}/files", {"per_page": 100}) or []
        return [f["filename"] for f in files]

    def check_runs(self, repo_url: str, sha: str) -> list[dict]:
        owner, repo = owner_repo(repo_url)
        data = self._get(f"/repos/{owner}/{repo}/commits/{sha}/check-runs", {"per_page": 100}) or {}
        return data.get("check_runs", [])

    def list_issues(self, repo_url: str, label: str) -> list[dict]:
        owner, repo = owner_repo(repo_url)
        return self._get(f"/repos/{owner}/{repo}/issues", {"labels": label, "state": "open", "per_page": 50}) or []


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Validate GitHub's ``X-Hub-Signature-256`` (HMAC-SHA256 of the raw body) in constant time."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def gate_commit_status(gate: dict) -> dict:
    """Map an evidence-gate result to a GitHub commit status (REQ-FAC-042)."""
    ok = bool(gate.get("evidence_ok"))
    missing = [m for m in gate.get("missing", []) if not m.startswith("review:")]
    desc = "evidence complete" if ok else ("missing: " + "; ".join(missing))
    return {"state": "success" if ok else "failure", "context": "factory/evidence-gate", "description": desc[:140]}
