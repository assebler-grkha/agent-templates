"""coord CLI (debug/setup helper)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import coordd
from core import resolve_db_path, ensure_schema, backup_db, connect


def public_runtime(runtime: dict) -> dict:
    return {key: runtime[key] for key in ("pid", "port", "db", "started_at", "workflow_protocol") if key in runtime}


def cmd_doctor() -> int:
    rt = coordd.read_runtime()
    db = resolve_db_path()
    print("db:", db)
    print("exists:", db.exists())
    conn = connect(db)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        ]
        print("tables:", ", ".join(tables))
        if "coord_meta" in tables:
            ver = conn.execute(
                "SELECT value FROM coord_meta WHERE key='schema_version'"
            ).fetchone()
            print("schema_version:", ver[0] if ver else "none")
        if "documents" in tables:
            print(
                "documents:",
                conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            )
        jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
        print("journal_mode:", jm)
    finally:
        conn.close()
    print("daemon:", public_runtime(rt) if rt else "not running")
    if rt:
        import urllib.request

        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{rt['port']}/health", timeout=2.0
            ) as r:
                print("health:", r.read().decode())
        except Exception as e:  # noqa: BLE001
            print("health error:", e)
            coordd.log(f"health check failed: {e}")
    return 0


def cmd_start() -> int:
    try:
        rt = coordd.ensure_daemon()
    except (RuntimeError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(public_runtime(rt), indent=2))
    return 0


def cmd_stop() -> int:
    import subprocess

    rt = coordd.read_runtime()
    if not rt:
        print("not running")
        return 0
    pid = rt.get("pid")
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
        else:
            os.kill(pid, 15)
    except Exception as e:
        print("stop error:", e)
        coordd.log(f"stop failed: {e}")
    try:
        coordd.RUNTIME_FILE.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        print("runtime cleanup error:", e)
        coordd.log(f"runtime cleanup failed: {e}")
    print("stopped")
    return 0


def cmd_status() -> int:
    rt = coordd.read_runtime()
    print(json.dumps(public_runtime(rt) if rt else {"daemon": "not running"}, indent=2))
    return 0


def cmd_backup() -> int:
    db = resolve_db_path()
    dst = backup_db(db)
    print("backup:", dst)
    return 0


def cmd_init() -> int:
    path = ensure_schema()
    print("schema ensured:", path)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="coord")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("start")
    sub.add_parser("stop")
    sub.add_parser("status")
    sub.add_parser("backup")
    sub.add_parser("init")
    args = parser.parse_args()
    if args.cmd == "doctor":
        return cmd_doctor()
    if args.cmd == "start":
        return cmd_start()
    if args.cmd == "stop":
        return cmd_stop()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "backup":
        return cmd_backup()
    if args.cmd == "init":
        return cmd_init()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
