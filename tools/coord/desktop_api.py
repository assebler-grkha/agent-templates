"""Server-side gateway for the Coord Desktop write API."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import desktop_knowledge
import desktop_resources
import desktop_roles
import desktop_settings
import desktop_workspaces
import integration_preview
import project_rules
import roles
import templates
from core import Forbidden, Invalid, now_ts
from worktrees import canonical

ACTION_NAME = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")
TOP_FIELDS = frozenset(
    {
        "origin",
        "session",
        "agent",
        "action",
        "payload",
        "requestId",
        "requestID",
        "request_id",
    }
)
FORBIDDEN_PAYLOAD = frozenset(
    {"origin", "agent", "coordinator", "session", "role", "actor"}
)
MODULES = (
    desktop_roles,
    desktop_resources,
    desktop_workspaces,
    desktop_knowledge,
    desktop_settings,
    templates,
    project_rules,
    integration_preview,
)
# Action payload schemas are filled by domain modules as their handlers land.
ACTION_FIELDS: dict[str, frozenset[str]] = {}


def _payload_fields(action: str) -> frozenset[str]:
    allowed = set(ACTION_FIELDS.get(action, frozenset()))
    for module in MODULES:
        fields = getattr(module, "PAYLOAD_FIELDS", {})
        if not isinstance(fields, dict):
            raise Invalid("Invalid desktop payload registry")
        if action in fields:
            value = fields[action]
            if not isinstance(value, (set, frozenset, tuple, list)) or any(
                not isinstance(key, str) for key in value
            ):
                raise Invalid("Invalid desktop payload fields")
            allowed.update(value)
    return frozenset(allowed)


@dataclass(frozen=True)
class DesktopActor:
    flow: Any
    origin: str
    session: str
    agent: str


def _text(value: object, field: str, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or "\0" in value
    ):
        raise Invalid(f"{field} is invalid")
    return value.strip()


def resolve(flow: Any, data: dict[str, Any]) -> DesktopActor:
    allowed = {"origin", "session", "agent", "action", "payload"}
    if not isinstance(data, dict) or not set(data) <= TOP_FIELDS:
        raise Invalid("Unexpected desktop field")
    if not set(data) <= (allowed | {"requestId", "requestID", "request_id"}):
        raise Invalid("Unexpected desktop field")
    raw_origin = _text(data.get("origin"), "origin", 8192)
    if not Path(raw_origin).is_absolute():
        raise Invalid("origin must be an absolute path")
    try:
        origin = canonical(raw_origin)
    except (OSError, RuntimeError) as error:
        raise Invalid("Invalid origin") from error
    session = _text(data.get("session"), "session", 128)
    agent = _text(data.get("agent"), "agent", 128)
    with flow.store._conn() as db:
        if not roles.is_coordinator(db, agent):
            raise Forbidden("Only a coordinator session can use the desktop gateway")
        worker = db.execute(
            "SELECT 1 FROM coord_workflow_tasks WHERE session_id = ? LIMIT 1",
            (session,),
        ).fetchone()
        if worker is not None:
            raise Forbidden(
                "Worker sessions cannot use the coordinator desktop gateway"
            )
        foreign = db.execute(
            """SELECT 1 FROM coord_workflow_tasks
               WHERE coordinator_directory = :origin AND coordinator <> :session
               UNION ALL
               SELECT 1 FROM coord_workspaces
               WHERE coordinator_directory = :origin AND coordinator <> :session
               UNION ALL
               SELECT 1 FROM coord_decisions
               WHERE project_directory = :origin AND coordinator <> :session
               LIMIT 1""",
            {"origin": origin, "session": session},
        ).fetchone()
        if foreign is not None:
            raise Forbidden("Directory belongs to another coordinator")
        checkout = db.execute(
            """SELECT 1 FROM coord_workflow_tasks
               WHERE directory = :origin AND coordinator = :session
                 AND coordinator_directory <> :origin LIMIT 1""",
            {"origin": origin, "session": session},
        ).fetchone()
        if checkout is not None:
            raise Forbidden("Use the coordinator project directory")
    return DesktopActor(flow=flow, origin=origin, session=session, agent=agent)


def _handlers() -> dict[str, Callable[[DesktopActor, dict], dict]]:
    handlers: dict[str, Callable[[DesktopActor, dict], dict]] = {}
    for module in MODULES:
        actions = getattr(module, "ACTIONS", {})
        if not isinstance(actions, dict):
            raise Invalid("Invalid desktop action registry")
        for name, handler in actions.items():
            if not isinstance(name, str) or not callable(handler):
                raise Invalid("Invalid desktop action registration")
            handlers[name] = handler
    return handlers


def _request_id(data: dict[str, Any], required: bool) -> str | None:
    present = [key for key in ("requestId", "requestID", "request_id") if key in data]
    if len(present) > 1:
        raise Invalid("Pass only one request ID field")
    if not present:
        if required:
            raise Invalid("requestId is required")
        return None
    value = data[present[0]]
    if not isinstance(value, str) or not REQUEST_ID.fullmatch(value):
        raise Invalid("requestId is invalid")
    return value


def _validate_action(
    action: object, payload: object
) -> Callable[[DesktopActor, dict], dict]:
    if not isinstance(action, str) or not ACTION_NAME.fullmatch(action):
        raise Invalid("Desktop action is invalid")
    handler = _handlers().get(action)
    if handler is None:
        raise Invalid("Unknown desktop action")
    if not isinstance(payload, dict):
        raise Invalid("Desktop payload must be an object")
    allowed = _payload_fields(action)
    if any(not isinstance(key, str) for key in payload):
        raise Invalid("Desktop payload keys must be strings")
    reserved = FORBIDDEN_PAYLOAD & set(payload)
    if reserved:
        raise Invalid("Desktop payload cannot override trusted fields")
    if not set(payload) <= allowed:
        raise Invalid("Unexpected desktop payload field")
    return handler


def _execute(
    flow: Any,
    data: dict[str, Any],
    *,
    request_id: str | None,
    store_idempotent: bool,
) -> dict:
    actor = resolve(flow, data)
    action = data.get("action")
    payload = data.get("payload", {})
    if not isinstance(payload, dict):
        raise Invalid("Desktop payload must be an object")
    handler = _validate_action(action, payload)
    if not store_idempotent:
        result = handler(actor, payload)
        if not isinstance(result, dict):
            raise Invalid("Desktop action returned an invalid result")
        return result
    assert request_id is not None
    key = f"desktop:{actor.session}:{action}:{request_id}"
    with flow.store._lock, flow.store._conn() as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT value FROM coord_meta WHERE key = ?", (key,)
        ).fetchone()
        if existing is not None:
            stored = json.loads(existing["value"])
            return stored["result"]
        # Re-check handler registration inside the write transaction.
        handler = _validate_action(action, payload)
        result = handler(actor, payload)
        if not isinstance(result, dict):
            raise Invalid("Desktop action returned an invalid result")
        db.execute(
            "INSERT OR REPLACE INTO coord_meta(key, value, updated_at) VALUES (?,?,?)",
            (key, json.dumps({"result": result}), now_ts()),
        )
        return result


def command(flow: Any, data: dict[str, Any]) -> dict:
    if not isinstance(data, dict):
        raise Invalid("Desktop command must be an object")
    request_id = _request_id(data, required=True)
    return _execute(flow, data, request_id=request_id, store_idempotent=True)


def read(flow: Any, data: dict[str, Any]) -> dict:
    if not isinstance(data, dict):
        raise Invalid("Desktop read must be an object")
    _request_id(data, required=False)
    return _execute(flow, data, request_id=None, store_idempotent=False)
