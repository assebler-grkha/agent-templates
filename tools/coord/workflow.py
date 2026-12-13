"""Durable delegation between primary sessions of the OpenCode plugin."""

from __future__ import annotations

import json
import hashlib
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from core import Conflict, Forbidden, Invalid, NotFound, Store, iso_now, new_id, now_ts

# A test runner may generate files even when its task is verification only.
ROLES = {
    "coord-builder": True,
    "coord-tester": True,
    "coord-reviewer": False,
    "coord-researcher": False,
}


def canonical(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def git(
    directory: str, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", directory, *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if check and result.returncode:
        raise Conflict(result.stderr.strip() or f"Git failed ({result.returncode})")
    return result


class Workflow:
    def __init__(self, store: Store, worktrees: Path) -> None:
        self.store = store
        self.worktrees = worktrees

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
            source = Path(data["directory"])
            if not source.is_absolute() or not source.is_dir():
                raise Invalid("Provide an existing absolute working directory")
            directory = canonical(source)
            repository = canonical(
                git(directory, "rev-parse", "--show-toplevel").stdout.strip()
            )
            git_dir = canonical(
                git(
                    directory, "rev-parse", "--path-format=absolute", "--git-common-dir"
                ).stdout.strip()
            )
            if parent and parent["git_dir"] != git_dir:
                raise Forbidden("A delegated task must stay in the same Git repository")
            branch = git(
                directory, "symbolic-ref", "-q", "HEAD", check=False
            ).stdout.strip()
            if not branch and (mode or writable):
                raise Conflict("Choose a checkout on a local branch")
            base = data.get("base") or branch
            task_id = new_id("task")
            base_commit = None
            if mode:
                if not base.startswith("refs/heads/"):
                    raise Invalid(
                        "The worktree base must be a local branch (refs/heads/...)"
                    )
                base_commit = git(
                    repository,
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    f"{base}^{{commit}}",
                ).stdout.strip()
                branch = f"refs/heads/coord/{task_id}"
                directory = canonical(self.worktrees / task_id)
            else:
                active = db.execute(
                    """SELECT id FROM coord_workflow_tasks WHERE git_dir = ?
                       AND status NOT IN ('accepted', 'cancelled')
                       AND (repository = ? OR (branch <> '' AND branch = ?))
                       AND (writable OR ?) LIMIT 1""",
                    (git_dir, repository, branch, writable),
                ).fetchone()
                if active:
                    raise Conflict(
                        f"Checkout or branch is reserved by {active['id']}. Choose a separate worktree."
                    )
            coordinator = parent["coordinator"] if parent else requester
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
                   (id, request_key, coordinator, requester, coordinator_directory, parent_id,
                    role, title, brief, repository, directory, git_dir, branch, base, base_commit, managed,
                    writable, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    data["key"],
                    coordinator,
                    requester,
                    coord_dir,
                    parent["id"] if parent else None,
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

    def prepare_worktree(self, task: dict) -> None:
        directory, branch, git_dir, commit = (
            task[field] for field in ("directory", "branch", "git_dir", "base_commit")
        )
        if Path(directory).exists():
            return
        self.worktrees.mkdir(parents=True, exist_ok=True)
        existing = git(
            git_dir, "rev-parse", "--verify", "--end-of-options", branch, check=False
        )
        short = branch.removeprefix("refs/heads/")
        if existing.returncode:
            git(git_dir, "worktree", "add", "-b", short, directory, commit)
            return
        if existing.stdout.strip() != commit:
            raise Conflict("The reserved Coord branch moved before its session opened")
        git(git_dir, "worktree", "add", directory, short)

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
            if task["status"] == "queued":
                try:
                    if task["managed"]:
                        self.prepare_worktree(task)
                    head = git(
                        task["directory"], "symbolic-ref", "-q", "HEAD", check=False
                    ).stdout.strip()
                    checkout = canonical(
                        git(
                            task["directory"], "rev-parse", "--show-toplevel"
                        ).stdout.strip()
                    )
                    git_dir = canonical(
                        git(
                            task["directory"],
                            "rev-parse",
                            "--path-format=absolute",
                            "--git-common-dir",
                        ).stdout.strip()
                    )
                    if (
                        head != task["branch"]
                        or checkout != task["repository"]
                        or git_dir != task["git_dir"]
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

    def started(self, task_id: str) -> dict:
        with self.transaction() as db:
            db.execute(
                "UPDATE coord_workflow_tasks SET initial_sent = 1 WHERE id = ?",
                (task_id,),
            )
            return self.task(db, task_id)

    def report(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            if task["session_id"] != data["session"] or task["role"] != data["agent"]:
                raise Forbidden("Only the assigned primary session can report")
            report = data["text"].strip()
            if task["status"] == "reported" and task["report"] == report:
                return task
            if task["status"] != "running" or not report:
                raise Conflict("A running task and a report are required")
            kind = data["kind"]
            if kind == "result":
                if db.execute(
                    "SELECT 1 FROM coord_workflow_tasks WHERE parent_id = ? AND status NOT IN ('accepted','cancelled')",
                    (task["id"],),
                ).fetchone():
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
                f"{kind} · {task['id']} · {task['title']}\n{report}",
                data.get("key"),
            )
            return self.task(db, task["id"])

    def decide(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            if data["session"] not in {task["coordinator"], task["requester"]}:
                raise Forbidden("Only the coordinator or requester can decide")
            action = data["action"]
            if action == "accept" and task["status"] == "accepted":
                return task
            if action == "retry" and task["status"] == "failed":
                target = "start" if task["session_id"] else "queued"
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = ?, error = NULL WHERE id = ?",
                    (target, task["id"]),
                )
                return self.task(db, task["id"])
            if action == "cancel" and task["status"] in {
                "queued",
                "failed",
                "reported",
            }:
                if db.execute(
                    "SELECT 1 FROM coord_workflow_tasks WHERE parent_id = ? AND status NOT IN ('accepted','cancelled')",
                    (task["id"],),
                ).fetchone():
                    raise Conflict(
                        "Close delegated tasks before cancelling their parent"
                    )
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'cancelled' WHERE id = ?",
                    (task["id"],),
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
                    "UPDATE coord_workflow_tasks SET status = 'running', report = NULL WHERE id = ?",
                    (task["id"],),
                )
                db.execute(
                    "INSERT INTO coord_workflow_messages (id, task_id, recipient, text) VALUES (?,?,?,?)",
                    (
                        new_id("notice"),
                        task["id"],
                        task["session_id"],
                        f"Доработка {task['id']}: {data['text']}",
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
            branch, base, directory, git_dir = (
                task[field] for field in ("branch", "base", "directory", "git_dir")
            )
            expected_branch = f"refs/heads/coord/{task_id}"
            if branch != expected_branch or directory != canonical(
                self.worktrees / task_id
            ):
                raise Conflict(
                    "The worktree does not match the stored Coord allocation"
                )
            if not git(
                git_dir, "show-ref", "--verify", "--quiet", branch, check=False
            ).returncode:
                if git(
                    git_dir, "merge-base", "--is-ancestor", branch, base, check=False
                ).returncode:
                    raise Conflict(
                        "Keep the worktree until its branch is integrated into the base"
                    )
            if Path(directory).exists():
                if (
                    git(
                        directory, "symbolic-ref", "-q", "HEAD", check=False
                    ).stdout.strip()
                    != branch
                ):
                    raise Conflict("The managed checkout changed branches")
                if git(
                    directory,
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--ignored",
                ).stdout.strip():
                    raise Conflict("The worktree contains local files or changes")
                git(git_dir, "worktree", "remove", directory)
            if not git(
                git_dir, "show-ref", "--verify", "--quiet", branch, check=False
            ).returncode:
                git(git_dir, "branch", "-d", branch.removeprefix("refs/heads/"))
            db.execute(
                "UPDATE coord_workflow_tasks SET managed = 0 WHERE id = ?", (task_id,)
            )
            return self.task(db, task_id)

    def handle(self, operation: str, data: dict) -> dict:
        if operation == "create":
            return self.create(data)
        if operation == "dispatch":
            return self.dispatch(data["origin"])
        if operation == "bind":
            return self.bound(data["id"], data["session"])
        if operation == "failed":
            return self.failed(data["id"], data["message"])
        if operation == "started":
            return self.started(data["id"])
        if operation == "report":
            return self.report(data)
        if operation == "decide":
            return self.decide(data)
        if operation == "cleanup":
            return self.cleanup(data["id"], data["session"])
        with self.transaction() as db:
            if operation == "list":
                rows = db.execute(
                    "SELECT * FROM coord_workflow_tasks WHERE coordinator = ? OR requester = ? OR session_id = ? ORDER BY created_at",
                    (data["session"],) * 3,
                )
                return {"tasks": [dict(row) for row in rows]}
            if operation == "notifications":
                notices = db.execute(
                    """SELECT m.* FROM coord_workflow_messages m JOIN coord_workflow_tasks t ON t.id = m.task_id
                       WHERE t.coordinator_directory = ? AND m.delivered = 0 AND m.retry_after <= ? ORDER BY m.rowid LIMIT 20""",
                    (canonical(data["origin"]), now_ts()),
                )
                return {"notifications": [dict(row) for row in notices]}
            if operation == "ack":
                db.execute(
                    "UPDATE coord_workflow_messages SET delivered = 1 WHERE id = ?",
                    (data["id"],),
                )
                return {"ok": True}
            if operation == "defer":
                db.execute(
                    "UPDATE coord_workflow_messages SET retry_after = ? WHERE id = ?",
                    (now_ts() + 30, data["id"]),
                )
                return {"ok": True}
        raise NotFound("Unknown workflow operation")
