"""Admission policy for the coordinator's durable workflow queue."""

import json
import sqlite3
from collections.abc import Iterable

from core import Conflict, Forbidden, Invalid, NotFound
from worktrees import canonical

PRIORITY_LIMIT = 10
INTEGER_LIMIT = 2**31 - 1
# Give an eligible task FIFO precedence after this many other admissions.
BYPASS_LIMIT = 4
WAITING = "(status = 'queued' OR (status = 'start' AND awaiting_slot))"
OCCUPIED = "(status IN ('creating', 'running', 'stopping') OR (status = 'start' AND NOT awaiting_slot))"

QUEUE = f"""
    WITH RECURSIVE tree(id, depth) AS (
        SELECT id, 1 FROM coord_workflow_tasks WHERE coordinator_directory = ? AND parent_id IS NULL
        UNION ALL
        SELECT child.id, tree.depth + 1
        FROM coord_workflow_tasks child JOIN tree ON child.parent_id = tree.id
    ), scoped AS (
        SELECT t.id, t.rowid AS queue_order, t.coordinator, t.status, t.initial_sent,
               COALESCE(s.awaiting_slot, 0) AS awaiting_slot,
               COALESCE(s.priority, 0) AS priority, COALESCE(s.bypasses, 0) AS bypasses,
               COALESCE(s.paused, 0) AS task_paused, COALESCE(p.paused, 0) AS queue_paused,
               p.max_parallel, p.max_depth
        FROM coord_workflow_tasks t
        LEFT JOIN coord_task_scheduling s ON s.task_id = t.id
        LEFT JOIN coord_scheduling_policies p ON p.coordinator = t.coordinator
            AND p.coordinator_directory = t.coordinator_directory
        WHERE t.coordinator_directory = ?
    ), occupied AS (
        SELECT coordinator, COUNT(*) AS used FROM scoped WHERE {OCCUPIED} GROUP BY coordinator
    ), candidates AS (
        SELECT s.*, COALESCE(o.used, 0) AS used, COALESCE(tree.depth, 1) AS depth,
               EXISTS (
                   SELECT 1 FROM coord_workflow_dependencies d
                   JOIN coord_workflow_tasks prerequisite ON prerequisite.id = d.dependency_id
                   WHERE d.task_id = s.id AND prerequisite.status <> 'accepted'
               ) AS dependency_blocked
        FROM scoped s
        LEFT JOIN occupied o ON o.coordinator = s.coordinator
        LEFT JOIN tree ON tree.id = s.id
        WHERE {WAITING} OR status IN ('creating', 'start') OR (status = 'running' AND initial_sent = 0)
    ), waiting AS (
        SELECT *, CASE
            WHEN task_paused THEN 'task_paused'
            WHEN queue_paused THEN 'queue_paused'
            WHEN dependency_blocked THEN 'dependency'
            WHEN depth > max_depth THEN 'max_depth'
            WHEN used >= max_parallel THEN 'max_parallel'
        END AS blocked_by
        FROM candidates WHERE {WAITING}
    ), ready AS (
        SELECT * FROM waiting WHERE blocked_by IS NULL
    ), enabled AS (
        SELECT 1 FROM scoped
        WHERE max_parallel IS NOT NULL OR max_depth IS NOT NULL OR queue_paused
           OR ({WAITING} AND (priority <> 0 OR task_paused))
        LIMIT 1
    )
"""


