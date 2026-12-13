"""Durable delegation between primary sessions of the OpenCode plugin."""

from __future__ import annotations

import hashlib
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from core import Conflict, Forbidden, Invalid, NotFound, Store, iso_now, new_id, now_ts
from workspaces import WorkspaceManager, active_checkout_tasks, workspace_for_task
from worktrees import allocation, canonical, checkout, prepare_worktree, remove_worktree

# A test runner may generate files even when its task is verification only.
ROLES = {
    "coord-builder": True,
    "coord-tester": True,
    "coord-reviewer": False,
    "coord-researcher": False,
}


class Workflow:
    def __init__(self, store: Store, worktrees: Path) -> None:
        self.store = store
        self.worktrees = worktrees
        self.workspaces = WorkspaceManager(worktrees, self.transaction)

    @contextmanager
    def transaction(self) -> Iterator:
        with self.store._conn() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def task(db, task_id: str) -> dict:
        row = db.execute(
            "SELECT * FROM coord_workflow_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Coord task not found")
        return dict(row)

    @staticmethod
    def check_revision(task: dict, revision: int) -> None:
        if revision != task["revision"]:
            raise Conflict(
                f"Task is now on revision {task['revision']}. Read the current task before acting."
            )

    @staticmethod
    def has_open_children(db, task_id: str) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM coord_workflow_tasks WHERE parent_id = ? AND status NOT IN ('accepted','cancelled')",
                (task_id,),
            ).fetchone()
            is not None
        )

    @staticmethod
    def latest_checkpoint(db, task_id: str, revision: int | None = None) -> dict | None:
        row = db.execute(
            """SELECT revision, progress, next_step, saved_at
               FROM coord_workflow_checkpoints WHERE task_id = ?
               AND (? IS NULL OR revision = ?) ORDER BY rowid DESC LIMIT 1""",
            (task_id, revision, revision),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def recovery(db, task_id: str) -> dict:
        row = db.execute(
            "SELECT * FROM coord_workflow_recovery WHERE task_id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row else {}

    def checkpoint(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            if task["session_id"] != data["session"] or task["role"] != data["agent"]:
                raise Forbidden("Only the assigned primary session can checkpoint")
            revision = data.get("revision")
            if type(revision) is not int:
                raise Invalid("An integer revision is required")
            self.check_revision(task, revision)
            if task["status"] != "running":
                raise Conflict("Only a running task can be checkpointed")
            fields = (data.get("key"), data.get("progress"), data.get("next_step"))
            if not all(isinstance(value, str) and value.strip() for value in fields):
                raise Invalid("Checkpoint progress and next step are required")
            key, progress, next_step = (value.strip() for value in fields)
            db.execute(
                """INSERT INTO coord_workflow_checkpoints
                   (task_id, request_key, revision, progress, next_step, saved_at)
                   VALUES (?,?,?,?,?,?) ON CONFLICT (task_id, request_key) DO NOTHING""",
                (task["id"], key, revision, progress, next_step, iso_now()),
            )
            point = dict(
                db.execute(
                    """SELECT revision, progress, next_step, saved_at
                       FROM coord_workflow_checkpoints WHERE task_id = ? AND request_key = ?""",
                    (task["id"], key),
                ).fetchone()
            )
            if (point["revision"], point["progress"], point["next_step"]) != (
                revision,
                progress,
                next_step,
            ):
                raise Conflict(
                    "Checkpoint request was already saved with different data"
                )
            return {"id": task["id"], "checkpoint": point}

    def create(self, data: dict) -> dict:
        role = data.get("role")
        if role not in ROLES:
            raise Invalid("Unknown Coord role")
        title = data.get("title", "").strip()
        if (
            not title
            or not data.get("description", "").strip()
            or not data.get("acceptance", "").strip()
        ):
            raise Invalid("Title, description and acceptance criteria are required")
        writable = ROLES[role]
        mode = data.get("worktree", False)
        with self.transaction() as db:
            existing = db.execute(
                "SELECT * FROM coord_workflow_tasks WHERE request_key = ?",
                (data["key"],),
            ).fetchone()
            if existing:
                return dict(existing)
            requester = data["session"]
            parent = db.execute(
                "SELECT * FROM coord_workflow_tasks WHERE session_id = ?", (requester,)
            ).fetchone()
            if not parent and data["agent"] != "coord-coordinator":
                raise Forbidden(
                    "Select the Coord coordinator or delegate from a running Coord task"
                )
            if parent and (
                parent["status"] != "running" or parent["role"] != data["agent"]
            ):
                raise Forbidden(
                    "Only the active primary role can delegate from its task"
                )
            if parent and parent["role"] == role:
                raise Invalid("Delegate to a different Coord role")
            coordinator = parent["coordinator"] if parent else requester
            directory, repository, git_dir, branch, workspace_id = workspace_for_task(
                db, data, coordinator
            )
            if parent and parent["git_dir"] != git_dir:
                raise Forbidden("A delegated task must stay in the same Git repository")
            if not branch and (mode or writable):
                raise Conflict("Choose a checkout on a local branch")
            base = data.get("base") or branch
            task_id = new_id("task")
            base_commit = None
            if mode:
                directory, branch, base_commit = allocation(
                    self.worktrees, task_id, repository, base
                )
                workspace_id = None
            else:
                active = active_checkout_tasks(
                    db, repository, git_dir, branch, writable
                )
                if active:
                    raise Conflict(
                        f"Checkout or branch is reserved by {active[0]['id']}. Choose a separate worktree."
                    )
            coord_dir = (
                parent["coordinator_directory"] if parent else canonical(data["origin"])
            )
            brief = json.dumps(
                {
                    field: data.get(field, "")
                    for field in ("description", "context", "rules", "acceptance")
                },
                ensure_ascii=False,
            )
            db.execute(
                """INSERT INTO coord_workflow_tasks
                   (id, request_key, coordinator, requester, coordinator_directory, parent_id, workspace_id,
                    role, title, brief, repository, directory, git_dir, branch, base, base_commit, managed,
                    writable, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    data["key"],
                    coordinator,
                    requester,
                    coord_dir,
                    parent["id"] if parent else None,
                    workspace_id,
                    role,
                    title,
                    brief,
                    directory if mode else repository,
                    directory,
                    git_dir,
                    branch,
                    base,
                    base_commit,
                    int(mode),
                    int(writable),
                    "queued",
                    iso_now(),
                ),
            )
            return self.task(db, task_id)

    def dispatch(self, origin: str) -> dict:
        with self.transaction() as db:
            row = db.execute(
                """SELECT * FROM coord_workflow_tasks WHERE coordinator_directory = ? AND
                   (status IN ('queued', 'creating', 'start') OR (status = 'running' AND initial_sent = 0))
                   ORDER BY CASE status WHEN 'queued' THEN 1 ELSE 0 END, rowid LIMIT 1""",
                (canonical(origin),),
            ).fetchone()
            if not row:
                return {"task": None}
            task = dict(row)
            recovery = self.recovery(db, task["id"])
            checkpoint_revision = recovery.get("checkpoint_revision")
            if checkpoint_revision is not None:
                task["checkpoint"] = self.latest_checkpoint(
                    db, task["id"], checkpoint_revision
                )
            task["session_generation"] = recovery.get("session_generation", 1)
            task["revision_text"] = recovery.get("revision_text")
            if task["status"] == "queued":
                try:
                    if task["managed"] and not recovery.get("replaced_session"):
                        prepare_worktree(self.worktrees, task)
                    if checkout(task["directory"]) != (
                        task["repository"],
                        task["git_dir"],
                        task["branch"],
                    ):
                        raise Conflict(
                            "The selected checkout or branch changed before dispatch"
                        )
                except (Conflict, subprocess.TimeoutExpired) as error:
                    self.fail(db, task, str(error))
                    return {"task": None}
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'creating' WHERE id = ?",
                    (task["id"],),
                )
                return {"task": task}
            if task["status"] == "creating":
                return {"task": task}
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'running' WHERE id = ?",
                (task["id"],),
            )
            return {"task": task}

    def bound(self, task_id: str, session: str, revision: int | None = None) -> dict:
        with self.transaction() as db:
            task = self.task(db, task_id)
            if revision is not None:
                self.check_revision(task, revision)
            if task["session_id"] == session:
                return task
            if task["status"] != "creating":
                raise Conflict("Task is not waiting for a session")
            db.execute(
                "UPDATE coord_workflow_tasks SET session_id = ?, status = 'start', error = NULL WHERE id = ?",
                (session, task_id),
            )
            previous = self.recovery(db, task_id).get("replaced_session")
            if previous:
                db.execute(
                    "UPDATE coord_workflow_tasks SET requester = ? WHERE parent_id = ? AND requester = ?",
                    (session, task_id, previous),
                )
                db.execute(
                    """UPDATE coord_workflow_messages SET recipient = ?, retry_after = 0
                       WHERE delivered = 0 AND recipient = ? AND task_id IN (
                           SELECT id FROM coord_workflow_tasks WHERE parent_id = ? AND requester = ?
                       )""",
                    (session, previous, task_id, session),
                )
                db.execute(
                    "UPDATE coord_workflow_recovery SET replaced_session = NULL WHERE task_id = ?",
                    (task_id,),
                )
            return self.task(db, task_id)

    @staticmethod
    def notify(db, task: dict, message: str, key: str | None = None) -> None:
        for recipient in {task["requester"], task["coordinator"]}:
            notice_id = (
                hashlib.sha256(f"{key}:{recipient}".encode()).hexdigest()
                if key
                else new_id("notice")
            )
            db.execute(
                "INSERT OR IGNORE INTO coord_workflow_messages (id, task_id, recipient, text) VALUES (?,?,?,?)",
                (notice_id, task["id"], recipient, message),
            )

    def fail(self, db, task: dict, message: str) -> None:
        db.execute(
            "UPDATE coord_workflow_tasks SET status = 'failed', error = ? WHERE id = ?",
            (message, task["id"]),
        )
        self.notify(
            db,
            task,
            f"Ошибка запуска {task['id']}: {message}. Проверь сессию перед повтором.",
        )

    def failed(self, task_id: str, message: str, revision: int | None = None) -> dict:
        with self.transaction() as db:
            task = self.task(db, task_id)
            if (revision is None or revision == task["revision"]) and task[
                "status"
            ] in {"creating", "running"}:
                self.fail(db, task, message)
            return self.task(db, task_id)

    def started(self, task_id: str, revision: int) -> dict:
        with self.transaction() as db:
            db.execute(
                "UPDATE coord_workflow_tasks SET initial_sent = 1 WHERE id = ? AND revision = ?",
                (task_id, revision),
            )
            return self.task(db, task_id)

    def session_ended(self, session: str, *, deleted: bool) -> dict:
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM coord_workflow_tasks WHERE session_id = ?",
                (session,),
            ).fetchone()
            if not row:
                return {"task": None}
            task = dict(row)
            if task["status"] not in {"start", "running", "stopping", "failed"}:
                return {"task": task}
            if deleted and (
                task["status"] == "stopping"
                or (
                    not self.latest_checkpoint(db, task["id"])
                    and not self.has_open_children(db, task["id"])
                )
            ):
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'cancelled', error = ? WHERE id = ?",
                    ("The OpenCode session was deleted", task["id"]),
                )
                self.notify(
                    db,
                    task,
                    f"Сессия {task['id']} удалена. Задача закрыта, резерв освобождён.",
                )
            elif deleted:
                db.execute(
                    """INSERT INTO coord_workflow_recovery (task_id, session_generation, replaced_session)
                       VALUES (?,2,?) ON CONFLICT (task_id) DO UPDATE SET
                       session_generation = session_generation + 1, replaced_session = excluded.replaced_session""",
                    (task["id"], session),
                )
                db.execute(
                    "UPDATE coord_workflow_tasks SET session_id = NULL WHERE id = ?",
                    (task["id"],),
                )
                self.fail(db, task, "The OpenCode session was deleted")
            elif task["status"] in {"start", "running"}:
                self.fail(db, task, "The OpenCode turn failed")
            return {"task": self.task(db, task["id"])}

    def stopped(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            self.check_revision(task, data["revision"])
            if task["status"] == "stopping" and task["session_id"] == data["session"]:
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'cancelled' WHERE id = ?",
                    (task["id"],),
                )
                self.notify(
                    db, task, f"Исполнитель {task['id']} остановлен. Резерв освобождён."
                )
            return self.task(db, task["id"])

    def report(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            if task["session_id"] != data["session"] or task["role"] != data["agent"]:
                raise Forbidden("Only the assigned primary session can report")
            self.check_revision(task, data["revision"])
            report = data["text"].strip()
            if task["status"] == "reported" and task["report"] == report:
                return task
            if task["status"] != "running" or not report:
                raise Conflict("A running task and a report are required")
            kind = data["kind"]
            if kind == "result":
                if self.has_open_children(db, task["id"]):
                    raise Conflict(
                        "Finish and accept or cancel delegated tasks before reporting the result"
                    )
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'reported', report = ? WHERE id = ?",
                    (report, task["id"]),
                )
            self.notify(
                db,
                task,
                f"{kind} · {task['id']} · revision {task['revision']} · {task['title']}\n{report}",
                data.get("key"),
            )
            return self.task(db, task["id"])

    def retry(self, db, task: dict) -> dict:
        target = "start" if task["session_id"] else "queued"
        recovery = self.recovery(db, task["id"])
        point = self.latest_checkpoint(db, task["id"], task["revision"])
        checkpoint_revision = (
            point["revision"] if point else recovery.get("checkpoint_revision")
        )
        db.execute(
            """INSERT INTO coord_workflow_recovery (task_id, checkpoint_revision)
               VALUES (?,?) ON CONFLICT (task_id) DO UPDATE SET
               checkpoint_revision = excluded.checkpoint_revision""",
            (task["id"], checkpoint_revision),
        )
        if recovery.get("revision_notice"):
            db.execute(
                "UPDATE coord_workflow_messages SET delivered = 1 WHERE id = ?",
                (recovery["revision_notice"],),
            )
        db.execute(
            """UPDATE coord_workflow_tasks SET status = ?, error = NULL,
               revision = revision + 1, initial_sent = 0 WHERE id = ?""",
            (target, task["id"]),
        )
        return self.task(db, task["id"])

    def decide(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            if data["session"] not in {task["coordinator"], task["requester"]}:
                raise Forbidden("Only the coordinator or requester can decide")
            self.check_revision(task, data["revision"])
            action = data["action"]
            if action == "accept" and task["status"] == "accepted":
                return task
            if action == "retry" and task["status"] == "failed":
                return self.retry(db, task)
            if action == "cancel" and task["status"] in {
                "queued",
                "start",
                "running",
                "stopping",
                "failed",
                "reported",
            }:
                if self.has_open_children(db, task["id"]):
                    raise Conflict(
                        "Close delegated tasks before cancelling their parent"
                    )
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = ? WHERE id = ?",
                    ("stopping" if task["session_id"] else "cancelled", task["id"]),
                )
                return self.task(db, task["id"])
            if task["status"] != "reported":
                raise Conflict("Wait for the task report before deciding")
            if action == "accept":
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'accepted' WHERE id = ?",
                    (task["id"],),
                )
            elif action == "revise":
                revision_text = data.get("text", "").strip()
                if not revision_text:
                    raise Invalid("Describe the revision")
                notice = new_id("notice")
                db.execute(
                    """INSERT INTO coord_workflow_recovery (task_id, revision_text, revision_notice)
                       VALUES (?,?,?) ON CONFLICT (task_id) DO UPDATE SET
                       revision_text = excluded.revision_text, revision_notice = excluded.revision_notice,
                       checkpoint_revision = NULL""",
                    (task["id"], revision_text, notice),
                )
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'running', report = NULL, revision = revision + 1 WHERE id = ?",
                    (task["id"],),
                )
                db.execute(
                    "INSERT INTO coord_workflow_messages (id, task_id, recipient, text) VALUES (?,?,?,?)",
                    (
                        notice,
                        task["id"],
                        task["session_id"],
                        f"Доработка {task['id']} · revision {task['revision'] + 1}\n{revision_text}",
                    ),
                )
            else:
                raise Invalid("Unknown task decision")
            return self.task(db, task["id"])

    def cleanup(self, task_id: str, session: str) -> dict:
        with self.transaction() as db:
            task = self.task(db, task_id)
            if task["coordinator"] != session:
                raise Forbidden("Only the coordinator can clean up worktrees")
            if not task["managed"] or task["status"] not in {"accepted", "cancelled"}:
                raise Conflict(
                    "Cleanup requires a closed task and a worktree created by Coord"
                )
            active = active_checkout_tasks(
                db, task["repository"], task["git_dir"], task["branch"]
            )
            if active:
                raise Conflict(f"The worktree is reserved by {active[0]['id']}")
            remove_worktree(self.worktrees, task)
            db.execute(
                "UPDATE coord_workflow_tasks SET managed = 0 WHERE id = ?", (task_id,)
            )
            return self.task(db, task_id)

    def activity(self, project: str | None, selected: str | None) -> dict:
        if project:
            project = canonical(project)
        with self.store._conn() as db, db:
            db.execute("BEGIN")
            projects = db.execute(
                "SELECT DISTINCT coordinator_directory FROM coord_workflow_tasks ORDER BY coordinator_directory"
            )
            counts = {"running": 0, "waiting": 0, "closed": 0}
            for status, total in db.execute(
                """SELECT status, COUNT(*) FROM coord_workflow_tasks
                   WHERE (? IS NULL OR coordinator_directory = ?) GROUP BY status""",
                (project, project),
            ):
                if status in {"accepted", "cancelled"}:
                    counts["closed"] += total
                elif status in {"running", "stopping"}:
                    counts["running"] += total
                else:
                    counts["waiting"] += total
            tasks = [
                dict(row)
                for row in db.execute(
                    """SELECT id, role, title, status, coordinator_directory, directory, branch,
                              session_id, parent_id, workspace_id, revision
                       FROM coord_workflow_tasks WHERE (? IS NULL OR coordinator_directory = ?)
                       ORDER BY CASE
                           WHEN status IN ('running','stopping') THEN 0
                           WHEN status IN ('accepted','cancelled') THEN 2
                           ELSE 1
                       END, created_at DESC, rowid DESC LIMIT 100""",
                    (project, project),
                )
            ]
            detail = None
            if tasks:
                task_id = next(
                    (task["id"] for task in tasks if task["id"] == selected),
                    tasks[0]["id"],
                )
                detail = dict(
                    db.execute(
                        "SELECT id, report, error FROM coord_workflow_tasks WHERE id = ?",
                        (task_id,),
                    ).fetchone()
                )
            return {
                "projects": [row[0] for row in projects],
                "counts": counts,
                "tasks": tasks,
                "detail": detail,
            }

    def handle(self, operation: str, data: dict) -> dict:
        handlers = {
            "workspace-create": self.workspaces.create,
            "workspace-list": self.workspaces.list,
            "workspace-candidates": self.workspaces.recovery_candidates,
            "workspace-recover": self.workspaces.recover,
            "workspace-remove": self.workspaces.remove,
            "create": self.create,
            "checkpoint": self.checkpoint,
            "stopped": self.stopped,
            "report": self.report,
            "decide": self.decide,
        }
        handler = handlers.get(operation)
        if handler:
            return handler(data)
        match operation:
            case "dispatch":
                return self.dispatch(data["origin"])
            case "bind":
                return self.bound(data["id"], data["session"], data.get("revision"))
            case "failed":
                return self.failed(data["id"], data["message"], data.get("revision"))
            case "started":
                return self.started(data["id"], data["revision"])
            case "session-ended":
                return self.session_ended(data["session"], deleted=data["deleted"])
            case "cleanup":
                return self.cleanup(data["id"], data["session"])
        with self.store._conn() as db, db:
            match operation:
                case "active":
                    rows = db.execute(
                        """SELECT * FROM coord_workflow_tasks WHERE coordinator_directory = ?
                                      AND session_id IS NOT NULL AND status IN ('start','running','stopping','failed','reported')""",
                        (canonical(data["origin"]),),
                    )
                    return {"tasks": [dict(row) for row in rows]}
                case "list":
                    rows = db.execute(
                        "SELECT * FROM coord_workflow_tasks WHERE coordinator = ? OR requester = ? OR session_id = ? ORDER BY created_at",
                        (data["session"],) * 3,
                    )
                    return {
                        "tasks": [
                            {
                                **dict(row),
                                "checkpoint": self.latest_checkpoint(db, row["id"]),
                            }
                            for row in rows
                        ]
                    }
                case "notifications":
                    notices = db.execute(
                        """SELECT m.* FROM coord_workflow_messages m JOIN coord_workflow_tasks t ON t.id = m.task_id
                           WHERE t.coordinator_directory = ? AND m.delivered = 0 AND m.retry_after <= ? ORDER BY m.rowid LIMIT 20""",
                        (canonical(data["origin"]), now_ts()),
                    )
                    return {"notifications": [dict(row) for row in notices]}
                case "ack":
                    db.execute(
                        "UPDATE coord_workflow_messages SET delivered = 1 WHERE id = ?",
                        (data["id"],),
                    )
                    return {"ok": True}
                case "defer":
                    db.execute(
                        "UPDATE coord_workflow_messages SET retry_after = ? WHERE id = ?",
                        (now_ts() + 30, data["id"]),
                    )
                    return {"ok": True}
        raise NotFound("Unknown workflow operation")
