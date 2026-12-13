"""Read-only comparison of planned and observed changes across Coord tasks."""

from __future__ import annotations

import json
import os
import re
import subprocess
from itertools import combinations, islice
from pathlib import Path
from time import monotonic
from typing import Iterator, TypedDict

from core import Conflict, Invalid
from worktrees import canonical, checkout

MAX_TASKS = 20
MAX_DECLARATIONS = 20
MAX_REPORTED_PATHS = 25
MAX_FINDINGS = 50
GIT_SCAN_SECONDS = 45


class Contract(TypedDict):
    name: str
    role: str
    version: str
    path: str


def bounded_text(value: object, size: int, field: str) -> str:
    if isinstance(value, str) and value.strip() == value and value:
        try:
            if len(value.encode("utf-8")) <= size and all(
                ord(char) >= 32 and ord(char) != 127 for char in value
            ):
                return value
        except UnicodeEncodeError as error:
            raise Invalid(f"{field} must be valid UTF-8") from error
    raise Invalid(f"{field} must contain 1–{size} UTF-8 bytes of text")


def repo_path(value: object, *, subtree: bool = False) -> str:
    path = bounded_text(value, 512, "Path")
    parts = (path.removesuffix("/") if subtree else path).split("/")
    if (
        "\\" in path
        or ":" in path
        or any(part.casefold() in {"", ".", "..", ".git"} for part in parts)
    ):
        raise Invalid("Use a repository-relative path with / separators")
    return path


def task_ids(value: object) -> list[str]:
    if not isinstance(value, list) or not 2 <= len(value) <= MAX_TASKS:
        raise Invalid(f"Provide 2–{MAX_TASKS} distinct Coord task IDs")
    ids = [bounded_text(item, 128, "Task ID") for item in value]
    if len(set(ids)) != len(ids):
        raise Invalid("Provide distinct Coord task IDs")
    return ids


def declarations(data: dict) -> dict:
    result: dict = {}
    if "work_areas" in data:
        areas = data["work_areas"]
        if not isinstance(areas, list) or len(areas) > MAX_DECLARATIONS:
            raise Invalid(
                f"work_areas must be an array of up to {MAX_DECLARATIONS} paths"
            )
        paths = [repo_path(area, subtree=True) for area in areas]
        if len(set(paths)) != len(paths):
            raise Invalid("work_areas must contain distinct paths")
        result["work_areas"] = paths
    if "contracts" in data:
        entries = data["contracts"]
        if not isinstance(entries, list) or len(entries) > MAX_DECLARATIONS:
            raise Invalid(
                f"contracts must be an array of up to {MAX_DECLARATIONS} entries"
            )
        contracts: list[Contract] = []
        keys: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {
                "name",
                "role",
                "version",
                "path",
            }:
                raise Invalid("Each contract needs name, role, version and path")
            role = bounded_text(entry["role"], 8, "Contract role")
            if role not in ("producer", "consumer"):
                raise Invalid("Contract role must be producer or consumer")
            name = bounded_text(entry["name"], 128, "Contract name")
            if (name, role) in keys:
                raise Invalid("Declare each contract name and role only once per task")
            keys.add((name, role))
            contracts.append(
                Contract(
                    name=name,
                    role=role,
                    version=bounded_text(entry["version"], 64, "Contract version"),
                    path=repo_path(entry["path"]),
                )
            )
        result["contracts"] = contracts
    return result


def git_read(root: str, deadline: float, *args: str) -> bytes:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("Git conflict scan", GIT_SCAN_SECONDS)
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", root, *args],
        capture_output=True,
        timeout=min(remaining, 7),
        check=False,
    )
    if result.returncode:
        raise Conflict("Could not read the managed checkout")
    return result.stdout


