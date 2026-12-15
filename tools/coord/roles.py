"""Dynamic Coord role registry."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from core import Conflict, Forbidden, Invalid, NotFound, now_ts

ROLE_ID = re.compile(r"^coord-[a-z0-9][a-z0-9-]{0,31}$")
BUILTIN_ROLES = (
    {
        "id": "coord-coordinator",
        "label": "Координатор",
        "description": "Встроенная роль координатора",
        "kind": "coordinator",
        "writable": 0,
        "reviewer": 0,
    },
    {
        "id": "coord-builder",
        "label": "Разработчик",
        "description": "Встроенная роль разработчика",
        "kind": "worker",
        "writable": 1,
        "reviewer": 0,
    },
    {
        "id": "coord-reviewer",
        "label": "Ревьюер",
        "description": "Встроенная роль независимого ревьюера",
        "kind": "worker",
        "writable": 0,
        "reviewer": 1,
    },
    {
        "id": "coord-tester",
        "label": "Тестировщик",
        "description": "Встроенная роль тестировщика",
        "kind": "worker",
        "writable": 1,
        "reviewer": 0,
    },
    {
        "id": "coord-researcher",
        "label": "Исследователь",
        "description": "Встроенная роль исследователя",
        "kind": "worker",
        "writable": 0,
        "reviewer": 0,
    },
)


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _public(role: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": role["id"],
        "label": role["label"],
        "description": role["description"],
        "kind": role["kind"],
        "writable": bool(role["writable"]),
        "reviewer": bool(role["reviewer"]),
        "builtin": bool(role["builtin"]),
        "protected": bool(role["protected"]),
        "enabled": bool(role["enabled"]),
        "archived": bool(role["archived"]),
    }


def ensure_builtin_roles(db: sqlite3.Connection) -> None:
    ts = now_ts()
    for role in BUILTIN_ROLES:
        db.execute(
            """INSERT OR IGNORE INTO coord_roles
               (id, label, description, kind, writable, reviewer, builtin, protected,
                enabled, archived, created_at, updated_at)
               VALUES (?,?,?,?,?,?,1,1,1,0,?,?)""",
            (
                role["id"],
                role["label"],
                role["description"],
                role["kind"],
                role["writable"],
                role["reviewer"],
                ts,
                ts,
            ),
        )


def get(db: sqlite3.Connection, role_id: object) -> dict[str, Any] | None:
    if not isinstance(role_id, str):
        return None
    row = db.execute("SELECT * FROM coord_roles WHERE id = ?", (role_id,)).fetchone()
    return _row(row)


def _active(db: sqlite3.Connection, role_id: str) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM coord_workflow_tasks
               WHERE role = ? AND status NOT IN ('accepted', 'cancelled') LIMIT 1""",
            (role_id,),
        ).fetchone()
        is not None
    )


def require_worker_role(db: sqlite3.Connection, role_id: object) -> dict[str, Any]:
    role = get(db, role_id)
    if role is None:
        raise Invalid("Unknown Coord role")
    if role["kind"] != "worker":
        raise Invalid("Coordinator role cannot be assigned to a task")
    if role["archived"] or not role["enabled"]:
        raise Invalid("Coord role is disabled")
    return role


def writable_for(db: sqlite3.Connection, role_id: object) -> bool:
    role = get(db, role_id)
    return bool(role and role["enabled"] and not role["archived"] and role["writable"])


def is_reviewer(db: sqlite3.Connection, role_id: object) -> bool:
    role = get(db, role_id)
    return bool(role and role["enabled"] and not role["archived"] and role["reviewer"])


def is_coordinator(db: sqlite3.Connection, role_id: object) -> bool:
    role = get(db, role_id)
    return bool(
        role
        and role["enabled"]
        and not role["archived"]
        and role["kind"] == "coordinator"
    )


def public_list(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM coord_roles WHERE archived = 0 ORDER BY builtin DESC, created_at, id"
    ).fetchall()
    return [_public(dict(row)) for row in rows]


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 128:
        raise Invalid("Role label must be 1–128 characters")
    return value.strip()


