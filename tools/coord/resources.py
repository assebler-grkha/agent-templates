"""Host admission and owned scratch storage for the OpenCode workflow."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from core import Conflict, Invalid
from scheduling import OCCUPIED

GIB = 1024**3


@dataclass(frozen=True)
class Policy:
    disk_floor: int
    artifact_floor: int
    task_disk: int
    ram_floor: int
    protected_paths: tuple[Path, ...]
    artifacts: Path
    cleanup: bool
    cleanup_grace_seconds: int
    idle_workspace_seconds: int


def integer(settings: dict, key: str, default: int) -> int:
    value = settings.get(key, default)
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        raise Invalid(f"Resource setting {key} must be a non-negative integer")
    return value


def absolute(value: object, key: str) -> Path:
    if isinstance(value, str) and Path(value).is_absolute():
        return Path(os.path.abspath(value))
    raise Invalid(f"Resource setting {key} must be an absolute path")


def policy(worktrees: Path) -> Policy | None:
    config = worktrees.parent / "resources.json"
    try:
        settings = json.loads(config.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:
        raise Invalid("Cannot read Coord resources.json") from exc
    if not isinstance(settings, dict):
        raise Invalid("Resource settings must be an object")
    unknown = settings.keys() - {
        "disk_floor_gib",
        "artifact_floor_gib",
        "task_disk_gib",
        "ram_floor_mib",
        "protected_paths",
        "artifact_root",
        "auto_cleanup",
        "cleanup_grace_seconds",
        "idle_workspace_seconds",
    }
    if unknown:
        raise Invalid("Unknown resource settings: " + ", ".join(sorted(unknown)))
    cleanup = settings.get("auto_cleanup", True)
    paths = settings.get("protected_paths", [])
    if type(cleanup) is not bool or not isinstance(paths, list):
        raise Invalid("Invalid auto_cleanup or protected_paths")
    artifacts = absolute(
        settings.get("artifact_root", str(worktrees.parent.absolute() / "artifacts")),
        "artifact_root",
    )
    checkouts = worktrees.absolute()
    if (
        not artifacts.name
        or artifacts == checkouts
        or checkouts in artifacts.parents
        or artifacts in checkouts.parents
    ):
        raise Invalid("Use a dedicated artifact directory outside the worktrees")
    safe_directory(artifacts)
    return Policy(
        integer(settings, "disk_floor_gib", 20) * GIB,
        integer(settings, "artifact_floor_gib", 1) * GIB,
        integer(settings, "task_disk_gib", 4) * GIB,
        integer(settings, "ram_floor_mib", 0) * 1024**2,
        tuple(absolute(path, "protected_paths") for path in paths),
        artifacts,
        cleanup,
        integer(settings, "cleanup_grace_seconds", 120),
        integer(settings, "idle_workspace_seconds", 0),
    )


def available_ram() -> int:
    if os.name == "nt":

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_uint32),
                ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64),
                ("available", ctypes.c_uint64),
                ("page_total", ctypes.c_uint64),
                ("page_available", ctypes.c_uint64),
                ("virtual_total", ctypes.c_uint64),
                ("virtual_available", ctypes.c_uint64),
                ("extended_available", ctypes.c_uint64),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.available)
        raise OSError("Windows memory status unavailable")
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("Available memory cannot be measured")


def existing_parent(path: Path) -> Path:
    # Let the probe fail closed for an unavailable drive. Never substitute C:.
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def reserved_tasks(db, task_id: str) -> int:
    return db.execute(
        f"""SELECT COUNT(*) FROM (
            SELECT t.id, t.status, COALESCE(s.awaiting_slot, 0) AS awaiting_slot
            FROM coord_workflow_tasks t LEFT JOIN coord_task_scheduling s ON t.id = s.task_id
            WHERE (t.writable OR t.managed) AND t.id <> ?
        ) active WHERE {OCCUPIED}""",
        (task_id,),
    ).fetchone()[0]


def check(db, config: Policy, worktrees: Path, task: dict) -> dict:
    reserve = config.task_disk * (
        reserved_tasks(db, task["id"]) + int(bool(task["writable"] or task["managed"]))
    )
    paths = dict.fromkeys(
        (worktrees.parent, Path(task["directory"]), *config.protected_paths),
        config.disk_floor,
    )
    paths.setdefault(config.artifacts, config.artifact_floor)
    existing = db.execute(
        "SELECT directory FROM coord_resource_artifacts WHERE task_id = ? AND NOT cleaned",
        (task["id"],),
    ).fetchone()
    if existing:
        paths.setdefault(Path(existing["directory"]), config.artifact_floor)
    disks = []
    ram = None
    try:
        for path, floor in paths.items():
            probe = path if path in config.protected_paths else existing_parent(path)
            disks.append(
                {
                    "path": str(path),
                    "free_bytes": shutil.disk_usage(probe).free,
                    "required_bytes": floor + reserve,
                }
            )
        for disk in disks:
            if disk["free_bytes"] < disk["required_bytes"]:
                return {"reason": "disk_space", **disk}
        if config.ram_floor:
            ram = {"free_bytes": available_ram(), "required_bytes": config.ram_floor}
            if ram["free_bytes"] < ram["required_bytes"]:
                return {"reason": "memory_pressure", **ram}
    except (OSError, ValueError):
        return {"reason": "resource_probe_failed"}
    return {"reason": None, "disks": disks, "ram": ram}


def safe_directory(path: Path) -> None:
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        attributes = getattr(info, "st_file_attributes", 0)
        if (
            not stat.S_ISDIR(info.st_mode)
            or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise Conflict("Coord scratch path contains a link or is not a directory")


def artifact_path(config: Policy, task_id: str) -> Path:
    if not re.fullmatch(r"task-[0-9a-f]{12}", task_id):
        raise Conflict("Invalid task scratch allocation")
    path = config.artifacts / task_id
    safe_directory(path)
    return path


def prepare_artifacts(db, config: Policy, task_id: str) -> str:
    row = db.execute(
        "SELECT directory FROM coord_resource_artifacts WHERE task_id = ?", (task_id,)
    ).fetchone()
    if row:
        path = Path(row["directory"])
        safe_directory(path)
        path.mkdir(parents=True, exist_ok=True)
        return str(path)
    path = artifact_path(config, task_id)
    if path.exists():
        raise Conflict("Coord scratch allocation already exists without a registration")
    db.execute(
        "INSERT INTO coord_resource_artifacts(task_id,directory) VALUES (?,?)",
        (task_id, str(path)),
    )
    # The worker creates the last directory after admission. Nothing is exposed
    # to it until this transaction has committed.
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def logical_size(path: Path, device: int) -> int:
    size = 0
    with os.scandir(path) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if (
                getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                continue
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != device:
                    raise Conflict("Coord scratch contains another mounted volume")
                size += logical_size(Path(entry.path), device)
            elif stat.S_ISREG(info.st_mode):
                size += info.st_size
    return size


def remove_artifacts(path: Path, task_id: str) -> int:
    if not path.is_absolute() or path.name != task_id:
        raise Conflict("Invalid stored Coord scratch path")
    safe_directory(path)
    if not path.is_dir():
        return 0
    if os.name != "nt" and path.is_mount():
        raise Conflict("Coord scratch allocation is a mount point")
    size = logical_size(path, path.stat().st_dev)
    shutil.rmtree(path)
    return size