def changed_paths(root: str, base: str, deadline: float) -> set[str]:
    head = (
        git_read(root, deadline, "rev-parse", "--verify", "HEAD")
        .strip()
        .decode("ascii")
    )
    committed = git_read(
        root,
        deadline,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        base,
        head,
        "--",
    )
    local = git_read(
        root,
        deadline,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--no-renames",
        "--ignore-submodules=none",
    )
    if git_read(root, deadline, "rev-parse", "--verify", "HEAD").strip() != head.encode(
        "ascii"
    ):
        raise Conflict("Checkout moved during the conflict scan")
    paths = committed.split(b"\0")[:-1]
    paths.extend(entry[3:] for entry in local.split(b"\0")[:-1])
    return {path.decode("utf-8") for path in paths}


def git_changes(
    worktrees: Path, task: dict, deadline: float
) -> tuple[set[str], str, str | None]:
    identifier = task["workspace_id"] or task["id"]
    if task["workspace_id"]:
        root, base = task["workspace_directory"], task["workspace_base_commit"]
        if (
            task["workspace_status"] != "ready"
            or task["workspace_coordinator"] != task["coordinator"]
            or task["workspace_git_dir"] != task["git_dir"]
            or task["workspace_branch"] != task["branch"]
        ):
            return set(), "unavailable", "workspace_not_ready"
    elif task["managed"]:
        root, base = task["directory"], task["base_commit"]
    else:
        return set(), "unavailable", "unmanaged_checkout"
    if (
        root != str(Path(canonical(worktrees)) / identifier)
        or task["repository"] != root
        or task["branch"] != f"refs/heads/coord/{identifier}"
        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base or "")
    ):
        return set(), "unavailable", "allocation_mismatch"
    if not Path(root).is_dir():
        return set(), "unavailable", "checkout_missing"
    try:
        expected = (root, task["git_dir"], task["branch"])
        if canonical(root) != root or checkout(root) != expected:
            return set(), "unavailable", "checkout_changed"
        paths = changed_paths(root, base, deadline)
        if canonical(root) != root or checkout(root) != expected:
            return set(), "unavailable", "checkout_changed"
    except UnicodeError:
        return set(), "unavailable", "unsupported_path_encoding"
    except (Conflict, OSError, subprocess.TimeoutExpired):
        return set(), "unavailable", "git_read_failed"
    if task["workspace_id"]:
        return paths, "partial", "shared_workspace_checkout"
    return paths, "observed", None


def path_key(path: str) -> str:
    return path.casefold() if os.name == "nt" else path


def covers(area: str, path: str) -> bool:
    area, path = path_key(area), path_key(path)
    return area == path or (area.endswith("/") and path.startswith(area))


def overlaps(left: str, right: str) -> bool:
    left = path_key(left).removesuffix("/")
    right = path_key(right).removesuffix("/")
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def ancestors(path: str) -> Iterator[str]:
    parent, separator, _ = path.rpartition("/")
    while separator:
        yield parent
        parent, separator, _ = parent.rpartition("/")


def planned_path_findings(
    left: dict, right: dict, left_paths: dict[str, str], right_paths: dict[str, str]
) -> Iterator[dict]:
    groups = (
        (left["work_areas"], right["work_areas"], "declared", "declared"),
        (left["work_areas"], right_paths.values(), "declared", "git"),
        (left_paths.values(), right["work_areas"], "git", "declared"),
    )
    for first, second, first_source, second_source in groups:
        for a in first:
            for b in second:
                if overlaps(a, b):
                    yield {
                        "kind": "path_overlap",
                        "task_ids": [left["id"], right["id"]],
                        "paths": [a, b],
                        "sources": [first_source, second_source],
                    }


