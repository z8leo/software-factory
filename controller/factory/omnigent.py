"""Minimal Omnigent REST client (D3, concept §8.2 (3)/(4)).

The factory app calls Omnigent as its own service principal (the agents' identity).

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

from .policies import CEL_HANDLER


class OmnigentError(RuntimeError):
    pass


class OmnigentAPI(Protocol):
    def create_session(self, *, agent_id: str, title: str, repo_workspaces: list[str], labels: dict[str, str],
                       project_id: str | None, git_credential_id: int | None, model: str | None,
                       reasoning_effort: str | None) -> dict: ...
    def add_policy(self, session_id: str, policy: dict) -> dict: ...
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

    def create_session(self, *, agent_id: str, title: str, repo_workspaces: list[str], labels: dict[str, str],
                       project_id: str | None = None, git_credential_id: int | None = None,
                       model: str | None = None, reasoning_effort: str | None = None) -> dict:
        """Managed (Databricks Sandbox) session with the repos cloned ("https://github.com/org/repo#branch")."""
        body: dict = {"agent_id": agent_id, "host_type": "managed", "title": title, "labels": labels}
        if len(repo_workspaces) == 1:
            body["workspace"] = repo_workspaces[0]
        else:  # multi-repo sandbox: cloned as siblings, the agent starts in their parent dir
            body["workspaces"] = repo_workspaces
        optional = {"project_id": project_id, "git_credential_id": git_credential_id,
                    "model_override": model, "reasoning_effort": reasoning_effort}
        body.update({k: v for k, v in optional.items() if v is not None})
        return self._req("POST", "/v1/sessions", json=body, read_timeout=300)

    def add_policy(self, session_id: str, policy: dict) -> dict:
        """Attach a compiled policy (CEL when it has an ``expression``, else ``handler`` + ``factory_params``)."""
        if "expression" in policy:
            params = {"expression": policy["expression"], "reason": policy.get("reason", "")}
            handler = CEL_HANDLER
        else:
            params, handler = policy.get("factory_params") or {}, policy["handler"]
        return self._req("POST", f"/v1/sessions/{session_id}/policies", json={
            "name": policy["name"], "type": "python", "handler": handler, "factory_params": params})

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


def chat_messages(session: dict) -> list[dict]:
    """Human/agent chat turns from a session snapshot's ``items`` (tool calls are left out)."""
    out = []
    for item in session.get("items") or []:
        data = item.get("data") or {}
        if item.get("type") != "message" or data.get("role") not in ("user", "assistant"):
            continue
        parts = [c.get("text", "") for c in data.get("content") or [] if isinstance(c, dict)]
        text = "\n".join(p for p in parts if p).strip()
        if text:
            out.append({"role": data["role"], "text": text, "ts": item.get("created_at"), "id": item.get("id")})
    return out


def last_assistant_text(session: dict) -> str | None:
    msgs = [m for m in chat_messages(session) if m["role"] == "assistant"]
    return msgs[-1]["text"] if msgs else None


def session_url(databricks_host: str | None, session_id: str | None) -> str | None:
    """Web link to an Omnigent session (template overridable with FACTORY_OMNIGENT_SESSION_URL)."""
    if not databricks_host or not session_id:
        return None
    import os

    host = databricks_host.rstrip("/")
    host = host if host.startswith("http") else f"https://{host}"
    template = os.getenv("FACTORY_OMNIGENT_SESSION_URL", "{host}/omnigent/sessions/{id}")
    return template.format(host=host, id=session_id)
