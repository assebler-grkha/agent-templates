"""Install the repository's OpenCode bundle into the current user's profile."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

REPO = Path(__file__).resolve().parents[1]
RUNTIME = Path.home() / ".agent-templates"
COORD_STATE = Path(os.environ.get("COORD_RUNTIME_DIR") or RUNTIME / "coord")
CONFIG = (
    Path(
        os.environ.get("OPENCODE_CONFIG_DIR")
        or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        / "opencode"
    )
    .expanduser()
    .resolve()
)


def executable(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required command is missing: {name}")
    return str(Path(path).resolve())


def opencode_cli(override: str | None) -> str:
    if override:
        return executable(override)
    installed = shutil.which("opencode") or shutil.which("opencode-cli")
    if installed:
        return str(Path(installed).resolve())
    if os.name == "nt" and os.environ.get("APPDATA"):
        desktop = Path(os.environ["APPDATA"]) / "ai.opencode.desktop" / "cli"
        bundled = max(
            desktop.glob("*/opencode-cli.exe"),
            key=lambda path: path.stat().st_mtime,
            default=None,
        )
        if bundled:
            return str(bundled)
    raise RuntimeError(
        "OpenCode CLI is missing. Install OpenCode V2 or pass --opencode PATH."
    )


def check_version(
    command: str, minimum: tuple[int, int, int], major: int | None = None
) -> None:
    output = subprocess.check_output([command, "--version"], text=True)
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", output)
    version = tuple(map(int, match.groups())) if match else ()
    if version < minimum or (major is not None and version[0] != major):
        raise RuntimeError(
            f"Unsupported version of {Path(command).name}: {output.strip()}"
        )


def copy_data() -> None:
    scripts = RUNTIME / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    for name in (
        "hook-pre-invocation.py",
        "init-workspace.ps1",
        "init-workspace.sh",
        "register-agentdb-domain.py",
        "audit-context.ps1",
        "generate-code-map.ps1",
    ):
        shutil.copy2(REPO / "scripts" / name, scripts / name)
    for name in ("rules", "workspaces"):
        shutil.copytree(REPO / name, RUNTIME / name, dirs_exist_ok=True)
    for directory in ("aislop/dist", "arch-tree/web"):
        shutil.copytree(
            REPO / "tools" / directory,
            RUNTIME / "tools" / directory,
            dirs_exist_ok=True,
        )
    agentdb = RUNTIME / "tools/agentdb"
    agentdb.mkdir(parents=True, exist_ok=True)
    for name in ("server.py", "requirements.txt"):
        shutil.copy2(REPO / "tools/agentdb" / name, agentdb / name)
    shutil.copy2(
        REPO / "tools/aislop/package.json", RUNTIME / "tools/aislop/package.json"
    )
    shutil.copy2(
        REPO / "tools/arch-tree/server.py", RUNTIME / "tools/arch-tree/server.py"
    )
    graph_data = RUNTIME / "tools/arch-tree/data/arch-tree.nobel.check.json"
    graph_data.parent.mkdir(parents=True, exist_ok=True)
    if not graph_data.exists():
        shutil.copy2(REPO / "tools/arch-tree/data" / graph_data.name, graph_data)


def install_python_tools() -> Path:
    venv = RUNTIME / "tools" / "python-mcp"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--quiet",
            "-r",
            str(RUNTIME / "tools/agentdb/requirements.txt"),
        ],
        check=True,
    )
    return python


def install_coord() -> dict:
    source = REPO / "tools/coord"
    target = RUNTIME / "tools/coord"
    if os.name == "nt":
        subprocess.run(
            [
                executable("powershell.exe"),
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(REPO / "scripts/install-coord.ps1"),
                "-NoConfig",
                "-PythonExe",
                sys.executable,
            ],
            check=True,
        )
    else:
        try:
            existing = json.loads(
                (COORD_STATE / "runtime.json").read_text(encoding="utf-8")
            )
            with urlopen(
                f"http://127.0.0.1:{int(existing['port'])}/health", timeout=3
            ) as response:
                health = json.load(response)
        except (FileNotFoundError, URLError):
            health = None
        if health:
            changed = any(
                not (target / file.name).is_file()
                or file.read_bytes() != (target / file.name).read_bytes()
                for file in source.iterdir()
                if file.suffix in {".py", ".sql"}
            )
            if changed:
                raise RuntimeError(
                    f"Coord is already running. Finish its tasks, run {target / 'cli.py'} stop with Python, then retry."
                )
        shutil.copytree(
            source,
            target,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"),
        )
        subprocess.run([sys.executable, str(target / "cli.py"), "start"], check=True)
    return json.loads((COORD_STATE / "runtime.json").read_text(encoding="utf-8"))


def install_profiles() -> None:
    source = REPO / "plugins/opencode"
    for name in ("plugins", "agents", "skills"):
        (CONFIG / name).mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO / "scripts/coord_desktop.py"),
            "--repo",
            str(REPO),
            "--runtime",
            str(RUNTIME),
            "--config",
            str(CONFIG),
        ],
        check=True,
    )
    for plugin in sorted(source.glob("*.ts")):
        if plugin.name == "coord.ts":
            continue
        packaged = CONFIG / "plugins" / plugin.stem
        if packaged.is_dir():
            print(f"Using the existing OpenCode plugin package: {packaged}")
        else:
            shutil.copy2(plugin, CONFIG / "plugins" / plugin.name)
    for agent in sorted((source / "agents").glob("coord-*.md")):
        shutil.copy2(agent, CONFIG / "agents" / agent.name)
    for skill in (REPO / "skills").iterdir():
        if skill.name != "_skill_template" and (skill / "SKILL.md").is_file():
            shutil.copytree(skill, CONFIG / "skills" / skill.name, dirs_exist_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", help="Path to the OpenCode V2 CLI executable")
    cli = opencode_cli(parser.parse_args().opencode)
    if sys.version_info < (3, 10):
        raise RuntimeError("Python 3.10 or later is required")
    executable("git")
    node = executable("node")
    check_version(node, (22, 0, 0))
    check_version(executable("rtk"), (0, 25, 0))
    check_version(cli, (2, 5, 0), major=2)

    copy_data()
    python_mcp = install_python_tools()
    runtime = install_coord()
    install_profiles()
    tools = RUNTIME / "tools"
    commands = {
        "aislop": [node, str(tools / "aislop/dist/mcp.js")],
        "agentdb": [
            str(python_mcp),
            str(tools / "agentdb/server.py"),
            "--db",
            runtime["db"],
        ],
        "arch-tree": [
            str(python_mcp),
            str(tools / "arch-tree/server.py"),
            "--port",
            "0",
        ],
    }
    for name, command in commands.items():
        subprocess.run(
            [cli, "mcp", "add", name, "--global", "--", *command], check=True
        )
    print(
        f"OpenCode bundle installed in {CONFIG}. Coord Desktop is registered in the plugins list. Reload OpenCode and verify its plugin, agent, and MCP lists."
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"OpenCode installation did not complete: {error}", file=sys.stderr)
        sys.exit(1)
