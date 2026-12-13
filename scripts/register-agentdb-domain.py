import argparse
import datetime
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def _default_antigravity_db() -> str:
    base = os.environ.get("ANTIGRAVITY_SYNC_DIR") or os.path.join(
        os.path.expanduser("~"), ".gemini", "agentdb_sync"
    )
    return os.path.join(base, "agent_memory.db")


def _default_opencode_db() -> str:
    for name in ("COORD_DB", "AGENTDB_PATH", "OPENCODE_AGENTDB_PATH"):
        if override := os.environ.get(name):
            return str(Path(override).expanduser())
    bundle = Path.home() / ".agent-templates"
    runtime = Path(os.environ.get("COORD_RUNTIME_DIR") or bundle / "coord")
    configured = runtime / "db-path.txt"
    if configured.is_file() and (
        db := configured.read_text(encoding="utf-8-sig").strip()
    ):
        return db
    legacy = (
        Path.home() / ".opencode-mcp" / "pathfinder-app" / ".agentdb" / "pathfinder.db"
    )
    return str(legacy if legacy.exists() else bundle / "agentdb" / "memory.db")


ANTIGRAVITY_DIR = os.environ.get(
    "ANTIGRAVITY_SYNC_DIR",
    os.path.join(os.path.expanduser("~"), ".gemini", "agentdb_sync"),
)
ANTIGRAVITY_DB = os.environ.get("ANTIGRAVITY_DB_PATH", _default_antigravity_db())
OPENCODE_DB = _default_opencode_db()


def sync_git_repo(repo_dir: str, message: str) -> None:
    git_dir = os.path.join(repo_dir, ".git")
    if not os.path.isdir(git_dir):
        return

    try:
        res_add = subprocess.run(
            ["git", "add", "."],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if res_add.returncode != 0:
            sys.stderr.write(f"Git add warning: {res_add.stderr}\n")
            return

        subprocess.run(
            ["git", "commit", "-m", message],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as err:
        sys.stderr.write(f"Git sync warning: {err}\n")


def register_project_domain(
    project_name: str, project_path: str, stack: str, desc: str = ""
) -> bool:
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    key = f"{project_name}_init_meta"
    content = (
        f"Проект '{project_name}' инициализирован.\n"
        f"- Путь: {project_path}\n"
        f"- Стек: {stack}\n"
        f"- Описание: {desc or 'Базовый рабочий проект'}\n"
        f"- Дата инициализации: {now_iso}"
    )
    registered_any = False

    # 1. Запись в Antigravity agent_memory.db
    if os.path.exists(ANTIGRAVITY_DB):
        try:
            with sqlite3.connect(ANTIGRAVITY_DB) as conn:
                c = conn.cursor()
                c.execute(
                    """
                    INSERT INTO memories (key, content, category, project, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        content = excluded.content,
                        updated_at = excluded.updated_at
                    """,
                    (
                        key,
                        content,
                        "project_domain",
                        project_name,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.commit()
            print(
                f"[AgentDB/Antigravity] Домен '{project_name}' зарегистрирован под ключом '{key}'."
            )
            sync_git_repo(ANTIGRAVITY_DIR, f"init domain for project: {project_name}")
            registered_any = True
        except sqlite3.Error as err:
            sys.stderr.write(f"[AgentDB Error] Ошибка agent_memory.db: {err}\n")

    # 2. Запись в существующую базу OpenCode.
    if os.path.exists(OPENCODE_DB):
        try:
            metadata_str = json.dumps(
                {
                    "path": project_path,
                    "stack": stack,
                    "category": "project_domain",
                },
                ensure_ascii=False,
            )
            with sqlite3.connect(OPENCODE_DB) as conn:
                c = conn.cursor()
                tables = {
                    row[0]
                    for row in c.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if "documents" not in tables:
                    sys.stderr.write(
                        "[AgentDB Error] В базе OpenCode нет таблицы 'documents', пропуск.\n"
                    )
                else:
                    existing = c.execute(
                        "SELECT id FROM documents WHERE id = ?", (key,)
                    ).fetchone()
                    if existing:
                        c.execute(
                            "UPDATE documents SET content = ?, metadata = ? WHERE id = ?",
                            (content, metadata_str, key),
                        )
                    else:
                        c.execute(
                            "INSERT INTO documents (id, domain, content, metadata, created_at) VALUES (?, ?, ?, ?, ?)",
                            (key, project_name, content, metadata_str, now_iso),
                        )
                    conn.commit()
                    print(
                        f"[AgentDB/OpenCode] Домен '{project_name}' зарегистрирован (id: '{key}')."
                    )
                    registered_any = True
        except sqlite3.Error as err:
            sys.stderr.write(f"[AgentDB Error] Ошибка базы OpenCode: {err}\n")

    if not registered_any:
        sys.stderr.write("[WARN] Ни одна база данных AgentDB не найдена.\n")
        return False

    return True


def main():
    parser = argparse.ArgumentParser(
        description="Register project domain in AgentDB (Antigravity & OpenCode)"
    )
    parser.add_argument("--project", required=True, help="Project name")
    parser.add_argument("--path", required=True, help="Project absolute path")
    parser.add_argument("--stack", default="TypeScript/Node", help="Tech stack")
    parser.add_argument("--desc", default="", help="Short description")

    args = parser.parse_args()
    success = register_project_domain(args.project, args.path, args.stack, args.desc)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