def path_findings(
    left: dict, right: dict, left_paths: dict[str, str], right_paths: dict[str, str]
) -> Iterator[dict]:
    for key in sorted(left_paths.keys() & right_paths.keys()):
        yield {
            "kind": "path_overlap",
            "task_ids": [left["id"], right["id"]],
            "paths": [left_paths[key], right_paths[key]],
            "sources": ["git", "git"],
        }
    for key in left_paths:
        for parent in ancestors(key):
            if parent in right_paths:
                yield {
                    "kind": "path_overlap",
                    "task_ids": [left["id"], right["id"]],
                    "paths": [left_paths[key], right_paths[parent]],
                    "sources": ["git", "git"],
                }
    for key in right_paths:
        for parent in ancestors(key):
            if parent in left_paths:
                yield {
                    "kind": "path_overlap",
                    "task_ids": [left["id"], right["id"]],
                    "paths": [left_paths[parent], right_paths[key]],
                    "sources": ["git", "git"],
                }
    yield from planned_path_findings(left, right, left_paths, right_paths)


def contract_findings(left: dict, right: dict) -> Iterator[dict]:
    for producer_task, consumer_task in ((left, right), (right, left)):
        consumers = {
            item["name"]: item
            for item in consumer_task["contracts"]
            if item["role"] == "consumer"
        }
        for producer in producer_task["contracts"]:
            consumer = consumers.get(producer["name"])
            if (
                producer["role"] == "producer"
                and consumer
                and producer["version"] != consumer["version"]
            ):
                yield {
                    "kind": "contract_version",
                    "contract": producer["name"],
                    "task_ids": [producer_task["id"], consumer_task["id"]],
                    "producer": {
                        "task_id": producer_task["id"],
                        "version": producer["version"],
                        "path": producer["path"],
                    },
                    "consumer": {
                        "task_id": consumer_task["id"],
                        "version": consumer["version"],
                        "path": consumer["path"],
                    },
                }


def inspect_conflicts(worktrees: Path, tasks: list[dict]) -> dict:
    deadline = monotonic() + GIT_SCAN_SECONDS
    evidence: dict[str, dict[str, str]] = {}
    summaries = []
    for task in tasks:
        git_paths, status, reason = git_changes(worktrees, task, deadline)
        paths = sorted(git_paths)
        evidence[task["id"]] = {path_key(path): path for path in paths}
        brief = json.loads(task["brief"])
        areas = brief.get("work_areas", [])
        outside = (
            [path for path in paths if not any(covers(area, path) for area in areas)]
            if status != "unavailable" and areas
            else None
        )
        summaries.append(
            {
                "id": task["id"],
                "work_areas": areas,
                "contracts": brief.get("contracts", []),
                "git": {
                    "status": status,
                    "reason": reason,
                    "paths": paths[:MAX_REPORTED_PATHS],
                    "path_count": len(paths),
                    "paths_truncated": len(paths) > MAX_REPORTED_PATHS,
                    "outside_work_areas": outside[:MAX_REPORTED_PATHS]
                    if outside is not None
                    else None,
                    "outside_work_areas_count": len(outside)
                    if outside is not None
                    else None,
                },
            }
        )
    pairs = list(combinations(summaries, 2))
    contract_matches = (
        item for left, right in pairs for item in contract_findings(left, right)
    )
    path_matches = (
        item
        for left, right in pairs
        for item in path_findings(
            left, right, evidence[left["id"]], evidence[right["id"]]
        )
    )
    findings = list(islice(contract_matches, MAX_FINDINGS + 1))
    findings.extend(islice(path_matches, max(0, MAX_FINDINGS + 1 - len(findings))))
    return {
        "tasks": summaries,
        "conflicts": findings[:MAX_FINDINGS],
        "conflicts_truncated": len(findings) > MAX_FINDINGS,
        "limitations": [
            "Paths indicate possible overlap. Git observations may change while tasks are running.",
            "Git paths cover committed, staged, unstaged and untracked non-ignored changes. Submodules are reported by their root paths.",
            "A shared workspace snapshot covers the whole checkout from its allocation base.",
            "Contract checks compare explicit exact versions, without inferring code or compatibility.",
        ],
    }
