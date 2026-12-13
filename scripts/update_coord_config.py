"""Idempotently add coord MCP entries to OpenCode and Codex configs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DB_DEFAULT = (
    os.environ.get("COORD_DB")
    or os.environ.get("AGENTDB_PATH")
    or str(
        Path.home() / ".opencode-mcp" / "pathfinder-app" / ".agentdb" / "pathfinder.db"
    )
)
RUNTIME = Path.home() / ".agent-templates" / "tools" / "coord" / "coord_mcp.py"
PY = sys.executable


def update_opencode(db: str, apply: bool) -> None:
    path = Path.home() / ".config" / "opencode" / "opencode.json"
    if not path.exists():
        print("opencode.json not found; skip")
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    mcp = data.setdefault("mcp", {})
    # agentdb explicit path
    if "agentdb" in mcp:
        env = mcp["agentdb"].setdefault("environment", {})
        env.setdefault("AGENTDB_PATH", db)
        env.setdefault("COORD_DB", db)
    # coord entry
    mcp["coord"] = {
        "type": "local",
        "command": ["python", str(RUNTIME)],
        "enabled": True,
        "timeout": 30000,
        "environment": {
            "AGENTDB_PATH": db,
            "COORD_DB": db,
            "COORD_AGENT_APP": "opencode",
        },
    }
    if apply:
        path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print("opencode.json updated")
    else:
        print("opencode.json: would add coord + AGENTDB_PATH (dry run)")


def update_codex(db: str, apply: bool) -> None:
    path = Path.home() / ".codex" / "config.toml"
    if not path.exists():
        print("codex config.toml not found; skip")
        return
    text = path.read_text(encoding="utf-8")
    changed = False
    # agentdb env
    if "[mcp_servers.agentdb.env]" not in text:
        # append env section after agentdb block; simpler: append at end of agentdb block by marker
        marker = "[mcp_servers.agentdb]\n"
        if marker in text:
            idx = text.index(marker)
            # find next blank-line-separated section
            end = text.find("\n\n", idx)
            if end == -1:
                end = len(text)
            insert = (
                "\n[mcp_servers.agentdb.env]\nAGENTDB_PATH = "
                + repr(db)
                + "\nCOORD_DB = "
                + repr(db)
                + "\n"
            )
            text = text[:end] + insert + text[end:]
            changed = True
    else:
        if (
            "AGENTDB_PATH"
            not in text.split("[mcp_servers.agentdb.env]", 1)[1].split("\n\n", 1)[0]
        ):
            text = text.replace(
                "[mcp_servers.agentdb.env]\n",
                f"[mcp_servers.agentdb.env]\nAGENTDB_PATH = {db!r}\nCOORD_DB = {db!r}\n",
                1,
            )
            changed = True
    # coord block
    if "[mcp_servers.coord]" not in text:
        block = (
            "\n[mcp_servers.coord]\n"
            f"command = {PY!r}\n"
            f"args = [{str(RUNTIME)!r}]\n"
            "startup_timeout_sec = 30\n"
            "\n[mcp_servers.coord.env]\n"
            f"AGENTDB_PATH = {db!r}\n"
            f"COORD_DB = {db!r}\n"
            'COORD_AGENT_APP = "codex"\n'
        )
        text = text.rstrip() + "\n" + block
        changed = True
    if apply and changed:
        path.write_text(text, encoding="utf-8")
        print("codex config.toml updated")
    elif changed:
        print("codex config.toml: would update (dry run)")
    else:
        print("codex config.toml: already up to date")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DB_DEFAULT)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--opencode-only", action="store_true")
    parser.add_argument("--codex-only", action="store_true")
    args = parser.parse_args()
    if not args.codex_only:
        update_opencode(args.db, args.apply)
    if not args.opencode_only:
        update_codex(args.db, args.apply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
