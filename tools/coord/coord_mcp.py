"""coord MCP shim (stdio): proxies to coordd."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import coordd  # noqa: E402
from core import ensure_schema, norm_workspace  # noqa: E402

try:
    from fastmcp import FastMCP
except ImportError as e:
    raise SystemExit(f"fastmcp not installed: {e}")

mcp = FastMCP(name="coord", version="1.0.0")

DEFAULT_WORKSPACE = os.environ.get("COORD_WORKSPACE") or os.getcwd()

_CURRENT_AGENT: dict[str, str] = {}


def _runtime() -> dict:
    return coordd.ensure_daemon()


def _request(
    method: str, path: str, data: Optional[dict] = None, timeout: float = 30.0
) -> Any:
    rt = _runtime()
    url = f"http://127.0.0.1:{rt['port']}{path}"
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {rt['token']}")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return {"error": json.loads(raw)}
        except Exception:
            return {"error": raw, "status": e.code}
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def coord_panel_url() -> str:
    """Return the local coord web panel URL (with bootstrap code)."""
    rt = _runtime()
    return rt.get("panel_url", f"http://127.0.0.1:{rt['port']}/")


@mcp.tool()
def coord_register(
    agent_id: str = "",
    workspace: str = "",
    app: str = "",
    session_id: str = "",
    label: str = "",
    role: str = "",
    capabilities: str = "",
) -> dict:
    """Register this session as a coord agent. Call once per session; returns agent_id."""
    ws = workspace or DEFAULT_WORKSPACE
    aid = (
        agent_id
        or f"{(app or os.environ.get('COORD_AGENT_APP', 'agent'))}:{norm_workspace(ws)}:{os.urandom(4).hex()}"
    )
    app = app or os.environ.get("COORD_AGENT_APP", "agent")
    _CURRENT_AGENT[ws] = aid
    caps = (
        [x.strip() for x in capabilities.split(",") if x.strip()]
        if capabilities
        else []
    )
    return _request(
        "POST",
        "/register",
        {
            "agent_id": aid,
            "workspace": ws,
            "app": app,
            "session_id": session_id or None,
            "label": label or None,
            "role": role or None,
            "capabilities": caps,
        },
    )


@mcp.tool()
def coord_heartbeat(agent_id: str) -> dict:
    """Send a heartbeat for an agent."""
    return _request("POST", "/heartbeat", {"agent_id": agent_id})


@mcp.tool()
def coord_who(workspace: str = "") -> dict:
    """List agents in a workspace."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request("POST", "/who", {"workspace": ws})


@mcp.tool()
def coord_status(workspace: str = "") -> dict:
    """Coord daemon status and board summary for a workspace."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request("POST", "/tasks", {"workspace": ws, "status": None})


@mcp.tool()
def coord_send(
    from_agent: str,
    summary: str,
    workspace: str = "",
    to_agent: str = "",
    kind: str = "notify",
    body: str = "",
    thread_id: str = "",
    requires_ack: bool = False,
    idempotency_key: str = "",
    priority: int = 5,
    hop_count: int = 0,
) -> dict:
    """Send a message. to_agent empty = broadcast to workspace."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request(
        "POST",
        "/send",
        {
            "workspace": ws,
            "from_agent": from_agent,
            "to_agent": to_agent or None,
            "kind": kind,
            "summary": summary,
            "body": body or None,
            "thread_id": thread_id or None,
            "requires_ack": requires_ack,
            "idempotency_key": idempotency_key or None,
            "priority": priority,
            "hop_count": hop_count,
        },
    )


@mcp.tool()
def coord_inbox(agent_id: str, wait: float = 0.0, limit: int = 50) -> dict:
    """Read incoming messages (wait seconds for long-poll)."""
    return _request(
        "POST",
        "/inbox",
        {"agent_id": agent_id, "wait": wait, "limit": limit},
        timeout=max(30.0, wait + 5.0),
    )


@mcp.tool()
def coord_wait(agent_id: str, timeout: float = 25.0) -> dict:
    """Long-poll for incoming messages up to timeout seconds."""
    return coord_inbox(agent_id, wait=timeout, limit=50)


@mcp.tool()
def coord_ack(agent_id: str, message_seqs: str = "") -> dict:
    """Ack messages by comma-separated seq numbers."""
    seqs = [int(x.strip()) for x in message_seqs.split(",") if x.strip()]
    return _request("POST", "/ack", {"agent_id": agent_id, "message_seqs": seqs})


@mcp.tool()
def coord_task_create(
    title: str,
    created_by: str,
    workspace: str = "",
    body: str = "",
    required_role: str = "",
    priority: int = 5,
    risk: str = "normal",
    depends_on: str = "",
) -> dict:
    """Create a task in the workspace."""
    ws = workspace or DEFAULT_WORKSPACE
    deps = (
        [x.strip() for x in depends_on.split(",") if x.strip()] if depends_on else None
    )
    return _request(
        "POST",
        "/task/create",
        {
            "workspace": ws,
            "title": title,
            "created_by": created_by,
            "body": body or None,
            "required_role": required_role or None,
            "priority": priority,
            "risk": risk,
            "depends_on": deps,
        },
    )


