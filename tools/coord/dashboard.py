"""Read-only views for the Coord panel and OpenCode Desktop."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import TypedDict

import budgets
import experience
import scheduling
from core import Forbidden, Store
from worktrees import canonical

ROW_LIMIT = 100
LINK_LIMIT = 20
TASK_DETAIL_LIMIT = 8_192
VIEWS = frozenset(
    {
        "team",
        "graph",
        "workspaces",
        "history",
        "messages",
        "decisions",
        "resources",
        "architecture",
        "experience",
    }
)
DESKTOP_VIEWS = VIEWS | {"tasks"}

TASK_SCOPE = """(:project IS NULL OR t.coordinator_directory = :project)
    AND (:coordinator IS NULL OR t.coordinator = :coordinator)"""

PROJECTS_SQL = """
    SELECT coordinator_directory AS project FROM coord_workflow_tasks
    UNION
    SELECT coordinator_directory FROM coord_workspaces WHERE coordinator_directory IS NOT NULL
    UNION
    SELECT project_directory FROM coord_decisions
"""

ARCHITECTURE_SQL = """
    SELECT id, project_directory AS project, decision_key, decision, reason,
           components, replaces, reviewed_conflicts, review_note, superseded_by, created_at
    FROM coord_decisions
    WHERE (:project IS NULL OR project_directory = :project)
"""

EXPERIENCE_SQL = f"""
    SELECT x.id, x.lesson, x.project_root AS project, x.role, x.task_id,
           SUBSTR(t.title, 1, 512) AS task_title, x.created_at
    FROM ({experience.LESSONS_SQL}) x
    JOIN coord_workflow_tasks t ON t.id = x.task_id AND t.coordinator_directory = x.project_root
    WHERE t.status = 'accepted'
"""

TASK_ORDER = """
    CASE WHEN t.status IN ('running', 'stopping') THEN 0
         WHEN t.status IN ('accepted', 'cancelled') THEN 2
         ELSE 1 END, t.created_at DESC, t.rowid DESC
"""

DESKTOP_TASK_SQL = f"""
    SELECT t.id, SUBSTR(t.title, 1, 512) AS title, t.role, t.status, t.session_id,
           t.directory, t.branch, t.revision, t.coordinator, p.id AS parent_id,
           CASE WHEN :task IS NULL OR t.id = :task THEN SUBSTR(t.report, 1, :detail_limit) END AS report,
           CASE WHEN :task IS NULL OR t.id = :task THEN SUBSTR(t.error, 1, :detail_limit) END AS error,
           CASE WHEN length(trim(coalesce(t.report, ''))) > 0 THEN 1 ELSE 0 END AS has_report,
           CASE WHEN length(trim(coalesce(t.error, ''))) > 0 THEN 1 ELSE 0 END AS has_error
    FROM coord_workflow_tasks t
    LEFT JOIN coord_workflow_tasks p ON p.id = t.parent_id AND p.coordinator = t.coordinator
        AND p.coordinator_directory = t.coordinator_directory
    WHERE {TASK_SCOPE}
"""

TEAM_SQL = f"""
    SELECT t.id, t.id AS task_id, SUBSTR(t.title, 1, 512) AS task_title,
           t.coordinator_directory AS project, t.role, t.status, t.session_id,
           t.branch, t.directory, t.revision
    FROM coord_workflow_tasks t
    WHERE {TASK_SCOPE}
"""

RESOURCE_SQL = f"""
    SELECT t.id, SUBSTR(t.title, 1, 512) AS title, t.role, t.status, t.session_id,
           t.coordinator_directory AS project
    FROM coord_workflow_tasks t
    WHERE {TASK_SCOPE}
"""

GRAPH_SQL = f"""
    SELECT t.id, SUBSTR(t.title, 1, 512) AS title, t.coordinator_directory AS project,
           t.role, t.status, p.id AS parent_id
    FROM coord_workflow_tasks t
    LEFT JOIN coord_workflow_tasks p ON p.id = t.parent_id AND p.coordinator = t.coordinator
        AND (:project IS NULL OR p.coordinator_directory = :project)
    WHERE {TASK_SCOPE}