def _description(value: object) -> str:
    if not isinstance(value, str) or len(value) > 1024:
        raise Invalid("Role description must be at most 1024 characters")
    return value.strip()


def _boolean(value: object, field: str) -> bool:
    if type(value) is not bool:
        raise Invalid(f"Role {field} must be a boolean")
    return value


def create(db: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    allowed = {"id", "label", "description", "writable", "reviewer"}
    if not isinstance(data, dict) or not set(data) <= allowed:
        raise Invalid("Unexpected role field")
    role_id = data.get("id")
    if not isinstance(role_id, str) or not ROLE_ID.fullmatch(role_id):
        raise Invalid("Role id must match coord-[a-z0-9][a-z0-9-]{0,31}")
    if get(db, role_id) is not None:
        raise Conflict("Role already exists")
    label = _label(data.get("label"))
    description = _description(data.get("description", ""))
    writable = _boolean(data.get("writable", False), "writable")
    reviewer = _boolean(data.get("reviewer", False), "reviewer")
    ts = now_ts()
    db.execute(
        """INSERT INTO coord_roles
           (id, label, description, kind, writable, reviewer, builtin, protected,
            enabled, archived, created_at, updated_at)
           VALUES (?,?,?,'worker',?,?,0,0,1,0,?,?)""",
        (role_id, label, description, int(writable), int(reviewer), ts, ts),
    )
    return _public(get(db, role_id) or {})


def update(
    db: sqlite3.Connection, role_id: str, data: dict[str, Any]
) -> dict[str, Any]:
    role = get(db, role_id)
    if role is None:
        raise NotFound("Coord role not found")
    allowed = {"label", "description", "writable", "reviewer", "enabled"}
    if not isinstance(data, dict) or not set(data) <= allowed:
        raise Invalid("Unexpected role field")
    if "id" in data and data["id"] != role_id:
        raise Invalid("Role id is immutable")
    if role["archived"]:
        raise Conflict("Archived role cannot be changed")
    if role["kind"] == "coordinator" and data.get("enabled") is False:
        raise Forbidden("Coordinator role cannot be disabled")
    if role["builtin"] and {"writable", "reviewer", "enabled"} & set(data):
        raise Forbidden("Builtin role capabilities are protected")
    if "enabled" in data:
        enabled = _boolean(data["enabled"], "enabled")
        if not enabled and _active(db, role_id):
            raise Conflict("Role has active tasks")
        if not enabled and role["protected"]:
            raise Forbidden("Protected role cannot be disabled")
    label = _label(data["label"]) if "label" in data else role["label"]
    description = (
        _description(data["description"])
        if "description" in data
        else role["description"]
    )
    writable = (
        _boolean(data["writable"], "writable")
        if "writable" in data
        else bool(role["writable"])
    )
    reviewer = (
        _boolean(data["reviewer"], "reviewer")
        if "reviewer" in data
        else bool(role["reviewer"])
    )
    enabled = bool(role["enabled"])
    if "enabled" in data:
        enabled = bool(data["enabled"])
    db.execute(
        """UPDATE coord_roles SET label=?, description=?, writable=?, reviewer=?,
               enabled=?, updated_at=? WHERE id=?""",
        (
            label,
            description,
            int(writable),
            int(reviewer),
            int(enabled),
            now_ts(),
            role_id,
        ),
    )
    return _public(get(db, role_id) or {})


def delete(db: sqlite3.Connection, role_id: str) -> dict[str, Any]:
    role = get(db, role_id)
    if role is None:
        raise NotFound("Coord role not found")
    if role["kind"] == "coordinator" or role["protected"] or role["builtin"]:
        raise Forbidden("Protected Coord role cannot be deleted")
    if _active(db, role_id):
        raise Conflict("Role has active tasks")
    if role["archived"]:
        return _public(role)
    ts = now_ts()
    db.execute(
        """UPDATE coord_roles SET archived=1, enabled=0, archived_at=?, updated_at=?
           WHERE id=?""",
        (ts, ts, role_id),
    )
    return _public(get(db, role_id) or {})