@mcp.tool()
def coord_task_claim(task_id: str, agent_id: str, lease_s: int = 900) -> dict:
    """Atomically claim a task (lease seconds)."""
    return _request(
        "POST",
        "/task/claim",
        {"task_id": task_id, "agent_id": agent_id, "lease_s": lease_s},
    )


@mcp.tool()
def coord_task_update(
    task_id: str, agent_id: str, status: str = "", note: str = "", version: int = 0
) -> dict:
    """Update task status (owner only)."""
    return _request(
        "POST",
        "/task/update",
        {
            "task_id": task_id,
            "agent_id": agent_id,
            "status": status or None,
            "note": note or None,
            "version": version or None,
        },
    )


@mcp.tool()
def coord_task_complete(task_id: str, agent_id: str, summary: str = "") -> dict:
    """Mark task done (owner only)."""
    return _request(
        "POST",
        "/task/complete",
        {"task_id": task_id, "agent_id": agent_id, "summary": summary or None},
    )


@mcp.tool()
def coord_handoff(
    from_agent: str,
    to_agent: str,
    summary: str,
    workspace: str = "",
    body: str = "",
    task_id: str = "",
) -> dict:
    """Send a handoff message (optionally linked to task_id in body)."""
    b = body
    if task_id:
        b = (b + "\n" if b else "") + f"task_id={task_id}"
    return coord_send(
        from_agent=from_agent,
        to_agent=to_agent,
        kind="handoff",
        summary=summary,
        body=b,
        workspace=workspace,
        requires_ack=True,
    )


@mcp.tool()
def coord_lock(
    agent_id: str,
    resource: str,
    workspace: str = "",
    ttl_s: int = 900,
    reason: str = "",
) -> dict:
    """Acquire a lock on a resource (path or logical name)."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request(
        "POST",
        "/lock",
        {
            "workspace": ws,
            "resource": resource,
            "agent_id": agent_id,
            "ttl_s": ttl_s,
            "reason": reason or None,
        },
    )


@mcp.tool()
def coord_unlock(agent_id: str, resource: str, token: int, workspace: str = "") -> dict:
    """Release a lock using its fencing token."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request(
        "POST",
        "/unlock",
        {"workspace": ws, "resource": resource, "agent_id": agent_id, "token": token},
    )


@mcp.tool()
def coord_check(agent_id: str, resource: str, workspace: str = "") -> dict:
    """Check whether resource is locked by someone else."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request(
        "POST", "/check", {"workspace": ws, "resource": resource, "agent_id": agent_id}
    )


@mcp.tool()
def coord_approval_request(
    agent_id: str,
    action: str,
    workspace: str = "",
    risk: str = "normal",
    details: str = "",
    ttl_s: int = 900,
) -> dict:
    """Request human approval (action outside policy)."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request(
        "POST",
        "/approval/request",
        {
            "workspace": ws,
            "requested_by": agent_id,
            "action": action,
            "risk": risk,
            "details": details or None,
            "ttl_s": ttl_s,
        },
    )


@mcp.tool()
def coord_events(workspace: str = "", since: int = 0, limit: int = 100) -> dict:
    """Read coord events since seq (for auditing/polling)."""
    ws = workspace or DEFAULT_WORKSPACE
    return _request(
        "POST", "/events", {"workspace": ws, "since": since, "limit": limit}
    )


@mcp.tool()
def coord_turn_ended(
    hook_event_name: str = "",
    session_id: str = "",
    turn_id: str = "",
    agent_id: str = "",
    workspace: str = "",
    app: str = "codex",
) -> dict:
    """Codex hook entrypoint: mark an agent idle and refresh its inbox count."""
    ws = workspace or DEFAULT_WORKSPACE
    aid = agent_id or _CURRENT_AGENT.get(ws) or ""
    if not aid and session_id:
        aid = f"{app}:{norm_workspace(ws)}:{session_id}"
        try:
            _request(
                "POST",
                "/register",
                {
                    "agent_id": aid,
                    "workspace": ws,
                    "app": app,
                    "session_id": session_id or None,
                    "label": f"codex-hook:{session_id}",
                    "role": None,
                    "capabilities": [],
                },
            )
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"coord_turn_ended register failed: {e}\n")
    if aid:
        try:
            _request("POST", "/heartbeat", {"agent_id": aid})
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"coord_turn_ended heartbeat failed: {e}\n")
        pending = 0
        try:
            inbox = _request(
                "POST", "/inbox", {"agent_id": aid, "wait": 0.0, "limit": 1}
            )
            if isinstance(inbox, dict):
                pending = inbox.get("count", 0) or len(inbox.get("messages", []) or [])
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"coord_turn_ended inbox failed: {e}\n")
        return {
            "ok": True,
            "hook_event_name": hook_event_name,
            "turn_id": turn_id,
            "agent_id": aid,
            "pending_messages": pending,
        }
    return {
        "ok": True,
        "hook_event_name": hook_event_name,
        "turn_id": turn_id,
        "agent_id": None,
    }


if __name__ == "__main__":
    try:
        ensure_schema()
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"coord schema init failed: {e}\n")
    mcp.run()