def rule(db: sqlite3.Connection, coordinator: str, origin: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT max_parallel, max_depth, paused FROM coord_scheduling_policies
           WHERE coordinator = ? AND coordinator_directory = ?""",
        (coordinator, origin),
    ).fetchone()


def validate_depth(
    db: sqlite3.Connection, coordinator: str, origin: str, parent_id: str | None
) -> None:
    policy = rule(db, coordinator, origin)
    if not policy or policy["max_depth"] is None:
        return
    depth = db.execute(
        """WITH RECURSIVE chain(id, parent_id) AS (
               SELECT id, parent_id FROM coord_workflow_tasks WHERE id = ?
               UNION ALL
               SELECT t.id, t.parent_id FROM coord_workflow_tasks t JOIN chain ON t.id = chain.parent_id
           ) SELECT COUNT(*) + 1 FROM chain""",
        (parent_id,),
    ).fetchone()[0]
    if depth > policy["max_depth"]:
        raise Conflict(
            f"Delegation depth {depth} exceeds max_depth {policy['max_depth']}"
        )


def next_task(
    db: sqlite3.Connection, origin: str, blocked_coordinators: Iterable[str] = ()
) -> sqlite3.Row | None:
    return db.execute(
        QUEUE
        + f"""
        , blocked AS (SELECT value FROM json_each(?))
        SELECT t.* FROM (
            SELECT id, queue_order, 0 AS lane, 0 AS priority, 0 AS bypasses
            FROM candidates WHERE NOT dependency_blocked AND NOT {WAITING}
              AND (status <> 'start' OR coordinator NOT IN (SELECT value FROM blocked))
            UNION ALL
            SELECT id, queue_order, CASE
                WHEN status = 'start' AND NOT EXISTS (SELECT 1 FROM enabled) THEN 0
                ELSE 1
            END, priority,
            CASE WHEN EXISTS (SELECT 1 FROM enabled) THEN bypasses ELSE 0 END
            FROM ready
            WHERE coordinator NOT IN (SELECT value FROM blocked)
        ) ordered JOIN coord_workflow_tasks t ON t.id = ordered.id
        ORDER BY lane,
            CASE WHEN bypasses >= ? THEN 0 ELSE 1 END,
            CASE WHEN bypasses < ? THEN priority ELSE 0 END DESC,
            queue_order
        LIMIT 1
        """,
        (
            origin,
            origin,
            json.dumps(list(blocked_coordinators)),
            BYPASS_LIMIT,
            BYPASS_LIMIT,
        ),
    ).fetchone()


def await_slot(db: sqlite3.Connection, task_id: str, required: bool) -> None:
    db.execute(
        """INSERT INTO coord_task_scheduling(task_id, awaiting_slot, bypasses)
           VALUES (?, ?, 0) ON CONFLICT(task_id) DO UPDATE SET
               awaiting_slot = excluded.awaiting_slot, bypasses = 0""",
        (task_id, required),
    )


def awaiting_admission(db: sqlite3.Connection, task: sqlite3.Row | dict) -> bool:
    if task["status"] == "queued":
        return True
    return task["status"] == "start" and bool(
        db.execute(
            "SELECT awaiting_slot FROM coord_task_scheduling WHERE task_id = ? AND awaiting_slot",
            (task["id"],),
        ).fetchone()
    )


def admit(
    db: sqlite3.Connection, task: sqlite3.Row, blocked_coordinators: Iterable[str] = ()
) -> None:
    origin = task["coordinator_directory"]
    db.execute(
        QUEUE
        + """
        INSERT INTO coord_task_scheduling(task_id, bypasses)
        SELECT id, 1 FROM ready
        WHERE id <> ? AND EXISTS (SELECT 1 FROM enabled)
          AND coordinator NOT IN (SELECT value FROM json_each(?))
        ON CONFLICT(task_id) DO UPDATE SET bypasses = MIN(bypasses + 1, ?)
        """,
        (
            origin,
            origin,
            task["id"],
            json.dumps(list(blocked_coordinators)),
            BYPASS_LIMIT,
        ),
    )
    db.execute(
        "UPDATE coord_task_scheduling SET awaiting_slot = 0, bypasses = 0 WHERE task_id = ?",
        (task["id"],),
    )


def integer(value: object, minimum: int, maximum: int, field: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise Invalid(f"{field} must be an integer from {minimum} to {maximum}")
    return value


def configure(
    db: sqlite3.Connection, coordinator: str, origin: str, data: dict
) -> None:
    policy = rule(db, coordinator, origin)
    values = {}
    for field, minimum in (("max_parallel", 1), ("max_depth", 0)):
        value = data.get(field, policy[field] if policy else None)
        values[field] = (
            None if value is None else integer(value, minimum, INTEGER_LIMIT, field)
        )
    db.execute(
        """INSERT INTO coord_scheduling_policies(coordinator, coordinator_directory, max_parallel, max_depth)
           VALUES (?, ?, ?, ?) ON CONFLICT(coordinator, coordinator_directory) DO UPDATE SET
               max_parallel = excluded.max_parallel, max_depth = excluded.max_depth""",
        (coordinator, origin, values["max_parallel"], values["max_depth"]),
    )


def update_task(
    db: sqlite3.Connection, coordinator: str, origin: str, data: dict
) -> None:
    task = db.execute(
        """SELECT * FROM coord_workflow_tasks
           WHERE id = ? AND coordinator = ? AND coordinator_directory = ?""",
        (data["task_id"], coordinator, origin),
    ).fetchone()
    if not task:
        raise NotFound("Coord task not found in this queue")
    action = data["action"]
    if not awaiting_admission(db, task):
        raise Conflict("Only tasks waiting for admission can be paused or prioritized")
    if action == "prioritize":
        value = integer(
            data.get("priority"), -PRIORITY_LIMIT, PRIORITY_LIMIT, "priority"
        )
        db.execute(
            """INSERT INTO coord_task_scheduling(task_id, priority) VALUES (?, ?)
               ON CONFLICT(task_id) DO UPDATE SET priority = excluded.priority""",
            (task["id"], value),
        )
        return
    db.execute(
        """INSERT INTO coord_task_scheduling(task_id, paused) VALUES (?, ?)
           ON CONFLICT(task_id) DO UPDATE SET paused = excluded.paused""",
        (task["id"], action == "pause"),
    )


def status(db: sqlite3.Connection, coordinator: str, origin: str) -> dict:
    policy = rule(db, coordinator, origin)
    rows = db.execute(
        QUEUE
        + """SELECT id, depth, priority, blocked_by FROM waiting
             WHERE coordinator = ? ORDER BY queue_order""",
        (origin, origin, coordinator),
    ).fetchall()
    used = db.execute(
        QUEUE + "SELECT used FROM occupied WHERE coordinator = ?",
        (origin, origin, coordinator),
    ).fetchone()
    occupied_slots = used["used"] if used else 0
    limit = policy["max_parallel"] if policy else None
    available = None if limit is None else max(0, limit - occupied_slots)
    waiting = [dict(row) for row in rows]
    ready = sum(task["blocked_by"] is None for task in waiting)
    stalled_parents = []
    if available == 0:
        stalled_parents = [
            row["parent_id"]
            for row in db.execute(
                QUEUE
                + """SELECT DISTINCT parent.id AS parent_id FROM waiting
                     JOIN coord_workflow_tasks child ON child.id = waiting.id
                     JOIN coord_workflow_tasks parent ON parent.id = child.parent_id
                     WHERE waiting.coordinator = ? AND waiting.blocked_by = 'max_parallel'
                       AND parent.status = 'running' ORDER BY parent.id""",
                (origin, origin, coordinator),
            )
        ]
    return {
        "max_parallel": limit,
        "max_depth": policy["max_depth"] if policy else None,
        "paused": bool(policy and policy["paused"]),
        "occupied_slots": occupied_slots,
        "available_slots": available,
        "recommended_executors": ready if available is None else min(ready, available),
        "waiting": waiting,
        "parents_holding_slots": stalled_parents,
        "hint": "Increase max_parallel to allow a waiting child to start."
        if stalled_parents
        else None,
    }


def command(db: sqlite3.Connection, data: dict) -> dict:
    coordinator = data.get("session")
    if (
        data.get("agent") != "coord-coordinator"
        or not coordinator
        or db.execute(
            "SELECT 1 FROM coord_workflow_tasks WHERE session_id = ?", (coordinator,)
        ).fetchone()
    ):
        raise Forbidden("Only the coordinator can manage the scheduling queue")
    origin = canonical(data["origin"])
    action = data.get("action", "status")
    fields = {
        "status": set(),
        "configure": {"max_parallel", "max_depth"},
        "pause": {"task_id"},
        "resume": {"task_id"},
        "prioritize": {"task_id", "priority"},
    }
    if not isinstance(action, str) or action not in fields:
        raise Invalid("Unknown scheduling action")
    if set(data) - {"session", "agent", "origin", "key", "action"} - fields[action]:
        raise Invalid("Unexpected fields for scheduling action")
    task_id = data.get("task_id")
    if ("task_id" in data or action == "prioritize") and (
        not isinstance(task_id, str) or not task_id.strip()
    ):
        raise Invalid("A task ID is required for this scheduling action")
    if action == "configure":
        configure(db, coordinator, origin, data)
    elif task_id:
        update_task(db, coordinator, origin, data)
    elif action in {"pause", "resume"}:
        db.execute(
            """INSERT INTO coord_scheduling_policies(coordinator, coordinator_directory, paused)
               VALUES (?, ?, ?) ON CONFLICT(coordinator, coordinator_directory) DO UPDATE SET
                   paused = excluded.paused""",
            (coordinator, origin, action == "pause"),
        )
    return status(db, coordinator, origin)
