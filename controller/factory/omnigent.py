"""Minimal Omnigent REST client (D3, concept §8.2 (3)/(4)).

Endpoints (Databricks-managed Omnigent, base ``https://<workspace>/api/2.0/omnigent``):
  POST /v1/sessions                          create a session (host_type=managed → Databricks Sandbox)
  POST /v1/sessions/{id}/policies            attach a CEL session policy
  POST /v1/sessions/{id}/events              queue a user message
  GET  /v1/sessions/{id}                     session snapshot (status, host, labels)
  GET  /v1/sessions/{id}/pull-requests       PRs linked to the session
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

import httpx

from .compiler import CEL_HANDLER


class OmnigentError(RuntimeError):
    pass


class OmnigentAPI(Protocol):
    def create_session(self, *, agent_id: str, title: str, repo_workspace: str, labels: dict[str, str],
                       project_id: str | None, git_credential_id: int | None, model: str | None,
                       reasoning_effort: str | None) -> dict: ...
    def add_cel_policy(self, session_id: str, name: str, expression: str, reason: str) -> dict: ...
    def send_message(self, session_id: str, text: str) -> dict: ...
    def get_session(self, session_id: str) -> dict: ...
    def pull_requests(self, session_id: str) -> list[dict]: ...


class OmnigentClient:
    def __init__(self, base_url: str, token_provider: Callable[[], str], timeout: float = 60.0) -> None:
        self._base = base_url.rstrip("/")
        self._token = token_provider
        self._timeout = timeout

    def _req(self, method: str, path: str, json: dict | None = None, read_timeout: float | None = None) -> dict:
        timeout = httpx.Timeout(self._timeout, read=read_timeout or self._timeout)
        r = httpx.request(method, f"{self._base}{path}", json=json, timeout=timeout,
                          headers={"Authorization": f"Bearer {self._token()}"})
        if r.status_code >= 400:
            try:
                err = r.json().get("error") or r.json().get("message")
                msg = err.get("message") if isinstance(err, dict) else err
            except ValueError:
                msg = r.text[:500]
            raise OmnigentError(f"Omnigent {method} {path} → {r.status_code}: {msg or r.text[:500]}")
        return r.json() if r.content else {}

    def create_session(self, *, agent_id: str, title: str, repo_workspace: str, labels: dict[str, str],
                       project_id: str | None = None, git_credential_id: int | None = None,
                       model: str | None = None, reasoning_effort: str | None = None) -> dict:
        body: dict = {
            "agent_id": agent_id,
            "host_type": "managed",
            "workspace": repo_workspace,       # "https://github.com/org/repo#main" → cloned in the sandbox
            "title": title,
            "labels": labels,
        }
        optional = {"project_id": project_id, "git_credential_id": git_credential_id,
                    "model_override": model, "reasoning_effort": reasoning_effort}
        body.update({k: v for k, v in optional.items() if v is not None})
        return self._req("POST", "/v1/sessions", json=body, read_timeout=300)

    def add_cel_policy(self, session_id: str, name: str, expression: str, reason: str) -> dict:
        return self._req("POST", f"/v1/sessions/{session_id}/policies", json={
            "name": name, "type": "python", "handler": CEL_HANDLER,
            "factory_params": {"expression": expression, "reason": reason},
        })

    def send_message(self, session_id: str, text: str) -> dict:
        event = {"type": "message", "data": {"role": "user", "content": [{"type": "input_text", "text": text}]}}
        ack = self._req("POST", f"/v1/sessions/{session_id}/events", json=event, read_timeout=600)
        if ack.get("denied") is True:
            raise OmnigentError("a policy denied the work-order message")
        return ack

    def get_session(self, session_id: str) -> dict:
        return self._req("GET", f"/v1/sessions/{session_id}")

    def pull_requests(self, session_id: str) -> list[dict]:
        return self._req("GET", f"/v1/sessions/{session_id}/pull-requests").get("data", [])

    def probe(self) -> dict:
        """Can this identity use the Omnigent API? (read-only: lists one session)."""
        try:
            r = httpx.get(f"{self._base}/v1/sessions", params={"limit": 1}, timeout=20,
                          headers={"Authorization": f"Bearer {self._token()}"})
            return {"status": r.status_code, "ok": r.status_code < 400,
                    "detail": None if r.status_code < 400 else r.text[:300]}
        except Exception as exc:  # noqa: BLE001
            return {"status": None, "ok": False, "detail": str(exc)[:300]}


def session_url(databricks_host: str | None, session_id: str | None) -> str | None:
    """Web link to an Omnigent session (template overridable with FACTORY_OMNIGENT_SESSION_URL)."""
    if not databricks_host or not session_id:
        return None
    import os

    host = databricks_host.rstrip("/")
    host = host if host.startswith("http") else f"https://{host}"
    template = os.getenv("FACTORY_OMNIGENT_SESSION_URL", "{host}/omnigent/sessions/{id}")
    return template.format(host=host, id=session_id)
