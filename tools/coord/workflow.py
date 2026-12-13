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
    def tasks_with_dependencies(
        db, *, task_id: str | None = None, session: str | None = None
    ) -> list[dict]:
        tasks: dict[str, dict] = {}
        rows = db.execute(
            """WITH visible(id) AS (
                   SELECT id FROM coord_workflow_tasks WHERE id = :task_id
                   UNION ALL
                   SELECT id FROM coord_workflow_tasks WHERE :session IS NOT NULL
                   AND :session IN (coordinator, requester, session_id)
               )
               SELECT t.*, d.dependency_id, prerequisite.status AS dependency_status
               FROM visible v JOIN coord_workflow_tasks t ON t.id = v.id
               LEFT JOIN coord_workflow_dependencies d ON d.task_id = t.id
               LEFT JOIN coord_workflow_tasks prerequisite ON prerequisite.id = d.dependency_id
               ORDER BY t.created_at, t.rowid, d.rowid""",
            {"task_id": task_id, "session": session},
        )
        for row in rows:
            if row["id"] not in tasks:
                task = dict(row)
                del task["dependency_id"], task["dependency_status"]
                task["depends_on"] = []
                task["blockers"] = []
                tasks[row["id"]] = task
            task = tasks[row["id"]]
            dependency_id = row["dependency_id"]
            status = row["dependency_status"]
            if dependency_id:
                task["depends_on"].append(dependency_id)
                if task["status"] == "queued" and status != "accepted":
                    task["blockers"].append({"id": dependency_id, "status": status})
        return list(tasks.values())

    @staticmethod
    def add_dependencies(
        db, task_id: str, dependency_ids: list[str], parent_id: str | None
    ) -> None:
        db.executemany(
            "INSERT INTO coord_workflow_dependencies (task_id, dependency_id) VALUES (?,?)",
            ((task_id, dependency_id) for dependency_id in dependency_ids),
        )
        # A parent also waits for its open children before it can report.
        if (
            parent_id
            and db.execute(
                """WITH RECURSIVE waiting(id) AS (
                   VALUES (?)
                   UNION
                   SELECT prerequisite.id FROM waiting w
                   JOIN coord_workflow_dependencies d ON d.task_id = w.id
                   JOIN coord_workflow_tasks prerequisite ON prerequisite.id = d.dependency_id
                   WHERE prerequisite.status NOT IN ('accepted', 'cancelled')
                   UNION
                   SELECT child.id FROM waiting w
                   JOIN coord_workflow_tasks child ON child.parent_id = w.id
                   WHERE child.status NOT IN ('accepted', 'cancelled')
               )
               SELECT 1 FROM waiting WHERE id = ?""",
                (task_id, parent_id),
            ).fetchone()
        ):
            raise Conflict(
                f"Dependencies would force task {parent_id} and its new child to wait for each other"
            )

    def validate_dependencies(
        self, db, value: object, coordinator: str, git_dir: str
    ) -> list[str]:
        if not isinstance(value, list) or any(
            not isinstance(dependency_id, str) or not dependency_id.strip()
            for dependency_id in value
        ):
            raise Invalid("depends_on must be a list of task IDs")
        if len(set(value)) != len(value):
            raise Invalid("depends_on must contain unique task IDs")
        for dependency_id in value:
            prerequisite = self.task(db, dependency_id)
            if (prerequisite["coordinator"], prerequisite["git_dir"]) != (
                coordinator,
                git_dir,
            ):
                raise Forbidden(
                    "Dependencies must belong to the same coordinator and Git repository"
                )
        return value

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
                "SELECT id FROM coord_workflow_tasks WHERE request_key = ?",
                (data["key"],),
            ).fetchone()
            if existing:
                return self.tasks_with_dependencies(db, task_id=existing["id"])[0]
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
            dependency_ids = self.validate_dependencies(
                db, data.get("depends_on", []), coordinator, git_dir
            )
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
            if dependency_ids:
                self.add_dependencies(
                    db, task_id, dependency_ids, parent["id"] if parent else None
                )
            return self.tasks_with_dependencies(db, task_id=task_id)[0]

    def dispatch(self, origin: str) -> dict:
        with self.transaction() as db:
            row = db.execute(
                """SELECT t.* FROM coord_workflow_tasks t WHERE t.coordinator_directory = ? AND
                   (t.status IN ('queued', 'creating', 'start') OR (t.status = 'running' AND t.initial_sent = 0))
                   AND NOT EXISTS (
                       SELECT 1 FROM coord_workflow_dependencies d
                       JOIN coord_workflow_tasks prerequisite ON prerequisite.id = d.dependency_id
                       WHERE d.task_id = t.id AND prerequisite.status <> 'accepted'
                   )
                   ORDER BY CASE t.status WHEN 'queued' THEN 1 ELSE 0 END, t.rowid LIMIT 1""",
                (canonical(origin),),
            ).fetchone()
            if not row:
                return {"task": None}
            task = dict(row)
            if task["status"] == "queued":
                try:
                    if task["managed"]:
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

    def bound(self, task_id: str, session: str) -> dict:
        with self.transaction() as db:
            task = self.task(db, task_id)
            if task["session_id"] == session:
                return task
            if task["status"] != "creating":
                raise Conflict("Task is not waiting for a session")
            db.execute(
                "UPDATE coord_workflow_tasks SET session_id = ?, status = 'start', error = NULL WHERE id = ?",
                (session, task_id),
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

    def failed(self, task_id: str, message: str) -> dict:
        with self.transaction() as db:
            task = self.task(db, task_id)
            if task["status"] in {"creating", "running"}:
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
            if deleted and not self.has_open_children(db, task["id"]):
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'cancelled', error = ? WHERE id = ?",
                    ("The OpenCode session was deleted", task["id"]),
                )
                self.notify(
                    db,
                    task,
                    f"Сессия {task['id']} удалена. Задача закрыта, резерв освобождён.",
                )
            elif task["status"] in {"start", "running"}:
                self.fail(
                    db,
                    task,
                    "The OpenCode session was deleted"
                    if deleted
                    else "The OpenCode turn failed",
                )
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
                target = "start" if task["session_id"] else "queued"
                db.execute(
                    """UPDATE coord_workflow_tasks SET status = ?, error = NULL,
                       revision = revision + initial_sent, initial_sent = 0 WHERE id = ?""",
                    (target, task["id"]),
                )
                return self.task(db, task["id"])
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
                if not data.get("text", "").strip():
                    raise Invalid("Describe the revision")
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'running', report = NULL, revision = revision + 1 WHERE id = ?",
                    (task["id"],),
                )
                db.execute(
                    "INSERT INTO coord_workflow_messages (id, task_id, recipient, text) VALUES (?,?,?,?)",
                    (
                        new_id("notice"),
                        task["id"],
                        task["session_id"],
                        f"Доработка {task['id']} · revision {task['revision'] + 1}\n{data['text']}",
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
                return self.bound(data["id"], data["session"])
            case "failed":
                return self.failed(data["id"], data["message"])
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
                    return {
                        "tasks": self.tasks_with_dependencies(
                            db, session=data["session"]
                        )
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
