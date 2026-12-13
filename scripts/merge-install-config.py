"""Merge the bundle's entries without replacing a configuration we cannot read."""

import json
import os
import sys
import tempfile
from pathlib import Path


def merge(path: Path, entries: dict, section: str | None = None) -> None:
    path = path.resolve()
    try:
        existing = path.read_bytes()
        config = json.loads(existing.decode("utf-8-sig"))
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        existing, config, mode = None, {}, 0o600
    if not isinstance(config, dict):
        raise ValueError("The configuration must be a JSON object")
    target = config.setdefault(section, {}) if section else config
    if not isinstance(target, dict):
        raise ValueError(f"Configuration section {section!r} must be a JSON object")
    target.update(entries)

    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            json.dump(config, out, ensure_ascii=False, indent=2)
            out.write("\n")
        os.chmod(temporary, mode)
        current = path.read_bytes() if path.exists() else None
        if current != existing:
            raise ValueError("The configuration changed while it was being read")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main() -> int:
    kind, raw_path, first, *rest = sys.argv[1:]
    path = Path(raw_path)
    try:
        if kind == "hooks":
            merge(
                path,
                {
                    "workspace-auto-init": {
                        "enabled": True,
                        "PreInvocation": [
                            {
                                "type": "command",
                                "command": f'python "{first}"',
                                "timeout": 20,
                            }
                        ],
                    }
                },
            )
        else:
            entries = {
                "aislop": {
                    "type": "local",
                    "command": ["node", first],
                    "enabled": True,
                    "timeout": 30000,
                }
            }
            if Path(rest[0]).is_file():
                entries["agentdb"] = {
                    "type": "local",
                    "command": ["python", rest[0]],
                    "enabled": True,
                    "timeout": 30000,
                }
            merge(path, entries, "mcp")
    except (OSError, ValueError) as error:
        print(f"Cannot update {path}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
