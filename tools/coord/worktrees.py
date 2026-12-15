"""Git checkout validation and managed worktree operations for Coord."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from core import Conflict, Invalid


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
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
    )
    if check and result.returncode:
        raise Conflict(result.stderr.strip() or f"Git failed ({result.returncode})")
    return result


def checkout(directory: str) -> tuple[str, str, str]:
    paths = git(
        directory,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-common-dir",
    ).stdout.splitlines()
    if len(paths) != 2:
        raise Conflict("Could not identify the Git checkout and common directory")
    root, git_dir = map(canonical, paths)
    branch = git(directory, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    return root, git_dir, branch


def allocation(
    worktrees: Path, identifier: str, repository: str, base: str
) -> tuple[str, str, str]:
    if not base.startswith("refs/heads/"):
        raise Invalid("The worktree base must be a local branch (refs/heads/...)")
    commit = git(repository, "show-ref", "--verify", "--hash", base).stdout.strip()
    directory = str(Path(canonical(worktrees)) / identifier)
    if canonical(directory) != directory:
        raise Conflict("The allocated path resolves outside its expected location")
    return directory, f"refs/heads/coord/{identifier}", commit


def prepare_worktree(worktrees: Path, task: dict) -> None:
    directory, branch, git_dir, commit = (
        task[field] for field in ("directory", "branch", "git_dir", "base_commit")
    )
    if canonical(directory) != directory:
        raise Conflict("The allocated path resolves outside its expected location")
    if Path(directory).exists():
        return
    worktrees.mkdir(parents=True, exist_ok=True)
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


def remove_worktree(worktrees: Path, task: dict) -> None:
    task_id = task["id"]
    branch, base, directory, git_dir = (
        task[field] for field in ("branch", "base", "directory", "git_dir")
    )
    expected_branch = f"refs/heads/coord/{task_id}"
    expected_directory = str(Path(canonical(worktrees)) / task_id)
    if (
        branch != expected_branch
        or directory != expected_directory
        or canonical(directory) != directory
    ):
        raise Conflict("The worktree does not match the stored Coord allocation")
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
        if checkout(directory) != (directory, git_dir, branch):
            raise Conflict("The managed checkout or its branch changed")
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
        short = branch.removeprefix("refs/heads/")
        git(
            git_dir,
            "-c",
            f"branch.{short}.remote=.",
            "-c",
            f"branch.{short}.merge={base}",
            "branch",
            "-d",
            short,
        )