"""

GRAPH_LINKS = {
    "dependencies": """
        JOIN coord_workflow_dependencies d ON d.task_id = t.id
        JOIN coord_workflow_tasks related ON related.id = d.dependency_id
            AND related.git_dir = t.git_dir
    """,
    "dependents": """
        JOIN coord_workflow_dependencies d ON d.dependency_id = t.id
        JOIN coord_workflow_tasks related ON related.id = d.task_id
            AND related.git_dir = t.git_dir
    """,
    "children": "JOIN coord_workflow_tasks related ON related.parent_id = t.id",
}

WORKSPACE_SQL = f"""
    SELECT id, SUBSTR(name, 1, 512) AS name, coordinator_directory AS project,
           status, directory, branch, base, created_at, 'worktree' AS kind
    FROM coord_workspaces WHERE (:project IS NULL OR coordinator_directory = :project)
        AND (:coordinator IS NULL OR coordinator = :coordinator)
    UNION ALL
    SELECT 'task:' || id, SUBSTR(title, 1, 512), coordinator_directory, status,
           directory, branch, base, created_at, 'task'
    FROM coord_workflow_tasks t WHERE managed = 1 AND workspace_id IS NULL
        AND {TASK_SCOPE}
    UNION ALL
    SELECT 'original:' || project, NULL, project, 'original', project,
           NULL, NULL, NULL, 'original'
    FROM ({PROJECTS_SQL}) WHERE (:project IS NULL OR project = :project)
"""

MESSAGES_SQL = f"""
    SELECT m.id, t.id AS task_id, SUBSTR(t.title, 1, 512) AS task_title,
           t.coordinator_directory AS project, m.from_address, m.to_address,
           CASE WHEN m.from_address = 'coordinator' THEN 'coord-coordinator'
                ELSE sender.role END AS from_role,
           CASE WHEN m.to_address = 'coordinator' THEN 'coord-coordinator'
                ELSE recipient.role END AS to_role,
           SUBSTR(m.text, 1, 4096) AS text, m.state, m.created_at
    FROM coord_workflow_direct_messages m
    JOIN coord_workflow_tasks t ON t.id = m.task_id AND t.coordinator = m.coordinator
        AND t.git_dir = m.git_dir
    LEFT JOIN coord_workflow_tasks sender ON sender.id = m.from_address
        AND sender.coordinator = t.coordinator AND sender.git_dir = t.git_dir
        AND sender.coordinator_directory = t.coordinator_directory
    LEFT JOIN coord_workflow_tasks recipient ON recipient.id = m.to_address
        AND recipient.coordinator = t.coordinator AND recipient.git_dir = t.git_dir
        AND recipient.coordinator_directory = t.coordinator_directory
    WHERE {TASK_SCOPE}
        AND (m.from_address = 'coordinator' OR sender.id IS NOT NULL)
        AND (m.to_address = t.id OR (m.to_address = 'coordinator' AND m.from_address = t.id))
"""

TIMELINE_SQL = f"""
    WITH scoped AS (
        SELECT t.id, t.coordinator, t.coordinator_directory, t.status, t.revision,
               SUBSTR(t.title, 1, 512) AS task_title, t.created_at
        FROM coord_workflow_tasks t
        WHERE {TASK_SCOPE}
    ), timeline(
        id, task_id, kind, status, previous_status, revision, created_at, seq,
        outcome, review_task_id
    ) AS (
        SELECT 'event:' || e.seq, e.task_id, e.kind, e.status, e.previous_status,
               e.revision, e.created_at, e.seq, NULL, NULL
        FROM coord_workflow_activity e JOIN scoped t ON e.task_id = t.id
        WHERE e.kind NOT IN ('checkpoint', 'acceptance_check')
        UNION ALL
        SELECT 'created:' || t.id, t.id, 'created', NULL, NULL, NULL, t.created_at, 0,
               NULL, NULL
        FROM scoped t
        WHERE NOT EXISTS (
            SELECT 1 FROM coord_workflow_activity WHERE task_id = t.id AND kind = 'created'
        )
        UNION ALL
        SELECT 'terminal:' || t.id, t.id, t.status, t.status, NULL, t.revision, NULL, 0,
               NULL, NULL
        FROM scoped t WHERE t.status IN ('accepted', 'cancelled') AND NOT EXISTS (
            SELECT 1 FROM coord_workflow_activity WHERE task_id = t.id AND kind = t.status
        )
        UNION ALL
        SELECT 'checkpoint:' || p.rowid, p.task_id, 'checkpoint', NULL, NULL, p.revision,
               COALESCE(e.created_at, p.saved_at), COALESCE(e.seq, 0), NULL, NULL
        FROM coord_workflow_checkpoints p JOIN scoped t ON p.task_id = t.id
        LEFT JOIN coord_workflow_activity e ON e.task_id = t.id AND e.kind = 'checkpoint'
            AND e.reference = p.rowid
        UNION ALL
        SELECT 'acceptance:' || r.task_id || ':' || r.revision, r.task_id, 'acceptance_check',
               NULL, NULL, r.revision, e.created_at, COALESCE(e.seq, 0),
               CASE WHEN NOT json_valid(r.outcome) THEN NULL
                    WHEN json_extract(r.outcome, '$.escalated') THEN 'escalated'
                    WHEN json_array_length(r.outcome, '$.issues') > 0 THEN 'returned'
                    WHEN json_array_length(r.outcome, '$.issues') = 0 THEN 'passed'
                    ELSE NULL END,
               reviewer.id
        FROM coord_workflow_acceptance_results r JOIN scoped t ON r.task_id = t.id
        LEFT JOIN coord_workflow_activity e ON e.task_id = t.id
            AND e.kind = 'acceptance_check' AND e.reference = r.rowid
        LEFT JOIN coord_workflow_tasks reviewer ON reviewer.id = r.review_task_id
            AND reviewer.coordinator = t.coordinator
            AND reviewer.coordinator_directory = t.coordinator_directory
    )
    SELECT h.id, h.task_id, t.task_title, t.coordinator_directory AS project,
           h.kind, h.status, h.previous_status, h.revision, h.created_at,
           h.outcome, h.review_task_id
    FROM timeline h JOIN scoped t ON t.id = h.task_id
