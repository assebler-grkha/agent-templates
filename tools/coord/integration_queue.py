"""Verify an ordered set of accepted commits in a dedicated Coord workspace."""

from __future__ import annotations

import json
import subprocess

from core import Conflict, Forbidden, Invalid, NotFound
from workspaces import WorkspaceManager, active_checkout_tasks
from worktrees import canonical, checkout, git


def clean_head(directory: str, git_dir: str, branch: str) -> str:
    if checkout(directory) != (directory, git_dir, branch):
        raise Conflict("The reserved Git checkout has changed")
    if git(directory, "status", "--porcelain", "--untracked-files=all").stdout:
        raise Conflict("Commit or move local changes before integration")
    if not git(
        directory, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
    ).returncode:
        raise Conflict("Finish the pending merge before continuing")
    return git(directory, "rev-parse", "HEAD").stdout.strip()


def select_commits(db, workspace: dict, ids: list[str]) -> list[dict]:
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(item, str) for item in ids)
    ):
        raise Invalid("Provide the ordered list of accepted task IDs")
    if len(set(ids)) != len(ids):
        raise Invalid("Task IDs must be unique")
    items = []
    for task_id in ids:
        task = db.execute(
            """SELECT * FROM coord_workflow_tasks WHERE id = ? AND coordinator = ?
               AND git_dir = ? AND status = 'accepted' AND managed = 1""",
            (task_id, workspace["coordinator"], workspace["git_dir"]),
        ).fetchone()
        if not task:
            raise Forbidden(
                "Use accepted tasks with their own Coord worktrees in this repository"
            )
        if task["base"] != workspace["base"]:
            raise Conflict(
                "The task and integration workspace must share a base branch"
            )
        if active_checkout_tasks(
            db, task["directory"], task["git_dir"], task["branch"]
        ):
            raise Conflict("The source worktree is still in use")
        commit = clean_head(task["directory"], task["git_dir"], task["branch"])
        items.append({"id": task_id, "commit": commit})
    return items


def prepare(db, workspace: dict, data: dict) -> dict:
    directory = workspace["directory"]
    if workspace["status"] != "ready" or active_checkout_tasks(
        db, directory, workspace["git_dir"], workspace["branch"]
    ):
        raise Conflict("Choose a free integration workspace")
    head = clean_head(directory, workspace["git_dir"], workspace["branch"])
    if (
        head != workspace["base_commit"]
        or head != git(directory, "rev-parse", workspace["base"]).stdout.strip()
    ):
        raise Conflict("Create a fresh workspace from the current base")
    items = select_commits(db, workspace, data.get("task_ids"))
    db.execute(
        """INSERT INTO coord_integration_queues(workspace_id, items, head, state, position)
           VALUES (?, ?, ?, 'ready', 0)""",
        (workspace["id"], json.dumps(items), head),
    )
    db.execute(
        "UPDATE coord_workspaces SET status = 'integrating' WHERE id = ?",
        (workspace["id"],),
    )
    return dict(items=items, head=head, state="ready", position=0)


def merge_next(workspace: dict, queue: dict) -> None:
    if queue["state"] not in {"ready", "blocked"}:
        raise Conflict("Check the previous merge before advancing")
    directory = workspace["directory"]
    item = queue["items"][queue["position"]]
    head = clean_head(directory, workspace["git_dir"], workspace["branch"])
    if head == queue["head"]:
        # A merge may have finished before its SQLite update. Never repeat a
        # merge on top of a changed HEAD or silently choose another branch tip.
        result = git(
            directory,
            "merge",
            "--no-ff",
            "--no-edit",
            "--no-autostash",
            "--no-gpg-sign",
            item["commit"],
            check=False,
        )
        if result.returncode:
            queue.update(
                state="blocked", error=(result.stderr or result.stdout).strip()[:2000]
            )
            return
        head = clean_head(directory, workspace["git_dir"], workspace["branch"])
    if head != queue["head"]:
        parents = git(directory, "show", "-s", "--format=%P", head).stdout.split()
        if parents != [queue["head"], item["commit"]]:
            raise Conflict("Expected a merge commit with the planned parents")
    elif git(
        directory, "merge-base", "--is-ancestor", item["commit"], head, check=False
    ).returncode:
        raise Conflict("The planned commit has not been merged")
    queue.update(state="checking", head=head, error=None)


def record_check(workspace: dict, queue: dict, data: dict) -> None:
    if queue["state"] not in {"checking", "failed"}:
        raise Conflict("Merge the next commit before recording a check")
    details = data.get("details")
    if not isinstance(details, str) or not details.strip() or len(details) > 4000:
        raise Invalid("Provide the command and result in 1–4000 characters")
    if (
        clean_head(workspace["directory"], workspace["git_dir"], workspace["branch"])
        != queue["head"]
    ):
        raise Conflict("The checked HEAD changed")
    item = queue["items"][queue["position"]]
    item.update(checked_head=queue["head"], evidence=details, result=data["action"])
    if data["action"] == "fail":
        queue["state"] = "failed"
        return
    queue["position"] += 1
    queue["state"] = "complete" if queue["position"] == len(queue["items"]) else "ready"


def integration(manager: WorkspaceManager, data: dict) -> dict:
    owner = manager._owner(data)
    action = data.get("action")
    with manager.transaction() as db:
        workspace = manager._owned(db, data["workspace_id"], owner)
        if workspace["coordinator_directory"] != canonical(data["origin"]):
            raise Forbidden("Open the coordinator's project to manage this queue")
        row = db.execute(
            "SELECT * FROM coord_integration_queues WHERE workspace_id = ?",
            (workspace["id"],),
        ).fetchone()
        if not row:
            if action != "plan":
                raise NotFound("Integration queue not found")
            queue = prepare(db, workspace, data)
        else:
            queue = dict(row)
            queue["items"] = json.loads(row["items"])
            if action == "plan" and data.get("task_ids") != [
                item["id"] for item in queue["items"]
            ]:
                raise Conflict("This workspace already has a different plan")
            if action not in {"plan", "status"}:
                advance(db, workspace, queue, data)
        return {
            **queue,
            "directory": workspace["directory"],
            "workspace_id": workspace["id"],
        }


def advance(db, workspace: dict, queue: dict, data: dict) -> None:
    if workspace["status"] != "integrating":
        raise Conflict("This queue has already finished")
    if (
        type(data.get("position")) is not int
        or data.get("head") != queue["head"]
        or data["position"] != queue["position"]
    ):
        raise Conflict("Read the current queue position and HEAD")
    if data["action"] == "merge":
        try:
            merge_next(workspace, queue)
        except subprocess.TimeoutExpired:
            queue.update(
                state="blocked",
                error="Git timed out. Inspect the worktree before retrying.",
            )
    elif data["action"] in {"pass", "fail"}:
        record_check(workspace, queue, data)
    else:
        raise Invalid("Unknown integration action")
    db.execute(
        """UPDATE coord_integration_queues SET items = ?, head = ?, state = ?, position = ?,
           error = ? WHERE workspace_id = ?""",
        (
            json.dumps(queue["items"], ensure_ascii=False),
            queue["head"],
            queue["state"],
            queue["position"],
            queue.get("error"),
            workspace["id"],
        ),
    )
    if queue["state"] == "complete":
        db.execute(
            "UPDATE coord_workspaces SET status = 'ready' WHERE id = ?",
            (workspace["id"],),
        )
