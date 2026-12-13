"""Published Coord lessons and observations from matched task pairs."""

from __future__ import annotations

import json
import sqlite3
from typing import TypedDict

import budgets
from core import Conflict, Forbidden, Invalid, NotFound, iso_now

DOMAIN = "coord-experience"
PREFIX = f"{DOMAIN}:"
MAX_LESSON = 2_000
MAX_SELECTION = 5

LESSONS_SQL = """
SELECT d.id, d.content AS lesson, t.id AS task_id, t.role,
       t.coordinator_directory AS project_root, d.created_at
FROM coord_experience_publications p
JOIN coord_workflow_tasks t ON t.id = p.task_id
JOIN documents d ON d.id = 'coord-experience:' || t.id
WHERE (:project IS NULL OR t.coordinator_directory = :project)
  AND t.status = 'accepted' AND d.domain = 'coord-experience'
  AND typeof(d.content) = 'text' AND length(d.content) BETWEEN 1 AND 2000
  AND CASE WHEN json_valid(d.metadata) THEN
      json_extract(d.metadata, '$.kind') = d.domain
      AND json_extract(d.metadata, '$.task_id') = t.id
      AND json_extract(d.metadata, '$.project_root') = t.coordinator_directory
      AND json_extract(d.metadata, '$.role') = t.role
  END
"""


class Lesson(TypedDict):
    id: str
    lesson: str
    task_id: str
    role: str
    project_root: str
    created_at: str


class Snapshot(TypedDict):
    id: str
    lesson: str


