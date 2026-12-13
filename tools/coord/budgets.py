"""Observed OpenCode session usage and launch limits for Coord delegations."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import defaultdict

from core import Conflict, Forbidden, Invalid, NotFound

TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
LIMIT_FIELDS = ("tokens", "cost_usd", "active_ms")
MAX_COUNTER = 2**53 - 1
SESSION_METRICS = """SELECT s.*,
                      COALESCE((SELECT SUM(duration_ms) FROM coord_budget_executions e
                                WHERE e.session_id = s.session_id), 0) AS active_ms,
                      (SELECT COUNT(*) FROM coord_budget_executions e
                       WHERE e.session_id = s.session_id AND finished = 0) AS open_observations
                   FROM coord_budget_sessions s"""
SESSION_USAGE = (
    SESSION_METRICS
    + """
                   JOIN coord_workflow_tasks t ON t.id = s.task_id
                   WHERE t.coordinator_directory = ? AND t.coordinator = ?"""
)
MEASUREMENT = {
    "source": "OpenCode 2.5.1 session.get",
    "scope": "Assigned Coord worker sessions, including replaced workers. Excludes the coordinator chat and native OpenCode subagents.",
    "tokens": "Sum of input, output, reasoning, cache read and cache write counters.",
    "cost_usd": "OpenCode's reported USD estimate. Providers may report zero or omit charges.",
    "active_ms": "Sum of observed execution windows, including tool work and overlapping parallel executions. An unfinished window uses the last observation. Earlier or missed executions can be undercounted.",
    "limits": "Cumulative per coordinator session and origin. Starts are gated by observed usage. In-flight work can exceed the limit.",
    "model": "Session model observed at sampling time. Intermediate model changes can be missed.",
}


def counter(value: object, field: str, *, fractional: bool = False) -> int | float:
    allowed = (int, float) if fractional else (int,)
    if type(value) not in allowed or not 0 <= value <= MAX_COUNTER:
        raise Invalid(
            f"{field} must be a nonnegative {'number' if fractional else 'integer'}"
        )
    return value


def model_ref(value: object, *, observed: bool = False) -> dict[str, str] | None:
    if value is None:
        return None
    fields = {"provider_id", "id"}
    optional = {"variant"} if observed else set()
    if (
        not isinstance(value, dict)
        or not fields <= value.keys() <= fields | optional
        or any(
            not isinstance(part, str) or not part.strip() or len(part) > 256
            for part in value.values()
        )
    ):
        raise Invalid("Model requires provider_id and id")
    return value


def remember(db: sqlite3.Connection, task_id: str, session_id: str) -> None:
    db.execute(
        "INSERT INTO coord_budget_sessions (session_id, task_id) VALUES (?,?) ON CONFLICT DO NOTHING",
        (session_id, task_id),
    )


def watch(db: sqlite3.Connection, origin: str, coordinator: str | None) -> list[str]:
    # Existing installations may already have active tasks when budgets are added.
    return [
        row[0]
        for row in db.execute(
            """SELECT t.session_id FROM coord_workflow_tasks t
               LEFT JOIN coord_budget_sessions s ON s.session_id = t.session_id
               WHERE t.session_id IS NOT NULL AND t.coordinator_directory = ?
                 AND (? IS NULL OR t.coordinator = ?)
                 AND (t.status IN ('start','running','stopping','failed','reported')
                      OR s.sampled_at IS NULL AND COALESCE(s.unavailable, 0) = 0)
                 AND (? IS NOT NULL OR EXISTS (
                     SELECT 1 FROM coord_budget_limits b WHERE b.origin = t.coordinator_directory
                     AND b.coordinator = t.coordinator
                     AND (b.tokens IS NOT NULL OR b.cost_usd IS NOT NULL OR b.active_ms IS NOT NULL)))
               ORDER BY t.rowid""",
            (origin, coordinator, coordinator, coordinator),
        )
    ]


def record(db: sqlite3.Connection, origin: str, sample: dict) -> bool:
    session_id = sample["session_id"]
    row = db.execute(
        """SELECT id FROM coord_workflow_tasks WHERE (coordinator_directory = ? OR directory = ?) AND
           (session_id = ? OR id = (SELECT task_id FROM coord_budget_sessions WHERE session_id = ?))""",
        (origin, origin, session_id, session_id),
    ).fetchone()
    if row is None:
        return False
    remember(db, row["id"], session_id)
    if sample.get("unavailable") is True:
        db.execute(
            "UPDATE coord_budget_sessions SET unavailable = 1 WHERE session_id = ?",
            (session_id,),
        )
        return True
    at = counter(sample.get("sampled_at"), "sampled_at")
    model = model_ref(sample.get("model"), observed=True)
    encoded_model = json.dumps(model, sort_keys=True) if model else None
    counters = [counter(sample.get(field), field) for field in TOKEN_FIELDS]
    cost = counter(sample.get("cost_usd"), "cost_usd", fractional=True)
    db.execute(
        """UPDATE coord_budget_sessions SET
               sampled_at = MAX(COALESCE(sampled_at, 0), ?), unavailable = 0,
               input_tokens = MAX(input_tokens, ?), output_tokens = MAX(output_tokens, ?),
               reasoning_tokens = MAX(reasoning_tokens, ?), cache_read_tokens = MAX(cache_read_tokens, ?),
               cache_write_tokens = MAX(cache_write_tokens, ?), cost_usd = MAX(cost_usd, ?),
               mixed_model = (mixed_model OR model IS NOT NULL AND ? IS NOT NULL AND model <> ?),
               model = COALESCE(model, ?)
           WHERE session_id = ?""",
        (at, *counters, cost, encoded_model, encoded_model, encoded_model, session_id),
    )
    start = sample.get("busy_at")
    if start is not None:
        start = counter(start, "busy_at")
        idle = sample.get("idle_at")
        idle = counter(idle, "idle_at") if idle is not None else None
        finished = idle is not None and idle >= start
        duration = max(0, (idle if finished else at) - start)
        db.execute(
            """INSERT INTO coord_budget_executions VALUES (?,?,?,?)
               ON CONFLICT (session_id, started_at) DO UPDATE SET
                   duration_ms = CASE WHEN excluded.finished THEN excluded.duration_ms
                                      ELSE MAX(duration_ms, excluded.duration_ms) END,
                   finished = excluded.finished
               WHERE coord_budget_executions.finished = 0""",
            (session_id, start, duration, finished),
        )
    return True


def total(sessions: list[dict] | list[sqlite3.Row]) -> dict:
    totals = {field: sum(row[field] for row in sessions) for field in TOKEN_FIELDS}
    return {
        **totals,
        "tokens": sum(totals.values()),
        "cost_usd": math.fsum(row["cost_usd"] for row in sessions),
        "active_ms": sum(row["active_ms"] for row in sessions),
    }


def limits_for(db: sqlite3.Connection, origin: str, coordinator: str) -> dict:
    row = db.execute(
        "SELECT tokens, cost_usd, active_ms FROM coord_budget_limits WHERE origin = ? AND coordinator = ?",
        (origin, coordinator),
    ).fetchone()
    return dict(row) if row else dict.fromkeys(LIMIT_FIELDS)


def configured(db: sqlite3.Connection, coordinator: str, origin: str) -> bool:
    return any(
        value is not None for value in limits_for(db, origin, coordinator).values()
    )


def exhaustion(limits: dict, usage: dict) -> list[str]:
    return [
        field
        for field in LIMIT_FIELDS
        if limits[field] is not None and usage[field] >= limits[field]
    ]


def blocked_scopes(db: sqlite3.Connection, origin: str) -> dict[str, list[str]]:
    blocked = {}
    for row in db.execute(
        "SELECT * FROM coord_budget_limits WHERE origin = ?", (origin,)
    ):
        coordinator = row["coordinator"]
        exhausted = exhaustion(
            dict(row), total(list(db.execute(SESSION_USAGE, (origin, coordinator))))
        )
        if exhausted:
            blocked[coordinator] = exhausted
    return blocked


def require_available(db: sqlite3.Connection, task: dict) -> None:
    origin, coordinator = task["coordinator_directory"], task["coordinator"]
    limits = limits_for(db, origin, coordinator)
    if all(value is None for value in limits.values()):
        return
    exhausted = exhaustion(
        limits, total(list(db.execute(SESSION_USAGE, (origin, coordinator))))
    )
    if exhausted:
        raise Conflict(f"Coord budget exhausted: {', '.join(exhausted)}")


def compare(db: sqlite3.Connection, by_id: dict, comparisons: object) -> list[dict]:
    if (
        not isinstance(comparisons, list)
        or not 2 <= len(comparisons) <= 10
        or any(not isinstance(task_id, str) for task_id in comparisons)
        or len(set(comparisons)) != len(comparisons)
    ):
        raise Invalid("Compare requires 2–10 distinct task IDs")
    baseline = None
    result = []
    for task_id in comparisons:
        if task_id not in by_id:
            raise NotFound("Comparison task is outside this coordinator's scope")
        task, usage = by_id[task_id]
        if not task["base_commit"] or task["parent_id"]:
            raise Invalid("Compare root tasks created in separate Coord worktrees")
        brief = json.loads(task["brief"])
        brief.pop("model", None)
        policy = db.execute(
            """SELECT checks, require_independent_review, max_acceptance_returns
               FROM coord_workflow_acceptance WHERE task_id = ?""",
            (task_id,),
        ).fetchone()
        dependencies = db.execute(
            "SELECT dependency_id FROM coord_workflow_dependencies WHERE task_id = ? ORDER BY dependency_id",
            (task_id,),
        )
        signature = (
            task["git_dir"],
            task["base_commit"],
            task["role"],
            task["title"],
            brief,
            tuple(policy) if policy else None,
            tuple(dependencies),
        )
        if baseline is not None and signature != baseline:
            raise Invalid(
                "Compare tasks with the same repository, base commit, role, brief, acceptance and dependencies"
            )
        baseline = signature
        result.append(usage)
    return result


def report(db: sqlite3.Connection, origin: str, data: dict) -> dict:
    if data.get("agent") != "coord-coordinator":
        raise Forbidden("Only the coordinator can inspect or change the budget")
    coordinator = data["session"]
    limits = limits_for(db, origin, coordinator)
    if "limits" in data:
        changes = data["limits"]
        if (
            not isinstance(changes, dict)
            or not changes
            or changes.keys() - limits.keys()
        ):
            raise Invalid("Limits must set tokens, cost_usd or active_ms")
        limits.update(
            {
                field: counter(value, field, fractional=field == "cost_usd")
                if value is not None
                else None
                for field, value in changes.items()
            }
        )
        if any(value is not None for value in limits.values()):
            db.execute(
                """INSERT INTO coord_budget_limits (coordinator, origin, tokens, cost_usd, active_ms)
                   VALUES (?,?,?,?,?) ON CONFLICT (coordinator, origin) DO UPDATE SET
                   tokens = excluded.tokens, cost_usd = excluded.cost_usd, active_ms = excluded.active_ms""",
                (coordinator, origin, *(limits[field] for field in LIMIT_FIELDS)),
            )
        else:
            db.execute(
                "DELETE FROM coord_budget_limits WHERE coordinator = ? AND origin = ?",
                (coordinator, origin),
            )
    for row in db.execute(
        """SELECT id, session_id FROM coord_workflow_tasks
           WHERE coordinator_directory = ? AND coordinator = ? AND session_id IS NOT NULL""",
        (origin, coordinator),
    ):
        remember(db, row["id"], row["session_id"])
    sessions = [dict(row) for row in db.execute(SESSION_USAGE, (origin, coordinator))]
    by_task = defaultdict(list)
    for session in sessions:
        by_task[session["task_id"]].append(session)
    by_id, by_role = {}, defaultdict(list)
    for task in db.execute(
        "SELECT * FROM coord_workflow_tasks WHERE coordinator_directory = ? AND coordinator = ? ORDER BY rowid",
        (origin, coordinator),
    ):
        assigned = by_task[task["id"]]
        by_role[task["role"]].extend(assigned)
        usage = task_usage(task, assigned)
        by_id[task["id"]] = (task, usage)
    task_id = data.get("task_id")
    if task_id is not None and task_id not in by_id:
        raise NotFound("Task is outside this coordinator's scope")
    usage = total(sessions)
    result = {
        "limits": limits,
        "exhausted": exhaustion(limits, usage),
        "total": usage,
        "by_role": {role: total(rows) for role, rows in by_role.items()},
        "measurement": MEASUREMENT,
        "coverage": coverage(sessions),
    }
    if "compare" in data:
        result["comparison"] = compare(db, by_id, data["compare"])
    elif task_id is not None:
        result["task"] = by_id[task_id][1]
    else:
        result["tasks"] = [usage for _, usage in by_id.values()]
    return result


def coverage(sessions: list[dict]) -> dict:
    return {
        "assigned_sessions": len(sessions),
        "observed_sessions": sum(row["sampled_at"] is not None for row in sessions),
        "unobserved_sessions": sum(row["sampled_at"] is None for row in sessions),
        "unavailable_sessions": sum(row["unavailable"] for row in sessions),
        "unfinished_windows": sum(row["open_observations"] for row in sessions),
        "latest_sample_at_ms": max(
            (row["sampled_at"] or 0 for row in sessions), default=0
        )
        or None,
    }


def task_usage(task: sqlite3.Row, sessions: list[dict]) -> dict:
    models = sorted({row["model"] for row in sessions if row["model"]})
    return {
        "id": task["id"],
        "title": task["title"],
        "role": task["role"],
        "status": task["status"],
        "revision": task["revision"],
        "base_commit": task["base_commit"],
        "requested_model": json.loads(task["brief"]).get("model"),
        "observed_models": [json.loads(model) for model in models],
        "mixed_models": len(models) > 1 or any(row["mixed_model"] for row in sessions),
        **total(sessions),
        **coverage(sessions),
    }
