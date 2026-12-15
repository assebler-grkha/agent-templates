"""Named worktrees that the coordinator can reuse across tasks."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import resources
from core import Conflict, Forbidden, Invalid, NotFound, iso_now, new_id
from worktrees import (
    allocation,
    canonical,
    checkout,
    git,
    prepare_worktree,
    remove_worktree,
)


def active_checkout_tasks(
    db: sqlite3.Connection,
    repository: str,
    git_dir: str,
    branch: str,
    writable: bool = True,
) -> list[dict]:
    rows = db.execute(
        """SELECT id, title, status FROM coord_workflow_tasks
           WHERE status NOT IN ('accepted', 'cancelled')
           AND (repository = ? OR (git_dir = ? AND branch <> '' AND branch = ?)
                OR instr(repository, ?) = 1 OR instr(?, rtrim(repository, ?) || ?) = 1)
           AND (writable OR ?) ORDER BY created_at, id""",
        (
            repository,
            git_dir,
            branch,
            repository.rstrip(os.sep) + os.sep,
            repository,
            os.sep,
            os.sep,
            writable,
        ),
    )
    return [dict(row) for row in rows]


def workspace_for_task(
    db: sqlite3.Connection, data: dict, coordinator: str
) -> tuple[str, str, str, str, str | None]:
    workspace_id = data.get("workspace_id")
    directory = data.get("directory")
    if workspace_id:
        if directory or data.get("worktree") or data.get("base"):
            raise Invalid("Choose the workspace ID or directory and worktree options")
        row = db.execute(
            "SELECT * FROM coord_workspaces WHERE id = ? AND coordinator = ?",
            (workspace_id, coordinator),
        ).fetchone()
        if not row:
            raise NotFound("Coord workspace not found")
        directory = row["directory"]
        if row["status"] != "ready":
            raise Conflict("The workspace is not ready for tasks")
    source = Path(directory or "")
    if not source.is_absolute() or not source.is_dir():
        raise Invalid(
            "Provide a workspace ID or an existing absolute working directory"
        )
    directory = canonical(source)
    repository, git_dir, branch = checkout(directory)
    owned = db.execute(
        """SELECT * FROM coord_workspaces WHERE status <> 'removed'
           AND (directory = ? OR instr(?, directory || ?) = 1)
           ORDER BY length(directory) DESC LIMIT 1""",
        (repository, directory, os.sep),
    ).fetchone()
    if owned:
        if owned["coordinator"] != coordinator:
            raise Forbidden("The workspace belongs to a different coordinator")
        if repository != owned["directory"]:
            raise Conflict(
                "Choose a separate worktree for a repository nested in a Coord workspace"
            )
        if owned["status"] != "ready" or (git_dir, branch) != (
            owned["git_dir"],
            owned["branch"],
        ):
            raise Conflict("The managed checkout or its branch changed")
    if workspace_id and (not owned or owned["id"] != workspace_id):
        raise Conflict("The workspace does not match the stored Coord allocation")
    return directory, repository, git_dir, branch, owned["id"] if owned else None


class WorkspaceManager:
    def __init__(
        self,
        worktrees: Path,
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
    ) -> None:
        self.worktrees = worktrees
        self.transaction = transaction

    @staticmethod
    def _owner(data: dict) -> str:
        if data.get("agent") != "coord-coordinator" or not data.get("session"):
            raise Forbidden("Use the Coord coordinator to manage workspaces")
        return data["session"]

    @staticmethod
    def _owned(db: sqlite3.Connection, workspace_id: str, owner: str) -> dict:
        row = db.execute(
            "SELECT * FROM coord_workspaces WHERE id = ? AND coordinator = ?",
            (workspace_id, owner),
        ).fetchone()
        if not row:
            raise NotFound("Coord workspace not found")
        return dict(row)

    def _reserve(self, data: dict, owner: str) -> dict:
        with self.transaction() as db:
            existing = db.execute(
                "SELECT * FROM coord_workspaces WHERE coordinator = ? AND request_key = ?",
                (owner, data["key"]),
            ).fetchone()
            if existing:
                return dict(existing)
            previous = db.execute(
                "SELECT workspace_id FROM coord_workspace_create_requests WHERE coordinator = ? AND request_key = ?",
                (owner, data["key"]),
            ).fetchone()
            if previous:
                return self._owned(db, previous["workspace_id"], owner)
            name = data.get("name", "").strip()
            if not name or len(name) > 80:
                raise Invalid("The workspace name must contain 1 to 80 characters")
            _, repository, git_dir, branch, _ = workspace_for_task(db, data, owner)
            base = data.get("base") or branch
            same_name = db.execute(
                "SELECT * FROM coord_workspaces WHERE coordinator = ? AND git_dir = ? AND name_key = ? AND status <> 'removed'",
                (owner, git_dir, name.casefold()),
            ).fetchone()
            if same_name:
                if same_name["base"] != base:
                    raise Conflict(
                        "A workspace with this name already uses a different base branch"
                    )
                db.execute(
                    "INSERT INTO coord_workspace_create_requests (coordinator, request_key, workspace_id) VALUES (?,?,?)",
                    (owner, data["key"], same_name["id"]),
                )
                return dict(same_name)
            identifier = new_id("workspace")
            directory, ref, commit = allocation(
                self.worktrees, identifier, repository, base
            )
            db.execute(
                """INSERT INTO coord_workspaces (id, coordinator, coordinator_directory, request_key, name, name_key, directory,
                   git_dir, branch, base, base_commit, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    identifier,
                    owner,
                    canonical(data["origin"]),
                    data["key"],
                    name,
                    name.casefold(),
                    directory,
                    git_dir,
                    ref,
                    base,
                    commit,
                    "creating",
                    iso_now(),
                ),
            )
            return self._owned(db, identifier, owner)

    def create(self, data: dict) -> dict:
        owner = self._owner(data)
        reserved = self._reserve(data, owner)
        blocked = None
        with self.transaction() as db:
            workspace = self._owned(db, reserved["id"], owner)
            if workspace["status"] == "creating":
                policy = resources.policy(self.worktrees)
                if policy:
                    check = resources.check(
                        db,
                        policy,
                        self.worktrees,
                        dict(workspace, writable=True, managed=True),
                    )
                    if check["reason"]:
                        db.execute(
                            "DELETE FROM coord_workspaces WHERE id = ? AND status = 'creating'",
                            (workspace["id"],),
                        )
                        blocked = check["reason"]
                if blocked is None:
                    prepare_worktree(self.worktrees, workspace)
                    directory = workspace["directory"]
                    if checkout(directory) != (
                        directory,
                        workspace["git_dir"],
                        workspace["branch"],
                    ):
                        raise Conflict(
                            "The workspace does not match the stored Coord allocation"
                        )
                    db.execute(
                        "UPDATE coord_workspaces SET status = 'ready' WHERE id = ?",
                        (workspace["id"],),
                    )
                    workspace["status"] = "ready"
        if blocked is not None:
            raise Conflict(f"Workspace creation is waiting for {blocked}")
        return workspace

    def list(self, data: dict) -> dict:
        owner = self._owner(data)
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM coord_workspaces WHERE coordinator = ? AND status <> 'removed' ORDER BY created_at, id",
                (owner,),
            )
            workspaces = [dict(row) for row in rows]
            for workspace in workspaces:
                workspace["active_tasks"] = active_checkout_tasks(
                    db,
                    workspace["directory"],
                    workspace["git_dir"],
                    workspace["branch"],
                )
            return {"workspaces": workspaces}

    @staticmethod
    def _candidates(
        db: sqlite3.Connection, origin: str, owner: str
    ) -> list[sqlite3.Row]:
        legacy_git_dir = None
        if db.execute(
            """SELECT 1 FROM coord_workspaces WHERE coordinator_directory IS NULL
               AND coordinator <> ? AND status <> 'removed' LIMIT 1""",
            (owner,),
        ).fetchone():
            location = git(
                origin,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
                check=False,
            )
            if not location.returncode:
                legacy_git_dir = canonical(location.stdout.strip())
        return db.execute(
            """SELECT id, name, coordinator FROM coord_workspaces
               WHERE coordinator <> ? AND status <> 'removed'
                 AND (coordinator_directory = ? OR (coordinator_directory IS NULL AND git_dir = ?))
               ORDER BY coordinator, created_at, id""",
            (owner, origin, legacy_git_dir),
        ).fetchall()

    def recovery_candidates(self, data: dict) -> dict:
        owner = self._owner(data)
        origin = canonical(data["origin"])
        with self.transaction() as db:
            return {
                "candidates": [dict(row) for row in self._candidates(db, origin, owner)]
            }

    def recover(self, data: dict) -> dict:
        owner = self._owner(data)
        previous = data["owner_session"]
        origin = canonical(data["origin"])
        with self.transaction() as db:
            candidates = [
                row["id"]
                for row in self._candidates(db, origin, owner)
                if row["coordinator"] == previous
            ]
            if not candidates:
                raise NotFound(
                    "No workspaces of that coordinator in the current project"
                )
            if db.execute(
                """SELECT 1 FROM coord_workflow_dependencies d
                   JOIN coord_workflow_tasks dependent ON dependent.id = d.task_id
                   JOIN coord_workflow_tasks prerequisite ON prerequisite.id = d.dependency_id
                   WHERE dependent.coordinator = ? AND prerequisite.coordinator = ?
                     AND (dependent.coordinator_directory = ?) <> (prerequisite.coordinator_directory = ?)
                   LIMIT 1""",
                (previous, previous, origin, origin),
            ).fetchone():
                raise Conflict(
                    "Recovery would split dependent tasks between coordinators"
                )
            # A workspace cannot have its ownership transferred apart from a live task using it.
            for workspace_id in candidates:
                if db.execute(
                    """SELECT 1 FROM coord_workflow_tasks WHERE workspace_id = ? AND coordinator_directory <> ?
                       AND status NOT IN ('accepted','cancelled') LIMIT 1""",
                    (workspace_id, origin),
                ).fetchone():
                    raise Conflict(
                        "A workspace is reserved by a workflow in another directory"
                    )
            try:
                db.executemany(
                    "UPDATE coord_workspaces SET coordinator = ?, coordinator_directory = ? WHERE id = ?",
                    ((owner, origin, workspace_id) for workspace_id in candidates),
                )
            except sqlite3.IntegrityError as error:
                raise Conflict(
                    "Recover into a coordinator without a workspace of the same name"
                ) from error
            db.execute(
                """UPDATE coord_workflow_messages SET recipient = ?, retry_after = 0
                   WHERE recipient = ? AND delivered = 0 AND task_id IN (
                       SELECT id FROM coord_workflow_tasks WHERE coordinator = ? AND coordinator_directory = ?
                   )""",
                (owner, previous, previous, origin),
            )
            tasks = db.execute(
                """UPDATE coord_workflow_tasks SET coordinator = ?, requester = CASE WHEN requester = ? THEN ? ELSE requester END
                   WHERE coordinator = ? AND coordinator_directory = ?""",
                (owner, previous, owner, previous, origin),
            )
            return {"workspace_ids": candidates, "task_count": tasks.rowcount}

    def remove(self, data: dict, *, idle_seconds: int = 0) -> dict:
        owner = self._owner(data)
        with self.transaction() as db:
            workspace = self._owned(db, data["id"], owner)
            if workspace["status"] == "removed":
                return workspace
            if workspace["status"] == "integrating":
                raise Conflict(
                    "Finish verification of the integration queue before cleanup"
                )
            users = active_checkout_tasks(
                db, workspace["directory"], workspace["git_dir"], workspace["branch"]
            )
            if users:
                raise Conflict(f"The workspace is reserved by {users[0]['id']}")
            if (
                idle_seconds
                and db.execute(
                    """SELECT 1 FROM coord_workflow_tasks t
                   JOIN coord_workflow_activity a ON a.task_id = t.id
                   WHERE (t.workspace_id = ? OR (t.git_dir = ? AND t.branch = ?))
                   AND julianday(a.created_at) > julianday('now', ?) LIMIT 1""",
                    (
                        workspace["id"],
                        workspace["git_dir"],
                        workspace["branch"],
                        f"-{idle_seconds} seconds",
                    ),
                ).fetchone()
            ):
                raise Conflict("The workspace has recent task activity")
            remove_worktree(self.worktrees, workspace)
            db.execute(
                "UPDATE coord_workspaces SET status = 'removed' WHERE id = ?",
                (workspace["id"],),
            )
            workspace["status"] = "removed"
            return workspace
