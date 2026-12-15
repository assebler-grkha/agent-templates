"""Retryable cleanup of closed Coord allocations."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from core import Conflict, now_ts
from resources import policy, remove_artifacts

if TYPE_CHECKING:
    from workflow import Workflow


def record(
    flow: Workflow, allocation_id: str, kind: str, cleanup: Callable[[], object]
) -> None:
    artifact_bytes = None
    try:
        result = cleanup()
        if kind == "artifacts" and isinstance(result, int):
            artifact_bytes = result
        outcome, detail = "removed", None
    except (Conflict, OSError, subprocess.SubprocessError) as exc:
        outcome, detail = "blocked", str(exc)[:400]
    with flow.transaction() as db:
        db.execute(
            """INSERT INTO coord_resource_cleanup (allocation_id,kind,attempted_at,outcome,detail,artifact_bytes)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(allocation_id,kind) DO UPDATE SET
                 attempted_at=excluded.attempted_at, outcome=excluded.outcome,
                 detail=excluded.detail, artifact_bytes=excluded.artifact_bytes""",
            (allocation_id, kind, now_ts(), outcome, detail, artifact_bytes),
        )
        if kind == "artifacts" and outcome == "removed":
            db.execute(
                "UPDATE coord_resource_artifacts SET cleaned = 1 WHERE task_id = ?",
                (allocation_id,),
            )


TERMINAL = """
   WITH closed AS (
       SELECT t.id, t.coordinator, t.managed
       FROM coord_workflow_tasks t WHERE t.status IN ('accepted','cancelled')
       AND NOT EXISTS (
           SELECT 1 FROM coord_workflow_activity a WHERE a.task_id = t.id
           AND julianday(a.created_at) > julianday('now', ?)
       )
   )
"""


def sweep(flow: Workflow) -> None:
    config = policy(flow.worktrees)
    if not config or not config.cleanup:
        return
    cutoff = now_ts() - 60
    grace = f"-{config.cleanup_grace_seconds} seconds"
    with flow.store._conn() as db:
        artifacts = db.execute(
            TERMINAL
            + """
            SELECT c.id, a.directory, a.root FROM closed c JOIN coord_resource_artifacts a ON a.task_id = c.id
            LEFT JOIN coord_resource_cleanup g ON g.allocation_id = c.id AND g.kind = 'artifacts'
            WHERE NOT a.cleaned AND COALESCE(g.attempted_at,0) < ?
            ORDER BY COALESCE(g.attempted_at,0), c.id LIMIT 2
            """,
            (grace, cutoff),
        ).fetchall()
        worktrees = db.execute(
            TERMINAL
            + """
            SELECT c.id, c.coordinator FROM closed c
            LEFT JOIN coord_resource_cleanup g ON g.allocation_id = c.id AND g.kind = 'task'
            WHERE c.managed AND COALESCE(g.attempted_at,0) < ?
            ORDER BY COALESCE(g.attempted_at,0), c.id LIMIT 1
            """,
            (grace, cutoff),
        ).fetchall()
        named = (
            db.execute(
                """
            SELECT w.id, w.coordinator FROM coord_workspaces w
            LEFT JOIN coord_resource_cleanup g ON g.allocation_id = w.id AND g.kind = 'workspace'
            WHERE w.status = 'ready' AND julianday(w.created_at) <= julianday('now', ?)
            AND COALESCE(g.attempted_at,0) < ?
            ORDER BY COALESCE(g.attempted_at,0), w.id LIMIT 1
            """,
                (f"-{config.idle_workspace_seconds} seconds", cutoff),
            ).fetchall()
            if config.idle_workspace_seconds
            else []
        )

    # State is durable. Filesystem work can finish before SQLite commits; the
    # next pass treats an absent artifact as completed. On failure it retries.
    for row in artifacts:
        record(
            flow,
            row["id"],
            "artifacts",
            lambda row=row: remove_artifacts(
                Path(row["directory"]), row["id"], Path(row["root"])
            ),
        )
    for row in worktrees:
        record(
            flow,
            row["id"],
            "task",
            lambda row=row: flow.cleanup(row["id"], row["coordinator"]),
        )
    for row in named:
        record(
            flow,
            row["id"],
            "workspace",
            lambda row=row: flow.workspaces.remove(
                {
                    "id": row["id"],
                    "session": row["coordinator"],
                    "agent": "coord-coordinator",
                },
                idle_seconds=config.idle_workspace_seconds,
            ),
        )