"""


class ActivityMetadata(TypedDict):
    projects: list[str]
    counts: dict[str, int]


class ActivityRows(TypedDict):
    counts: dict[str, int]
    rows: list[dict[str, object]]
    total: int


class ActivityView(ActivityRows):
    projects: list[str]


class DesktopActivity(ActivityRows):
    project: str


def projects(db: sqlite3.Connection) -> list[str]:
    return [project for (project,) in db.execute(f"{PROJECTS_SQL} ORDER BY project")]


def task_counts(
    db: sqlite3.Connection, project: str | None, coordinator: str | None
) -> dict[str, int]:
    counts = dict.fromkeys(("running", "waiting", "closed"), 0)
    for status, total in db.execute(
        f"""SELECT CASE WHEN status IN ('running', 'stopping') THEN 'running'
                       WHEN status IN ('accepted', 'cancelled') THEN 'closed'
                       ELSE 'waiting' END, COUNT(*)
           FROM coord_workflow_tasks t WHERE {TASK_SCOPE}
           GROUP BY 1""",
        {"project": project, "coordinator": coordinator},
    ):
        counts[status] = total
    return counts


def metadata(db: sqlite3.Connection, project: str | None) -> ActivityMetadata:
    return {"projects": projects(db), "counts": task_counts(db, project, None)}


def graph_links(
    db: sqlite3.Connection, rows: list[dict[str, object]], project: str | None
) -> None:
    selected = json.dumps([row["id"] for row in rows])
    by_id = {str(row["id"]): row for row in rows}
    for key, joins in GRAPH_LINKS.items():
        links: dict[str, list[dict[str, object]]] = {task_id: [] for task_id in by_id}
        for task_id, related_id, title, status in db.execute(
            f"""WITH ranked AS (
                    SELECT t.id AS task_id, related.id,
                           SUBSTR(related.title, 1, 512) AS title, related.status,
                           ROW_NUMBER() OVER (
                               PARTITION BY t.id ORDER BY related.created_at, related.rowid
                           ) AS position
                    FROM json_each(:selected) ids
                    JOIN coord_workflow_tasks t ON t.id = ids.value
                    {joins}
                    WHERE related.coordinator = t.coordinator
                        AND (:project IS NULL OR related.coordinator_directory = :project)
                )
                SELECT task_id, id, title, status FROM ranked
                WHERE position <= :limit ORDER BY task_id, position""",
            {"selected": selected, "project": project, "limit": LINK_LIMIT},
        ):
            links[task_id].append({"id": related_id, "title": title, "status": status})
        for task_id, row in by_id.items():
            row[key] = links[task_id]


def add_schedule(db: sqlite3.Connection, rows: list[dict[str, object]]) -> None:
    by_id = {row["id"]: row for row in rows}
    for origin in {str(row["project"]) for row in rows}:
        blocked = budgets.blocked_scopes(db, origin)
        for task in db.execute(
            scheduling.QUEUE
            + """SELECT s.id, s.coordinator, s.max_parallel, COALESCE(o.used, 0) AS occupied_slots,
                        w.priority, w.blocked_by, w.id IS NOT NULL OR s.status = 'start' AS pending
                 FROM scoped s LEFT JOIN occupied o ON o.coordinator = s.coordinator
                 LEFT JOIN waiting w ON w.id = s.id
                 WHERE s.id IN (SELECT value FROM json_each(?))""",
            (origin, origin, json.dumps(list(by_id))),
        ):
            row = by_id[task["id"]]
            for field in ("max_parallel", "occupied_slots", "priority", "blocked_by"):
                row[field] = task[field]
            if (
                task["pending"]
                and task["coordinator"] in blocked
                and not row["blocked_by"]
            ):
                row["blocked_by"] = "budget"


def add_usage(db: sqlite3.Connection, rows: list[dict[str, object]]) -> None:
    by_task: dict[str, list[dict]] = defaultdict(list)
    for session in db.execute(
        budgets.SESSION_METRICS
        + " WHERE s.task_id IN (SELECT value FROM json_each(?))",
        (json.dumps([row["id"] for row in rows]),),
    ):
        by_task[session["task_id"]].append(dict(session))
    for row in rows:
        sessions = by_task[str(row["id"])]
        row.update(budgets.total(sessions))
        row.update(budgets.coverage(sessions))
        row["observed_models"] = [
            json.loads(model)
            for model in sorted({s["model"] for s in sessions if s["model"]})
        ]
        if row.pop("session_id") and not sessions:
            # Sessions created before usage tracking may have no budget row yet.
            row["assigned_sessions"] = row["unobserved_sessions"] = 1


def activity(
    store: Store, view: str, project: str | None, _task: str | None = None
) -> ActivityView:
    project = canonical(project) if project else None
    with store._conn() as db, db:
        db.execute("BEGIN")
        return {**read_activity(db, view, project), "projects": projects(db)}


def desktop(
    store: Store, view: str, origin: str, session: str, task: str | None
) -> DesktopActivity:
    with store._conn() as db, db:
        db.execute("BEGIN")
        project, coordinator = desktop_scope(db, origin, session)
        return {
            **read_activity(db, view, project, coordinator, task),
            "project": project,
        }


def desktop_scope(db: sqlite3.Connection, origin: str, session: str) -> tuple[str, str]:
    worker = db.execute(
        """SELECT directory, coordinator_directory, coordinator
           FROM coord_workflow_tasks WHERE session_id = ?""",
        (session,),
    ).fetchone()
    if worker is not None:
        if worker["directory"] == origin:
            return worker["coordinator_directory"], worker["coordinator"]
    elif db.execute(
        """SELECT 1 FROM coord_workflow_tasks
           WHERE coordinator_directory = :origin AND coordinator = :session
           UNION ALL
           SELECT 1 FROM coord_workspaces
           WHERE coordinator_directory = :origin AND coordinator = :session
           UNION ALL
           SELECT 1 FROM coord_decisions
           WHERE project_directory = :origin AND coordinator = :session
           LIMIT 1""",
        {"origin": origin, "session": session},
    ).fetchone():
        return origin, session
    raise Forbidden("Coord has no session binding for this directory")


def read_activity(
    db: sqlite3.Connection,
    view: str,
    project: str | None,
    coordinator: str | None = None,
    task: str | None = None,
) -> ActivityRows:
    queries = {
        "tasks": (
            DESKTOP_TASK_SQL,
            f"CASE WHEN t.id = :task THEN 0 ELSE 1 END, {TASK_ORDER}",
        ),
        "team": (TEAM_SQL, TASK_ORDER),
        "resources": (RESOURCE_SQL, TASK_ORDER),
        "graph": (GRAPH_SQL, TASK_ORDER),
        "workspaces": (WORKSPACE_SQL, "project, kind, created_at DESC, id"),
        "messages": (MESSAGES_SQL, "m.seq DESC"),
        "architecture": (
            ARCHITECTURE_SQL,
            "superseded_by IS NOT NULL, created_at DESC, rowid DESC",
        ),
        "experience": (EXPERIENCE_SQL, "x.created_at DESC, x.id DESC"),
        "history": (
            TIMELINE_SQL,
            "julianday(h.created_at) DESC, h.seq DESC, h.id DESC",
        ),
        "decisions": (
            TIMELINE_SQL
            + """
                WHERE h.kind IN ('accepted', 'cancelled', 'revised', 'retried', 'acceptance_check')
            """,
            "julianday(h.created_at) DESC, h.seq DESC, h.id DESC",
        ),
    }
    query, order = queries[view]
    params = {
        "project": project,
        "coordinator": coordinator,
        "task": task,
        "limit": ROW_LIMIT,
        "detail_limit": TASK_DETAIL_LIMIT,
    }
    (total,) = db.execute(f"SELECT COUNT(*) FROM ({query})", params).fetchone()
    rows: list[dict[str, object]] = [
        dict(row)
        for row in db.execute(f"{query} ORDER BY {order} LIMIT :limit", params)
    ]
    if view in {"team", "graph"}:
        add_schedule(db, rows)
    if view == "resources":
        add_usage(db, rows)
        rows.sort(key=lambda row: not row["observed_sessions"])
    if view == "architecture":
        for row in rows:
            for field in ("components", "replaces", "reviewed_conflicts"):
                row[field] = json.loads(str(row[field]))
    if view == "graph" and rows:
        graph_links(db, rows, project)
    if view == "workspaces":
        for row in rows:
            if row["kind"] == "original":
                directory = str(row["directory"])
                row["name"] = Path(directory).name or directory
    return {
        "counts": task_counts(db, project, coordinator),
        "rows": rows,
        "total": total,
    }
