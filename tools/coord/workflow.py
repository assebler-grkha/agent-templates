"""Durable delegation between primary sessions of the OpenCode plugin."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import acceptance as verification
import budgets
import dashboard
import decisions
import desktop_api
import experience
import resources
import roles as role_registry
import scheduling
from conflicts import declarations, inspect_conflicts, task_ids
from core import Conflict, Forbidden, Invalid, NotFound, Store, iso_now, new_id, now_ts
from integration_queue import integration
from task_context import assemble
from workspaces import WorkspaceManager, active_checkout_tasks, workspace_for_task
from worktrees import allocation, canonical, checkout, prepare_worktree, remove_worktree

MESSAGE_STATES = ("running", "reported")
MESSAGE_FIELDS = ("id", "from_address", "to_address", "text", "created_at", "state")
MESSAGE_PAGE_SIZE = 50


def message_string(value: object, limit: int, field: str) -> str:
    if isinstance(value, str) and value.strip():
        try:
            if len(value.encode("utf-8")) <= limit:
                return value
        except UnicodeEncodeError as error:
            raise Invalid(f"{field} must be valid UTF-8") from error
    raise Invalid(
        f"{field} must have 1–{limit} UTF-8 bytes and contain non-whitespace text"
    )


class Workflow:
    def __init__(self, store: Store, worktrees: Path) -> None:
        self.store = store
        self.worktrees = worktrees
        self.workspaces = WorkspaceManager(worktrees, self.transaction)

    @contextmanager
    def transaction(self) -> Iterator:
        # Git operations may outlast SQLite's busy timeout. Queue writers on the
        # same lock as the daemon's other writes, leaving WAL readers independent.
        with self.store._lock, self.store._conn() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def task(db, task_id: str) -> dict:
        row = db.execute(
            "SELECT * FROM coord_workflow_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Coord task not found")
        return verification.attach(db, dict(row))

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
               SELECT t.*, h.task_id IS NOT NULL AS handoff_requested,
                      d.dependency_id, prerequisite.status AS dependency_status,
                      p.revision AS checkpoint_revision, p.progress, p.next_step, p.saved_at
               FROM visible v JOIN coord_workflow_tasks t ON t.id = v.id
               LEFT JOIN coord_pending_handoffs h ON h.task_id = t.id
               LEFT JOIN coord_workflow_checkpoints p ON p.rowid = (
                   SELECT MAX(rowid) FROM coord_workflow_checkpoints WHERE task_id = t.id
               )
               LEFT JOIN coord_workflow_dependencies d ON d.task_id = t.id
               LEFT JOIN coord_workflow_tasks prerequisite ON prerequisite.id = d.dependency_id
               ORDER BY t.created_at, t.rowid, d.rowid""",
            {"task_id": task_id, "session": session},
        )
        for row in rows:
            if row["id"] not in tasks:
                task = dict(row)
                del task["dependency_id"], task["dependency_status"]
                revision = task.pop("checkpoint_revision")
                point = {
                    field: task.pop(field)
                    for field in ("progress", "next_step", "saved_at")
                }
                task["checkpoint"] = (
                    {"revision": revision, **point} if revision is not None else None
                )
                task["depends_on"] = []
                task["blockers"] = []
                tasks[row["id"]] = verification.attach(db, task)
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

    @staticmethod
    def delegation_parent(db: sqlite3.Connection, data: dict) -> sqlite3.Row | None:
        parent = db.execute(
            "SELECT * FROM coord_workflow_tasks WHERE session_id = ?",
            (data["session"],),
        ).fetchone()
        if not parent and data["agent"] != "coord-coordinator":
            raise Forbidden(
                "Select the Coord coordinator or delegate from a running Coord task"
            )
        if parent and parent["status"] != "running":
            raise Forbidden("Only a running task can delegate")
        return parent

    def context(self, data: dict) -> dict:
        origin = message_string(data.get("origin"), 8_192, "origin")
        for field in ("directory", "workspace_id"):
            if field in data:
                message_string(data[field], 8_192, field)
        with self.store._conn() as db:
            parent = self.delegation_parent(db, data)
            coordinator = parent["coordinator"] if parent else data["session"]
            selection = data
            if "workspace_id" not in data and "directory" not in data:
                selection = {
                    **data,
                    "directory": parent["directory"] if parent else origin,
                }
            directory, root, git_dir, _, _ = workspace_for_task(
                db, selection, coordinator
            )
            if (parent and parent["git_dir"] != git_dir) or (
                canonical(origin) != directory and checkout(origin)[1] != git_dir
            ):
                raise Forbidden("Context must stay in the current Git repository")
            project = parent["coordinator_directory"] if parent else canonical(origin)
            return assemble(db, root, directory, git_dir, data, project)

    def create(self, data: dict) -> dict:
        role = data.get("role")
        with self.store._conn() as db:
            role_registry.require_worker_role(db, role)
            writable = role_registry.writable_for(db, role)
        title = data.get("title", "").strip()
        if (
            not title
            or not data.get("description", "").strip()
            or not data.get("acceptance", "").strip()
        ):
            raise Invalid("Title, description and acceptance criteria are required")
        model = budgets.model_ref(data.get("model"))
        mode = data.get("worktree", False)
        lesson_ids = (
            experience.selection(data["experience_ids"])
            if "experience_ids" in data
            else None
        )
        with self.transaction() as db:
            if lesson_ids is not None:
                experience.require_coordinator(db, data)
            existing = db.execute(
                """SELECT id, requester, coordinator_directory, brief
                   FROM coord_workflow_tasks WHERE request_key = ?""",
                (data["key"],),
            ).fetchone()
            if existing:
                previous = json.loads(existing["brief"])
                snapshots = previous.get("experience")
                if existing["requester"] != data["session"]:
                    raise Forbidden("Task request belongs to another session")
                if snapshots is not None and (
                    existing["coordinator_directory"] != canonical(data["origin"])
                    or data["agent"] != "coord-coordinator"
                ):
                    raise Forbidden(
                        "Experience selection belongs to another project or role"
                    )
                if previous.get("model") != model:
                    raise Conflict("Task request already uses a different model")
                original_ids = (
                    None if snapshots is None else [entry["id"] for entry in snapshots]
                )
                if original_ids != lesson_ids:
                    raise Conflict(
                        "Task request already uses a different experience selection"
                    )
                return self.tasks_with_dependencies(db, task_id=existing["id"])[0]
            requester = data["session"]
            parent = self.delegation_parent(db, data)
            if parent and parent["role"] == role:
                raise Invalid("Delegate to a different Coord role")
            coordinator = parent["coordinator"] if parent else requester
            coord_dir = (
                parent["coordinator_directory"] if parent else canonical(data["origin"])
            )
            scheduling.validate_depth(
                db, coordinator, coord_dir, parent["id"] if parent else None
            )
            directory, repository, git_dir, branch, workspace_id = workspace_for_task(
                db, data, coordinator
            )
            if parent and parent["git_dir"] != git_dir:
                raise Forbidden("A delegated task must stay in the same Git repository")
            selected_experience = {}
            if lesson_ids is not None:
                if parent or checkout(coord_dir)[1] != git_dir:
                    raise Forbidden(
                        "Only the coordinator can select experience for the current project"
                    )
                selected_experience["experience"] = experience.snapshots(
                    db, coord_dir, lesson_ids
                )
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
            brief = json.dumps(
                {
                    **{
                        field: data.get(field, "")
                        for field in ("description", "context", "rules", "acceptance")
                    },
                    **declarations(data),
                    **selected_experience,
                    **({"model": model} if model else {}),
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
            if lesson_ids is not None:
                experience.register_trial(db, task_id, coord_dir, coordinator)
            verification.register_policy(db, task_id, data)
            return self.tasks_with_dependencies(db, task_id=task_id)[0]

    def project_decision(self, data: dict) -> dict[str, object]:
        action = data.get("action")
        if action not in ("list", "record"):
            raise Invalid("Decision action must be list or record")
        connection = self.transaction if action == "record" else self.store._conn
        with connection() as db:
            actor, coordinator, _, project_directory = self.message_actor(db, data)
            known_worker = db.execute(
                "SELECT 1 FROM coord_budget_sessions WHERE session_id = ?",
                (coordinator,),
            ).fetchone()
            if actor is not None or known_worker is not None:
                raise Forbidden("Project decisions belong to the primary coordinator")
            if action == "list":
                return decisions.list_decisions(db, project_directory, data)
            return decisions.record(db, project_directory, coordinator, data)

    def conflicts(self, data: dict) -> dict:
        ids = task_ids(data.get("task_ids"))
        with self.store._conn() as db:
            actor, coordinator, git_dir, _ = self.message_actor(db, data)
            if actor is not None:
                raise Forbidden("Conflict checks are limited to the Coord coordinator")
            tasks = []
            for task_id in ids:
                row = db.execute(
                    """SELECT t.*, w.directory AS workspace_directory,
                              w.base_commit AS workspace_base_commit,
                              w.status AS workspace_status,
                              w.coordinator AS workspace_coordinator,
                              w.git_dir AS workspace_git_dir, w.branch AS workspace_branch
                       FROM coord_workflow_tasks t
                       LEFT JOIN coord_workspaces w ON w.id = t.workspace_id
                       WHERE t.id = ? AND t.coordinator = ? AND t.git_dir = ?""",
                    (task_id, coordinator, git_dir),
                ).fetchone()
                if row is None:
                    raise NotFound(
                        "Coord task not found in the coordinator's Git repository"
                    )
                tasks.append(dict(row))
        return inspect_conflicts(self.worktrees, tasks)

    def dispatch(self, origin: str) -> dict:
        with self.transaction() as db:
            origin = canonical(origin)
            blocked = budgets.blocked_scopes(db, origin)
            row = scheduling.next_task(db, origin, blocked)
            if not row:
                return {"task": None}
            task = verification.attach(db, dict(row))
            policy = resources.policy(self.worktrees)
            if policy:
                pressure = resources.check(db, policy, self.worktrees, task)
                if pressure["reason"]:
                    return {"task": None, "resource_block": pressure}
            recovery = self.recovery(db, task["id"])
            checkpoint_revision = recovery.get("checkpoint_revision")
            if checkpoint_revision is not None:
                task["checkpoint"] = self.latest_checkpoint(
                    db, task["id"], checkpoint_revision
                )
            task["session_generation"] = recovery.get("session_generation", 1)
            task["revision_text"] = recovery.get("revision_text")
            waiting = scheduling.awaiting_admission(db, row)
            if waiting:
                try:
                    if (
                        task["status"] == "queued"
                        and task["managed"]
                        and not recovery.get("replaced_session")
                    ):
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
                scheduling.admit(db, row, blocked)
            if policy and (task["managed"] or task["writable"]):
                task["artifact_directory"] = resources.prepare_artifacts(
                    db, policy, task["id"]
                )
            if task["status"] == "queued":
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
                budgets.remember(db, task_id, session)
                return task
            if task["status"] != "creating":
                raise Conflict("Task is not waiting for a session")
            db.execute(
                "UPDATE coord_workflow_tasks SET session_id = ?, status = 'start', error = NULL WHERE id = ?",
                (session, task_id),
            )
            budgets.remember(db, task_id, session)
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

    @staticmethod
    def message_actor(
        db: sqlite3.Connection, data: dict
    ) -> tuple[sqlite3.Row | None, str, str, str]:
        session = message_string(data.get("session"), 128, "Session")
        origin = canonical(message_string(data.get("origin"), 8192, "Directory"))
        agent = data.get("agent")
        actor = db.execute(
            "SELECT * FROM coord_workflow_tasks WHERE session_id = ?", (session,)
        ).fetchone()
        if (actor["role"] if actor else "coord-coordinator") != agent:
            raise Forbidden(
                "Coord messaging is limited to the assigned primary session"
            )
        scope_directory = actor["coordinator_directory"] if actor else origin
        _, git_dir, _ = checkout(origin)
        if actor and (
            actor["git_dir"] != git_dir
            or (scope_directory != origin and checkout(scope_directory)[1] != git_dir)
        ):
            raise Forbidden("Coord messaging requires the coordinator's Git repository")
        return (
            actor,
            actor["coordinator"] if actor else session,
            git_dir,
            scope_directory,
        )

    def send_message(self, data: dict) -> dict:
        address = message_string(data.get("to"), 128, "Recipient")
        text = message_string(data.get("text"), 4096, "Message")
        key = message_string(data.get("key"), 512, "Request key")
        with self.transaction() as db:
            actor, coordinator, git_dir, directory = self.message_actor(db, data)
            session = data["session"]
            previous = db.execute(
                "SELECT * FROM coord_workflow_direct_messages WHERE sender = ? AND request_key = ?",
                (session, key),
            ).fetchone()
            if previous:
                if (
                    previous["coordinator"],
                    previous["git_dir"],
                    previous["to_address"],
                    previous["text"],
                ) != (coordinator, git_dir, address, text):
                    raise Conflict(
                        "This request key has already been used for another message"
                    )
                return {"message": {field: previous[field] for field in MESSAGE_FIELDS}}
            if actor and actor["status"] not in MESSAGE_STATES:
                raise Forbidden("Only an active primary task may send a message")
            if address == "coordinator":
                task, recipient = actor, coordinator
            else:
                task = db.execute(
                    """SELECT id, session_id FROM coord_workflow_tasks
                       WHERE id = ? AND coordinator = ? AND git_dir = ?
                         AND coordinator_directory = ? AND session_id IS NOT NULL
                         AND status IN (?, ?)""",
                    (address, coordinator, git_dir, directory, *MESSAGE_STATES),
                ).fetchone()
                recipient = task["session_id"] if task else None
            if not task or not recipient or recipient == session:
                raise NotFound("Coord recipient is unavailable")
            message_id = new_id("direct")
            db.execute(
                """INSERT INTO coord_workflow_direct_messages
                   (id, request_key, task_id, coordinator, git_dir, sender, recipient,
                    from_address, to_address, text, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    message_id,
                    key,
                    task["id"],
                    coordinator,
                    git_dir,
                    session,
                    recipient,
                    actor["id"] if actor else "coordinator",
                    address,
                    text,
                    iso_now(),
                ),
            )
            row = db.execute(
                "SELECT * FROM coord_workflow_direct_messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            return {"message": {field: row[field] for field in MESSAGE_FIELDS}}

    def message_recipients(self, data: dict) -> dict:
        after = data.get("after", "")
        if after != "":
            after = message_string(after, 128, "Recipient cursor")
        with self.store._conn() as db:
            actor, coordinator, git_dir, directory = self.message_actor(db, data)
            if actor and actor["status"] not in MESSAGE_STATES:
                return {"recipients": [], "next_after": None}
            rows = db.execute(
                """SELECT id AS address, title, role FROM coord_workflow_tasks
                   WHERE coordinator = ? AND git_dir = ? AND coordinator_directory = ?
                     AND session_id <> ? AND id > ? AND status IN (?, ?)
                   ORDER BY id LIMIT ?""",
                (
                    coordinator,
                    git_dir,
                    directory,
                    data["session"],
                    after,
                    *MESSAGE_STATES,
                    MESSAGE_PAGE_SIZE + 1,
                ),
            ).fetchall()
            recipients = [dict(row) for row in rows[:MESSAGE_PAGE_SIZE]]
            if actor and not after:
                recipients.insert(
                    0, {"address": "coordinator", "role": "coord-coordinator"}
                )
            return {
                "recipients": recipients,
                "next_after": rows[MESSAGE_PAGE_SIZE - 1]["address"]
                if len(rows) > MESSAGE_PAGE_SIZE
                else None,
            }

    def message_inbox(self, data: dict) -> dict:
        limit = data.get("limit", 20)
        if type(limit) is not int or not 1 <= limit <= MESSAGE_PAGE_SIZE:
            raise Invalid(
                f"Message page size must be an integer from 1 to {MESSAGE_PAGE_SIZE}"
            )
        before = data.get("before")
        if before is not None:
            before = message_string(before, 128, "Message cursor")
        with self.store._conn() as db:
            _, coordinator, git_dir, directory = self.message_actor(db, data)
            session = data["session"]
            rows = db.execute(
                """WITH mailbox AS (
                       SELECT m.* FROM coord_workflow_direct_messages m
                       JOIN coord_workflow_tasks t ON t.id = m.task_id
                       WHERE m.coordinator = ? AND m.git_dir = ?
                         AND t.coordinator = m.coordinator AND t.coordinator_directory = ?
                         AND (m.sender = ? OR m.recipient = ?)
                   )
                   SELECT * FROM mailbox
                   WHERE ? IS NULL OR seq < (SELECT seq FROM mailbox WHERE id = ?)
                   ORDER BY seq DESC LIMIT ?""",
                (
                    coordinator,
                    git_dir,
                    directory,
                    session,
                    session,
                    before,
                    before,
                    limit + 1,
                ),
            ).fetchall()
            return {
                "messages": [
                    {field: row[field] for field in MESSAGE_FIELDS}
                    for row in rows[:limit]
                ],
                "next_before": rows[limit - 1]["id"] if len(rows) > limit else None,
            }

    @staticmethod
    def pending_direct_messages(
        db: sqlite3.Connection, origin: str, blocked: dict[str, list[str]]
    ) -> list[dict]:
        rows = db.execute(
            """SELECT m.id, m.task_id, m.recipient, m.text, m.from_address, m.git_dir, m.coordinator
               FROM coord_workflow_direct_messages m
               JOIN coord_workflow_tasks t ON t.id = m.task_id
               WHERE t.coordinator_directory = ? AND t.coordinator = m.coordinator
                 AND t.git_dir = m.git_dir AND m.state = 'pending' AND m.retry_after <= ?
                 AND (m.recipient = m.coordinator OR
                      (m.recipient = t.session_id AND t.status IN (?, ?)))
               ORDER BY m.seq""",
            (origin, now_ts(), *MESSAGE_STATES),
        ).fetchall()
        if not rows:
            return []
        try:
            _, git_dir, _ = checkout(origin)
        except Conflict:
            return []
        return [
            dict(
                id=row["id"],
                task_id=row["task_id"],
                recipient=row["recipient"],
                text=row["text"],
                from_address=row["from_address"],
            )
            for row in rows
            if row["git_dir"] == git_dir
            and (
                row["recipient"] == row["coordinator"]
                or row["coordinator"] not in blocked
            )
        ][:20]

    @staticmethod
    def settle_direct_message(
        db: sqlite3.Connection, operation: str, data: dict
    ) -> None:
        state = "delivered" if operation == "ack" else "pending"
        if operation == "defer" and data.get("discarded") is True:
            state = "discarded"
        db.execute(
            """UPDATE coord_workflow_direct_messages SET state = ?, retry_after = ?
               WHERE id = ? AND state = 'pending' AND task_id IN (
                   SELECT id FROM coord_workflow_tasks WHERE coordinator_directory = ?
               )""",
            (
                state,
                now_ts() + 30 if state == "pending" else 0,
                data["id"],
                canonical(data["origin"]),
            ),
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

    def started(
        self, task_id: str, revision: int, acknowledgment: dict | None = None
    ) -> dict:
        with self.transaction() as db:
            if acknowledgment is not None and "experience_ids" in acknowledgment:
                experience.acknowledge(
                    db,
                    self.task(db, task_id),
                    revision,
                    acknowledgment.get("session"),
                    acknowledgment["experience_ids"],
                )
            db.execute(
                "UPDATE coord_workflow_tasks SET initial_sent = 1 WHERE id = ? AND revision = ?",
                (task_id, revision),
            )
            return self.task(db, task_id)

    @staticmethod
    def detach_session(db, task: dict) -> None:
        budgets.remember(db, task["id"], task["session_id"])
        db.execute(
            """INSERT INTO coord_workflow_recovery (task_id, session_generation, replaced_session)
               VALUES (?,2,?) ON CONFLICT (task_id) DO UPDATE SET
               session_generation = session_generation + 1, replaced_session = excluded.replaced_session""",
            (task["id"], task["session_id"]),
        )
        db.execute(
            "UPDATE coord_workflow_tasks SET session_id = NULL WHERE id = ?",
            (task["id"],),
        )

    def request_handoff(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            if (
                data["session"] != task["coordinator"]
                or data["agent"] != "coord-coordinator"
            ):
                raise Forbidden("Only the coordinator can request a replacement")
            self.check_revision(task, data["revision"])
            if (
                task["status"] == "stopping"
                and db.execute(
                    "SELECT 1 FROM coord_pending_handoffs WHERE task_id = ?",
                    (task["id"],),
                ).fetchone()
            ):
                return task
            if task["status"] not in {"running", "failed"} or not task["session_id"]:
                raise Conflict(
                    "Replacement requires an assigned running or failed session"
                )
            if not self.latest_checkpoint(db, task["id"], task["revision"]):
                raise Conflict(
                    "Save a checkpoint for this revision before replacing the executor"
                )
            budgets.require_available(db, task)
            db.execute(
                "INSERT INTO coord_pending_handoffs (task_id, revision, session_id) VALUES (?,?,?)",
                (task["id"], task["revision"], task["session_id"]),
            )
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'stopping' WHERE id = ?",
                (task["id"],),
            )
            return self.task(db, task["id"])

    def complete_handoff(self, db, task: dict) -> bool:
        pending = db.execute(
            "DELETE FROM coord_pending_handoffs WHERE task_id = ? AND revision = ? AND session_id = ?",
            (task["id"], task["revision"], task["session_id"]),
        )
        if not pending.rowcount:
            return False
        db.execute(
            """UPDATE coord_workflow_direct_messages SET state = 'discarded'
               WHERE recipient = ? AND state = 'pending'""",
            (task["session_id"],),
        )
        self.detach_session(db, task)
        self.retry(db, self.task(db, task["id"]))
        return True

    def session_ended(self, session: str, *, deleted: bool) -> dict:
        with self.transaction() as db:
            if deleted:
                db.execute(
                    """UPDATE coord_workflow_direct_messages SET state = 'discarded'
                       WHERE recipient = ? AND state = 'pending'""",
                    (session,),
                )
            row = db.execute(
                "SELECT * FROM coord_workflow_tasks WHERE session_id = ?",
                (session,),
            ).fetchone()
            if not row:
                return {"task": None}
            task = dict(row)
            if task["status"] not in {"start", "running", "stopping", "failed"}:
                return {"task": task}
            if (
                deleted
                and task["status"] == "stopping"
                and self.complete_handoff(db, task)
            ):
                return {"task": self.task(db, task["id"])}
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
                self.detach_session(db, task)
                self.fail(db, task, "The OpenCode session was deleted")
            elif task["status"] in {
                "start",
                "running",
            } and not scheduling.awaiting_admission(db, task):
                self.fail(db, task, "The OpenCode turn failed")
            return {"task": self.task(db, task["id"])}

    def stopped(self, data: dict) -> dict:
        with self.transaction() as db:
            task = self.task(db, data["id"])
            self.check_revision(task, data["revision"])
            if task["status"] == "stopping" and task["session_id"] == data["session"]:
                if self.complete_handoff(db, task):
                    return self.task(db, task["id"])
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
            if task["session_id"] != data["session"]:
                raise Forbidden("Only the assigned primary session can report")
            self.check_revision(task, data["revision"])
            report = data["text"].strip()
            submission = verification.submit(db, task, data, report)
            if submission and submission.get("duplicate"):
                return task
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
                if submission and submission["return"]:
                    self.revise(
                        db,
                        task,
                        "Проверки приёмки:\n" + "\n".join(submission["issues"]),
                    )
                else:
                    db.execute(
                        "UPDATE coord_workflow_tasks SET status = 'reported', report = ? WHERE id = ?",
                        (report, task["id"]),
                    )
            if submission and submission["issues"]:
                label = (
                    "Эскалация координатору"
                    if submission["escalated"]
                    else "Автоматическая доработка"
                )
                report += f"\n{label}: " + "; ".join(submission["issues"])
            self.notify(
                db,
                task,
                f"{kind} · {task['id']} · revision {task['revision']} · {task['title']}\n{report}",
                data.get("key"),
            )
            return self.task(db, task["id"])

    def retry(self, db, task: dict) -> dict:
        target = "start" if task["session_id"] else "queued"
        scheduling.await_slot(db, task["id"], target == "start")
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
            if action != "accept" and "review_task_id" in data:
                raise Invalid("review_task_id is only valid for acceptance")
            if action == "accept" and task["status"] == "accepted":
                submission = task.get("acceptance_submission")
                if "review_task_id" in data and (
                    not submission
                    or data["review_task_id"] != submission.get("review_task_id")
                ):
                    raise Conflict(
                        "This revision was already accepted with a different review"
                    )
                return task
            if action == "retry" and task["status"] == "failed":
                budgets.require_available(db, task)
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
                    "DELETE FROM coord_pending_handoffs WHERE task_id = ?",
                    (task["id"],),
                )
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = ? WHERE id = ?",
                    ("stopping" if task["session_id"] else "cancelled", task["id"]),
                )
                return self.task(db, task["id"])
            if task["status"] != "reported":
                raise Conflict("Wait for the task report before deciding")
            if action == "accept":
                verification.verify_decision(db, task, data)
                db.execute(
                    "UPDATE coord_workflow_tasks SET status = 'accepted' WHERE id = ?",
                    (task["id"],),
                )
            elif action == "revise":
                revision_text = data.get("text", "").strip()
                if not revision_text:
                    raise Invalid("Describe the revision")
                budgets.require_available(db, task)
                self.revise(db, task, revision_text)
            else:
                raise Invalid("Unknown task decision")
            return self.task(db, task["id"])

    @staticmethod
    def revise(db, task: dict, revision_text: str) -> None:
        policy = scheduling.rule(db, task["coordinator"], task["coordinator_directory"])
        constrained = policy and (
            policy["paused"]
            or policy["max_parallel"] is not None
            or policy["max_depth"] is not None
        )
        queue_revision = task["status"] == "reported" and (
            constrained
            or budgets.configured(
                db, task["coordinator"], task["coordinator_directory"]
            )
        )
        notice = None if queue_revision else new_id("notice")
        db.execute(
            """INSERT INTO coord_workflow_recovery (task_id, revision_text, revision_notice)
               VALUES (?,?,?) ON CONFLICT (task_id) DO UPDATE SET
               revision_text = excluded.revision_text, revision_notice = excluded.revision_notice,
               checkpoint_revision = NULL""",
            (task["id"], revision_text, notice),
        )
        if queue_revision:
            scheduling.await_slot(db, task["id"], True)
            db.execute(
                """UPDATE coord_workflow_tasks SET status = 'start', report = NULL,
                   initial_sent = 0, revision = revision + 1 WHERE id = ?""",
                (task["id"],),
            )
            return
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

    def desktop_command(self, data: dict) -> dict:
        return desktop_api.command(self, data)

    def desktop_read(self, data: dict) -> dict:
        return desktop_api.read(self, data)

    def roles(self, data: dict) -> dict:
        with self.store._lock, self.store._conn() as db, db:
            role_registry.ensure_builtin_roles(db)
            return {"roles": role_registry.public_list(db)}

    def desktop(self, data: dict[str, object]) -> dashboard.DesktopActivity:
        view = data.get("view")
        if not isinstance(view, str) or view not in dashboard.DESKTOP_VIEWS:
            raise Invalid("Unknown Coord Desktop view")
        directory = message_string(data.get("origin"), 8192, "Directory")
        if "\0" in directory or not Path(directory).is_absolute():
            raise Invalid("Session directory must be an absolute path")
        try:
            origin = canonical(directory)
        except (OSError, RuntimeError) as error:
            raise Invalid("Invalid session directory") from error
        session = message_string(data.get("session"), 128, "Session")
        task = message_string(data["task"], 128, "Task") if "task" in data else None
        return dashboard.desktop(self.store, view, origin, session, task)

    def activity(self, project: str | None, selected: str | None) -> dict:
        if project:
            project = canonical(project)
        with self.store._conn() as db, db:
            db.execute("BEGIN")
            summary = dashboard.metadata(db, project)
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
                **summary,
                "tasks": tasks,
                "detail": detail,
            }

    def check_resources(self, data: dict) -> dict:
        with self.store._conn() as db:
            actor, owner, _, origin = self.message_actor(db, data)
            policy = resources.policy(self.worktrees)
            if not policy:
                return {"enabled": False, "reason": None}
            target = (
                dict(actor)
                if actor
                else {
                    "id": "",
                    "directory": origin,
                    "writable": True,
                    "managed": False,
                }
            )
            if actor and actor["status"] != "running":
                raise Conflict("Only a running task can check resources for a build")
            pressure = resources.check(db, policy, self.worktrees, target)
            last_cleanup = (
                [
                    dict(row)
                    for row in db.execute(
                        """SELECT g.allocation_id, g.kind, g.attempted_at, g.outcome, g.detail, g.artifact_bytes
                       FROM coord_resource_cleanup g
                       WHERE (
                           g.kind = 'workspace' AND g.allocation_id IN (
                               SELECT id FROM coord_workspaces WHERE coordinator = ? AND coordinator_directory = ?
                           )
                       ) OR (
                           g.kind <> 'workspace' AND g.allocation_id IN (
                               SELECT id FROM coord_workflow_tasks WHERE coordinator = ? AND coordinator_directory = ?
                           )
                       )
                       ORDER BY g.attempted_at DESC LIMIT 20""",
                        (owner, origin, owner, origin),
                    )
                ]
                if actor is None
                else []
            )
            return {"enabled": True, **pressure, "cleanup": last_cleanup}

    def handle(self, operation: str, data: dict) -> dict:
        if operation == "integration":
            return integration(self.workspaces, data)
        if operation == "schedule":
            with self.transaction() as db:
                status = scheduling.command(db, data)
                exhausted = budgets.blocked_scopes(db, canonical(data["origin"])).get(
                    data["session"]
                )
                if exhausted:
                    status["recommended_executors"] = 0
                    status["budget_exhausted"] = exhausted
                    for task in status["waiting"]:
                        if not task["blocked_by"]:
                            task["blocked_by"] = "budget"
                policy = resources.policy(self.worktrees)
                if policy:
                    for task in status["waiting"]:
                        if task["blocked_by"]:
                            continue
                        row = self.task(db, task["id"])
                        pressure = resources.check(db, policy, self.worktrees, row)
                        if pressure["reason"]:
                            task["blocked_by"] = pressure["reason"]
                            task["resources"] = pressure
                    ready = sum(
                        task["blocked_by"] is None for task in status["waiting"]
                    )
                    status["recommended_executors"] = min(
                        ready, status["recommended_executors"]
                    )
                return status
        handlers = {
            "desktop": self.desktop,
            "desktop-command": self.desktop_command,
            "desktop-read": self.desktop_read,
            "roles": self.roles,
            "handoff": self.request_handoff,
            "workspace-create": self.workspaces.create,
            "workspace-list": self.workspaces.list,
            "workspace-candidates": self.workspaces.recovery_candidates,
            "workspace-recover": self.workspaces.recover,
            "workspace-remove": self.workspaces.remove,
            "resource-check": self.check_resources,
            "context": self.context,
            "create": self.create,
            "decision": self.project_decision,
            "conflicts": self.conflicts,
            "checkpoint": self.checkpoint,
            "stopped": self.stopped,
            "report": self.report,
            "decide": self.decide,
            "send": self.send_message,
            "recipients": self.message_recipients,
            "inbox": self.message_inbox,
        }
        handler = handlers.get(operation)
        if handler:
            return handler(data)
        match operation:
            case "experience":
                origin = canonical(message_string(data.get("origin"), 8_192, "origin"))
                if data.get("action") == "save":
                    with self.transaction() as db:
                        return experience.command(db, origin, data)
                with self.store._conn() as db, db:
                    db.execute("BEGIN")
                    return experience.command(db, origin, data)
            case "budget":
                with self.transaction() as db:
                    return budgets.report(db, canonical(data["origin"]), data)
            case "budget-sessions":
                coordinator = data.get("session")
                if coordinator is not None and data.get("agent") != "coord-coordinator":
                    raise Forbidden("Only the coordinator can refresh the budget")
                with self.store._conn() as db:
                    return {
                        "sessions": budgets.watch(
                            db, canonical(data["origin"]), coordinator
                        )
                    }
            case "budget-record":
                with self.transaction() as db:
                    return {
                        "recorded": budgets.record(db, canonical(data["origin"]), data)
                    }
            case "dispatch":
                return self.dispatch(data["origin"])
            case "bind":
                return self.bound(data["id"], data["session"], data.get("revision"))
            case "failed":
                return self.failed(data["id"], data["message"], data.get("revision"))
            case "started":
                return self.started(data["id"], data["revision"], data)
            case "session-ended":
                return self.session_ended(data["session"], deleted=data["deleted"])
            case "cleanup":
                return self.cleanup(data["id"], data["session"])
        connection = (
            self.transaction if operation in {"ack", "defer"} else self.store._conn
        )
        with connection() as db:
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
                    origin = canonical(data["origin"])
                    blocked = budgets.blocked_scopes(db, origin)
                    notices = db.execute(
                        """SELECT m.*, t.coordinator FROM coord_workflow_messages m JOIN coord_workflow_tasks t ON t.id = m.task_id
                           WHERE t.coordinator_directory = ? AND m.delivered = 0 AND m.retry_after <= ?
                           AND NOT EXISTS (SELECT 1 FROM coord_pending_handoffs h WHERE h.session_id = m.recipient)
                           AND NOT EXISTS (SELECT 1 FROM coord_workflow_recovery r WHERE r.replaced_session = m.recipient)
                            AND NOT EXISTS (
                                SELECT 1 FROM coord_workflow_tasks worker
                                JOIN coord_task_scheduling s ON s.task_id = worker.id
                                WHERE worker.session_id = m.recipient AND s.awaiting_slot = 1
                            )
                           ORDER BY m.rowid""",
                        (origin, now_ts()),
                    )
                    return {
                        "notifications": [
                            {
                                key: value
                                for key, value in dict(row).items()
                                if key != "coordinator"
                            }
                            for row in notices
                            if row["recipient"] == row["coordinator"]
                            or row["coordinator"] not in blocked
                        ][:20]
                        + self.pending_direct_messages(db, origin, blocked)
                    }
                case "ack":
                    if data["id"].startswith("direct-"):
                        self.settle_direct_message(db, operation, data)
                        return {"ok": True}
                    db.execute(
                        "UPDATE coord_workflow_messages SET delivered = 1 WHERE id = ?",
                        (data["id"],),
                    )
                    return {"ok": True}
                case "defer":
                    if data["id"].startswith("direct-"):
                        self.settle_direct_message(db, operation, data)
                        return {"ok": True}
                    db.execute(
                        "UPDATE coord_workflow_messages SET retry_after = ? WHERE id = ?",
                        (now_ts() + 30, data["id"]),
                    )
                    return {"ok": True}
        raise NotFound("Unknown workflow operation")