def selection(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_SELECTION:
        raise Invalid(f"experience_ids must be an array of up to {MAX_SELECTION} IDs")
    if any(
        not isinstance(item, str) or not item.startswith(PREFIX) or len(item) > 160
        for item in value
    ):
        raise Invalid("experience_ids must contain published Coord lesson IDs")
    if len(set(value)) != len(value):
        raise Invalid("experience_ids must be distinct")
    return value


def list_lessons(db: sqlite3.Connection, origin: str, limit: int = 50) -> list[Lesson]:
    rows = db.execute(
        LESSONS_SQL + "ORDER BY d.created_at DESC, d.id LIMIT :limit",
        {"project": origin, "limit": limit},
    )
    return [dict(row) for row in rows]


def snapshots(
    db: sqlite3.Connection, origin: str, lesson_ids: list[str]
) -> list[Snapshot]:
    result: list[Snapshot] = []
    for lesson_id in lesson_ids:
        row = db.execute(
            LESSONS_SQL + "AND d.id = :id",
            {"project": origin, "id": lesson_id},
        ).fetchone()
        if row is None:
            raise NotFound("Published lesson not found in the coordinator's project")
        result.append({"id": row["id"], "lesson": row["lesson"]})
    return result


def publish(
    db: sqlite3.Connection, origin: str, coordinator: str, task_id: object, text: object
) -> Lesson:
    if not isinstance(task_id, str) or not task_id:
        raise Invalid("Provide the ID of an accepted task")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > MAX_LESSON:
        raise Invalid(f"Provide an explicit lesson of up to {MAX_LESSON} characters")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise Invalid("Lesson must be valid UTF-8") from error
    lesson = text.strip()
    task = db.execute(
        """SELECT role, status FROM coord_workflow_tasks
           WHERE id = ? AND coordinator_directory = ? AND coordinator = ?""",
        (task_id, origin, coordinator),
    ).fetchone()
    if task is None:
        raise NotFound("Task is outside this coordinator session's scope")
    if task["status"] != "accepted":
        raise Conflict("Accept the task before publishing a lesson")
    lesson_id = PREFIX + task_id
    saved = db.execute(
        LESSONS_SQL + "AND d.id = :id", {"project": origin, "id": lesson_id}
    ).fetchone()
    if saved is not None and saved["lesson"] == lesson:
        return dict(saved)
    if db.execute("SELECT 1 FROM documents WHERE id = ?", (lesson_id,)).fetchone():
        raise Conflict("A document with this lesson ID already exists")
    if db.execute(
        "SELECT 1 FROM coord_experience_publications WHERE task_id = ?", (task_id,)
    ).fetchone():
        raise Conflict("The published lesson is missing from AgentDB")
    entry: Lesson = {
        "id": lesson_id,
        "lesson": lesson,
        "task_id": task_id,
        "role": task["role"],
        "project_root": origin,
        "created_at": iso_now(),
    }
    metadata = {field: entry[field] for field in ("task_id", "role", "project_root")}
    db.execute(
        """INSERT INTO documents (id, domain, content, metadata, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (
            lesson_id,
            DOMAIN,
            lesson,
            json.dumps({"kind": DOMAIN, **metadata}),
            entry["created_at"],
        ),
    )
    db.execute("INSERT INTO coord_experience_publications VALUES (?)", (task_id,))
    return entry


def register_trial(
    db: sqlite3.Connection, task_id: str, origin: str, coordinator: str
) -> None:
    limits = budgets.limits_for(db, origin, coordinator)
    db.execute(
        "INSERT INTO coord_experience_trials (task_id, budget_limits) VALUES (?, ?)",
        (task_id, json.dumps(limits, sort_keys=True)),
    )


def acknowledge(
    db: sqlite3.Connection,
    task: dict,
    revision: int,
    session: object,
    experience_ids: object,
) -> None:
    expected = json.loads(task["brief"]).get("experience")
    if expected is None or selection(experience_ids) != [
        entry["id"] for entry in expected
    ]:
        raise Invalid("Prompt acknowledgement must match the selected experience")
    if revision != task["revision"] or not task["session_id"]:
        return
    if task["session_id"] != session:
        raise Forbidden("The acknowledgement must match the assigned worker session")
    db.execute(
        """UPDATE coord_experience_trials SET delivered_at = COALESCE(delivered_at, ?)
           WHERE task_id = ?""",
        (iso_now(), task["id"]),
    )


def conditions(
    db: sqlite3.Connection, task: sqlite3.Row, brief: dict
) -> dict[str, object]:
    policy = db.execute(
        """SELECT checks, require_independent_review, max_acceptance_returns
           FROM coord_workflow_acceptance WHERE task_id = ?""",
        (task["id"],),
    ).fetchone()
    dependencies = db.execute(
        """SELECT dependency_id FROM coord_workflow_dependencies
           WHERE task_id = ? ORDER BY dependency_id""",
        (task["id"],),
    )
    return {
        "repository": task["git_dir"],
        "base_commit": task["base_commit"],
        "role": task["role"],
        "title": task["title"],
        "brief": {
            key: value
            for key, value in brief.items()
            if key not in {"model", "experience"}
        },
        "acceptance_policy": tuple(policy) if policy else None,
        "dependencies": tuple(row["dependency_id"] for row in dependencies),
        "budget_limits_at_creation": task["budget_limits"],
    }


def observation(db: sqlite3.Connection, task: sqlite3.Row) -> dict:
    sessions = [
        dict(row)
        for row in db.execute(
            budgets.SESSION_METRICS + " WHERE s.task_id = ?", (task["id"],)
        )
    ]
    usage = budgets.task_usage(task, sessions)
    timed = db.execute(
        """SELECT COUNT(DISTINCT e.session_id) FROM coord_budget_executions e
           JOIN coord_budget_sessions s ON s.session_id = e.session_id
           WHERE s.task_id = ? AND e.finished = 1""",
        (task["id"],),
    ).fetchone()[0]
    activity = dict(
        db.execute(
            """SELECT kind, COUNT(*) FROM coord_workflow_activity
               WHERE task_id = ? AND kind IN ('created', 'revised', 'retried') GROUP BY kind""",
            (task["id"],),
        )
    )
    assigned = usage["assigned_sessions"]
    fully_sampled = (
        assigned > 0
        and not usage["unobserved_sessions"]
        and not usage["unavailable_sessions"]
    )
    return {
        "task_id": task["id"],
        "rework_count": activity.get("revised", 0) if activity.get("created") else None,
        "retry_count": activity.get("retried", 0) if activity.get("created") else None,
        "replacement_sessions": max(0, assigned - 1) if assigned else None,
        "active_ms": usage["active_ms"]
        if fully_sampled and timed == assigned and not usage["unfinished_windows"]
        else None,
        "cost_usd": usage["cost_usd"] if fully_sampled else None,
        "requested_model": usage["requested_model"],
        "observed_models": usage["observed_models"],
        "mixed_models": usage["mixed_models"],
        "unidentified_sessions": sum(not row["model"] for row in sessions),
        "usage_coverage": {
            **budgets.coverage(sessions),
            "sessions_with_finished_windows": timed,
        },
        "observed_subtotals": {
            field: usage[field] for field in ("active_ms", "cost_usd")
        },
    }


def compare(
    db: sqlite3.Connection, origin: str, with_id: object, without_id: object
) -> dict:
    if (
        not all(isinstance(value, str) and value for value in (with_id, without_id))
        or with_id == without_id
    ):
        raise Invalid("Provide two distinct task IDs, with_task_id and without_task_id")
    tasks = []
    for task_id in (with_id, without_id):
        row = db.execute(
            """SELECT t.*, x.budget_limits, x.delivered_at
               FROM coord_workflow_tasks t LEFT JOIN coord_experience_trials x ON x.task_id = t.id
               WHERE t.id = ? AND t.coordinator_directory = ?""",
            (task_id, origin),
        ).fetchone()
        if row is None:
            raise NotFound("Comparison task is outside the coordinator's project")
        tasks.append(row)
    briefs = [json.loads(task["brief"]) for task in tasks]
    usages = [observation(db, task) for task in tasks]
    factors = []
    for has_experience, task, brief, usage in zip(
        (True, False), tasks, briefs, usages, strict=True
    ):
        used = brief.get("experience")
        usage["experience_ids"] = (
            None if used is None else [entry["id"] for entry in used]
        )
        usage["prompt_delivered_at"] = task["delivered_at"]
        usage["base_commit"] = task["base_commit"]
        usage["status"] = task["status"]
        if used is None or bool(used) != has_experience or not task["delivered_at"]:
            factors.append({"field": "experience_delivery", "task_id": task["id"]})
        if task["status"] != "accepted":
            factors.append({"field": "acceptance_status", "task_id": task["id"]})
        if not task["base_commit"] or task["parent_id"]:
            factors.append({"field": "independent_worktree", "task_id": task["id"]})
        if (
            usage["mixed_models"]
            or usage["unidentified_sessions"]
            or not usage["observed_models"]
        ):
            factors.append({"field": "model_coverage", "task_id": task["id"]})
    left, right = (
        conditions(db, task, brief) for task, brief in zip(tasks, briefs, strict=True)
    )
    factors.extend({"field": field} for field in left if left[field] != right[field])
    with_usage, without_usage = usages
    factors.extend(
        {"field": field}
        for field in ("requested_model", "observed_models")
        if with_usage[field] != without_usage[field]
    )
    delta = {
        field: with_usage[field] - without_usage[field]
        if not factors
        and with_usage[field] is not None
        and without_usage[field] is not None
        else None
        for field in ("rework_count", "active_ms", "cost_usd")
    }
    return {
        "with_experience": with_usage,
        "without_experience": without_usage,
        "comparable": not factors,
        "differences": factors,
        "delta_with_minus_without": delta,
        "measurement": {
            **budgets.MEASUREMENT,
            "rework_count": "Recorded manual and automatic returns for revision.",
            "retry_count": "Recorded retries after failure.",
            "comparison": "Descriptive comparison of one pair. Null deltas indicate unmatched conditions or missing measurements.",
        },
    }


def require_coordinator(db: sqlite3.Connection, data: dict) -> None:
    if data.get("agent") != "coord-coordinator" or not data.get("session"):
        raise Forbidden("Only the coordinator's primary session can manage experience")
    if db.execute(
        "SELECT 1 FROM coord_budget_sessions WHERE session_id = ?", (data["session"],)
    ).fetchone():
        raise Forbidden("Worker sessions cannot manage experience")


def command(db: sqlite3.Connection, origin: str, data: dict) -> dict:
    require_coordinator(db, data)
    match data.get("action"):
        case "save":
            return {
                "lesson": publish(
                    db, origin, data["session"], data.get("task_id"), data.get("lesson")
                )
            }
        case "list":
            limit = data.get("limit", 20)
            if type(limit) is not int or not 1 <= limit <= 100:
                raise Invalid("limit must be an integer from 1 to 100")
            return {"project_root": origin, "lessons": list_lessons(db, origin, limit)}
        case "compare":
            return compare(
                db, origin, data.get("with_task_id"), data.get("without_task_id")
            )
        case _:
            raise Invalid("Unknown experience action")
