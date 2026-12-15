"""coord daemon: single writer, HTTP/SSE/long-poll, web panel."""

from __future__ import annotations

import argparse
import http.server
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

import dashboard
from core import (
    SCHEMA_VERSION,
    connect,
    resolve_db_path,
    Store,
    backup_db,
)
from workflow import Workflow

RUNTIME_DIR = Path(
    os.environ.get("COORD_RUNTIME_DIR") or Path.home() / ".agent-templates" / "coord"
)
RUNTIME_FILE = RUNTIME_DIR / "runtime.json"
LOG_FILE = RUNTIME_DIR / "coordd.log"
PANEL_DIR = Path(__file__).resolve().parent / "panel"

DEFAULT_PORT = int(os.environ.get("COORD_PORT", "7317"))
WORKFLOW_PROTOCOL = 8
DESKTOP_FEATURES = ["roles", "desktop-read", "desktop-command"]


def log(msg: str) -> None:
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n")
    except Exception as e:  # noqa: BLE001
        log(f"suppressed: {e}")


class DaemonState:
    def __init__(self) -> None:
        self.db_path = resolve_db_path()
        self.store: Store
        self.token = secrets.token_urlsafe(32)
        self.bootstrap_code = secrets.token_urlsafe(16)
        self.port = DEFAULT_PORT
        self.started_at = time.time()
        self.panel_sessions: set[str] = set()
        self.panel_csrf: Dict[str, str] = {}
        self.dirty = False
        self.last_board_write: Dict[str, float] = {}
        self._open_panel_lock = threading.Lock()
        self._last_panel_open = 0.0

    def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.db_path.exists():
                conn = connect(self.db_path)
                try:
                    existing = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coord_meta'"
                    ).fetchone()
                    if not existing:
                        backup_db(self.db_path)
                finally:
                    conn.close()
            self.store = Store(self.db_path)
        except sqlite3.Error as e:
            log(f"schema init error: {e}")
            raise
        self.write_runtime()

    def write_runtime(self) -> None:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        panel_url = f"http://127.0.0.1:{self.port}/?code={self.bootstrap_code}"
        data = {
            "pid": os.getpid(),
            "port": self.port,
            "token": self.token,
            "bootstrap_code": self.bootstrap_code,
            "panel_url": panel_url,
            "db": str(self.db_path),
            "started_at": self.started_at,
            "workflow_protocol": WORKFLOW_PROTOCOL,
            "desktop_features": DESKTOP_FEATURES,
        }
        pending = RUNTIME_FILE.with_name(f"runtime-{os.getpid()}.tmp")
        fd = os.open(str(pending), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(pending, RUNTIME_FILE)

    def mark_dirty(self) -> None:
        self.dirty = True

    def tick(self) -> None:
        try:
            self.store.expire_all()
        except Exception as e:  # noqa: BLE001
            log(f"expire error: {e}")
        # board doc debounce
        if self.dirty:
            now = time.time()
            workspaces = set()
            try:
                with self.store._conn() as c:  # type: ignore[attr-defined]
                    rows = c.execute(
                        "SELECT DISTINCT workspace FROM coord_agents"
                    ).fetchall()
                    workspaces = {r["workspace"] for r in rows}
                    rows = c.execute(
                        "SELECT DISTINCT workspace FROM coord_tasks"
                    ).fetchall()
                    workspaces |= {r["workspace"] for r in rows}
            except Exception as e:  # noqa: BLE001
                log(f"workspace scan error: {e}")
            for ws in workspaces:
                last = self.last_board_write.get(ws, 0.0)
                if now - last >= 2.0:
                    try:
                        self.store.write_board_doc(ws)
                        self.last_board_write[ws] = now
                    except Exception as e:  # noqa: BLE001
                        log(f"board write error: {e}")
            self.dirty = False

    def maybe_open_panel(self) -> None:
        with self._open_panel_lock:
            now = time.time()
            if now - self._last_panel_open < 30.0:
                return
            self._last_panel_open = now
        try:
            url = f"http://127.0.0.1:{self.port}/#approvals"
            webbrowser.open(url)
        except Exception as e:  # noqa: BLE001
            log(f"panel open error: {e}")


STATE = DaemonState()


def read_runtime() -> Optional[Dict[str, Any]]:
    try:
        if RUNTIME_FILE.exists():
            return json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def compatible_runtime() -> Optional[Dict[str, Any]]:
    rt = read_runtime()
    if not rt:
        return None
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(rt['port'])}/health", timeout=2.0
        ) as response:
            health = json.load(response)
    except urllib.error.URLError:
        return None
    if (
        not isinstance(health, dict)
        or health.get("workflow_protocol") != WORKFLOW_PROTOCOL
    ):
        raise RuntimeError(
            "The running Coord daemon uses an incompatible protocol. Stop it and start the updated daemon."
        )
    # A parallel starter can replace runtime.json before this health request completes.
    current = read_runtime()
    if (
        not current
        or current.get("port") != rt.get("port")
        or health.get("pid") != current.get("pid")
        or current.get("workflow_protocol") != WORKFLOW_PROTOCOL
    ):
        raise RuntimeError("Coord runtime metadata does not match the running daemon.")
    if Path(current["db"]).resolve() != resolve_db_path().resolve():
        raise RuntimeError(
            "The running Coord daemon uses another database. Restart it with the requested database."
        )
    return current


def ensure_daemon() -> Dict[str, Any]:
    rt = compatible_runtime()
    if rt:
        return rt
    # start detached
    cmd = [sys.executable, str(Path(__file__).resolve()), "--foreground"]
    if os.name == "nt":
        subprocess.Popen(
            cmd,
            creationflags=subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    else:
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    # wait for health
    deadline = time.time() + 10.0
    while time.time() < deadline:
        time.sleep(0.3)
        rt = compatible_runtime()
        if rt:
            return rt
    raise RuntimeError("coord daemon failed to start")


def stop_daemon() -> bool:
    runtime = read_runtime()
    if not runtime:
        return False
    current = compatible_runtime()
    if not current or runtime != current:
        raise RuntimeError("Could not verify the running Coord daemon")
    pid = int(current["pid"])
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True,
            check=True,
            **(
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if os.name == "nt"
                else {}
            ),
        )
    else:
        os.kill(pid, signal.SIGTERM)
    if read_runtime() == current:
        RUNTIME_FILE.unlink(missing_ok=True)
    return True


def agent_auth(headers: Any) -> Optional[str]:
    auth = headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        if auth[7:] == STATE.token:
            return "agent"
    tok = headers.get("X-Coord-Token")
    if tok == STATE.token:
        return "agent"
    return None


def panel_session(headers: Any) -> Optional[str]:
    cookie = headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("coord_session="):
            sid = part.split("=", 1)[1]
            if sid in STATE.panel_sessions:
                return sid
    return None


def csrf_ok(headers: Any, session_id: Optional[str]) -> bool:
    if not session_id:
        return False
    token = headers.get("X-Coord-CSRF", "")
    return bool(token) and token == STATE.panel_csrf.get(session_id)


def read_json(handler: http.server.BaseHTTPRequestHandler) -> Dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or 0)
    if length < 0 or length > 1_000_000:
        raise ValueError("bad content length")
    raw = handler.rfile.read(length) if length else b"{}"
    if not raw:
        return {}
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid json") from error
    if not isinstance(value, dict):
        raise ValueError("a JSON object is required")
    return value


def send_json(
    handler: http.server.BaseHTTPRequestHandler, status: int, data: Any
) -> None:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def send_text(
    handler: http.server.BaseHTTPRequestHandler,
    status: int,
    text: str,
    content_type: str = "text/plain; charset=utf-8",
) -> None:
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log(f"{self.address_string()} {fmt % args}")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        path = getattr(self, "path", "").partition("?")[0]
        self.log_message(
            '"%s %s %s" %s %s', self.command, path, self.request_version, code, size
        )

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/health":
            send_json(
                self,
                200,
                {
                    "ok": True,
                    "version": SCHEMA_VERSION,
                    "workflow_protocol": WORKFLOW_PROTOCOL,
                    "features": DESKTOP_FEATURES,
                    "pid": os.getpid(),
                },
            )
            return

        # bootstrap
        if path == "/":
            code = qs.get("code", [None])[0]
            if code and code == STATE.bootstrap_code:
                sid = secrets.token_urlsafe(24)
                STATE.panel_sessions.add(sid)
                csrf = secrets.token_urlsafe(24)
                STATE.panel_csrf[sid] = csrf
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header(
                    "Set-Cookie",
                    f"coord_session={sid}; Path=/; HttpOnly; SameSite=Strict",
                )
                self.send_header(
                    "Set-Cookie", f"coord_csrf={csrf}; Path=/; SameSite=Strict"
                )
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            sid = panel_session(self.headers)
            if not sid:
                send_text(
                    self,
                    200,
                    "<h1>coord panel</h1><p>Open via bootstrap URL from runtime.json.</p>",
                    "text/html; charset=utf-8",
                )
                return
            panel_file = PANEL_DIR / "index.html"
            if panel_file.exists():
                send_text(
                    self,
                    200,
                    panel_file.read_text(encoding="utf-8"),
                    "text/html; charset=utf-8",
                )
            else:
                send_text(
                    self, 200, "<h1>panel missing</h1>", "text/html; charset=utf-8"
                )
            return

        if path in ("/app.js", "/activity.js", "/team.js", "/style.css"):
            f = PANEL_DIR / path.lstrip("/")
            if f.exists():
                ct = (
                    "application/javascript; charset=utf-8"
                    if path.endswith(".js")
                    else "text/css; charset=utf-8"
                )
                send_text(self, 200, f.read_text(encoding="utf-8"), ct)
            else:
                send_text(self, 404, "not found")
            return

        if path.startswith("/api/"):
            sid = panel_session(self.headers)
            if not sid:
                send_json(self, 401, {"error": "unauthorized"})
                return

        if path == "/api/activity":
            view = qs.get("view", ["tasks"])[0]
            project = qs.get("project", [None])[0]
            task = qs.get("task", [None])[0]
            try:
                if view == "tasks":
                    activity = Workflow(
                        STATE.store, RUNTIME_DIR / "worktrees"
                    ).activity(project, task)
                elif view in dashboard.VIEWS:
                    activity = dashboard.activity(STATE.store, view, project, task)
                else:
                    send_json(self, 400, {"error": "invalid activity view"})
                    return
            except (OSError, ValueError):
                send_json(self, 400, {"error": "invalid project"})
                return
            except sqlite3.Error as error:
                log(f"activity query failed: {error}")
                send_json(self, 503, {"error": "activity temporarily unavailable"})
                return
            send_json(self, 200, activity)
            return

        if path == "/api/session":
            workspaces = []
            try:
                with STATE.store._conn() as c:  # type: ignore[attr-defined]
                    rows = c.execute(
                        "SELECT DISTINCT workspace FROM coord_agents"
                    ).fetchall()
                    workspaces = [r["workspace"] for r in rows]
                    rows = c.execute(
                        "SELECT DISTINCT workspace FROM coord_tasks"
                    ).fetchall()
                    workspaces = sorted(
                        set(workspaces) | {r["workspace"] for r in rows}
                    )
            except Exception as e:  # noqa: BLE001
                log(f"suppressed: {e}")
            if not workspaces:
                workspaces = [os.getcwd().replace("\\", "/")]
            send_json(
                self,
                200,
                {
                    "session": sid,
                    "csrf": STATE.panel_csrf.get(sid),
                    "workspaces": workspaces,
                    "panel_url": f"http://127.0.0.1:{STATE.port}/",
                },
            )
            return

        if path == "/api/board":
            ws = qs.get("workspace", [None])[0]
            if not ws:
                send_json(self, 400, {"error": "workspace required"})
                return
            try:
                b = STATE.store.board(ws)
            except Exception as e:
                send_json(self, 400, {"error": str(e)})
                return
            send_json(self, 200, b)
            return

        if path == "/api/approvals":
            ws = qs.get("workspace", [None])[0]
            if not ws:
                send_json(self, 400, {"error": "workspace required"})
                return
            status = qs.get("status", [None])[0]
            try:
                data = STATE.store.list_approvals(ws, status)
            except Exception as e:
                send_json(self, 400, {"error": str(e)})
                return
            send_json(self, 200, {"approvals": data})
            return

        if path == "/api/policy":
            ws = qs.get("workspace", [None])[0]
            if not ws:
                send_json(self, 400, {"error": "workspace required"})
                return
            try:
                p = STATE.store.get_policy(ws)
            except Exception as e:
                send_json(self, 400, {"error": str(e)})
                return
            send_json(self, 200, p)
            return

        if path == "/api/events":
            ws = qs.get("workspace", [None])[0]
            if not ws:
                send_json(self, 400, {"error": "workspace required"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            since = 0
            try:
                since = int(qs.get("since", ["0"])[0])
            except ValueError:
                since = 0
            last = since
            try:
                while True:
                    evs = STATE.store.events_since(ws, last, 100)
                    for e in evs:
                        payload = json.dumps(e, ensure_ascii=False)
                        self.wfile.write(
                            f"id: {e['seq']}\ndata: {payload}\n\n".encode("utf-8")
                        )
                        self.wfile.flush()
                        last = e["seq"]
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    time.sleep(1.0)
            except (BrokenPipeError, ConnectionResetError):
                return
            return

        # agent endpoints are POST; GET not allowed here
        send_json(self, 404, {"error": "not found"})

    @staticmethod
    def agent_result(path: str, data: Dict[str, Any]) -> Dict[str, Any] | None:
        store = STATE.store
        match path:
            case "/register":
                return store.register_agent(
                    data.get("agent_id", ""),
                    data.get("workspace", ""),
                    data.get("app", "unknown"),
                    data.get("session_id"),
                    data.get("label"),
                    data.get("role"),
                    data.get("capabilities"),
                )
            case "/heartbeat":
                return store.heartbeat(data.get("agent_id", ""))
            case "/send":
                return store.send_message(
                    workspace=data.get("workspace", ""),
                    from_agent=data.get("from_agent", ""),
                    to_agent=data.get("to_agent"),
                    kind=data.get("kind", "notify"),
                    summary=data.get("summary", ""),
                    body=data.get("body"),
                    thread_id=data.get("thread_id"),
                    requires_ack=bool(data.get("requires_ack", False)),
                    idempotency_key=data.get("idempotency_key"),
                    hop_count=int(data.get("hop_count", 0)),
                    priority=int(data.get("priority", 5)),
                    expires_at=data.get("expires_at"),
                )
            case "/inbox":
                r = store.inbox(
                    data.get("agent_id", ""),
                    wait=float(data.get("wait", 0.0)),
                    limit=int(data.get("limit", 50)),
                )
                return {"messages": r}
            case "/ack":
                return store.ack(data.get("agent_id", ""), data.get("message_seqs", []))
            case "/task/create":
                return store.create_task(
                    workspace=data.get("workspace", ""),
                    title=data.get("title", ""),
                    created_by=data.get("created_by", ""),
                    body=data.get("body"),
                    required_role=data.get("required_role"),
                    priority=int(data.get("priority", 5)),
                    risk=data.get("risk", "normal"),
                    depends_on=data.get("depends_on"),
                )
            case "/task/claim":
                return store.claim_task(
                    data.get("task_id", ""),
                    data.get("agent_id", ""),
                    int(data.get("lease_s", 900)),
                )
            case "/task/update":
                return store.update_task(
                    data.get("task_id", ""),
                    data.get("agent_id", ""),
                    status=data.get("status"),
                    note=data.get("note"),
                    version=data.get("version"),
                )
            case "/task/complete":
                return store.complete_task(
                    data.get("task_id", ""),
                    data.get("agent_id", ""),
                    data.get("summary"),
                )
            case "/lock":
                return store.acquire_lock(
                    data.get("workspace", ""),
                    data.get("resource", ""),
                    data.get("agent_id", ""),
                    int(data.get("ttl_s", 900)),
                    data.get("reason"),
                )
            case "/unlock":
                return store.release_lock(
                    data.get("workspace", ""),
                    data.get("resource", ""),
                    data.get("agent_id", ""),
                    int(data.get("token", 0)),
                )
            case "/check":
                return store.check_lock(
                    data.get("workspace", ""),
                    data.get("resource", ""),
                    data.get("agent_id", ""),
                )
            case "/approval/request":
                return store.request_approval(
                    data.get("workspace", ""),
                    data.get("requested_by", ""),
                    data.get("action", ""),
                    data.get("risk", "normal"),
                    data.get("details"),
                    int(data.get("ttl_s", 900)),
                )
            case "/tasks":
                r = store.list_tasks(data.get("workspace", ""), data.get("status"))
                return {"tasks": r}
            case "/who":
                r = store.list_agents(data.get("workspace", ""))
                return {"agents": r}
            case "/events":
                r = store.events_since(
                    data.get("workspace", ""),
                    int(data.get("since", 0)),
                    int(data.get("limit", 100)),
                )
                return {"events": r}
        return None

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        # agent-authenticated endpoints
        if agent_auth(self.headers) == "agent":
            try:
                data = read_json(self)
            except ValueError as e:
                send_json(self, 400, {"error": str(e)})
                return
            try:
                if path.startswith("/opencode/"):
                    result = Workflow(STATE.store, RUNTIME_DIR / "worktrees").handle(
                        path.removeprefix("/opencode/"), data
                    )
                else:
                    result = self.agent_result(path, data)
                if result is not None:
                    if path in {
                        "/register",
                        "/send",
                        "/task/create",
                        "/task/claim",
                        "/task/update",
                        "/task/complete",
                        "/lock",
                        "/unlock",
                        "/approval/request",
                    }:
                        STATE.mark_dirty()
                    if path == "/approval/request":
                        STATE.maybe_open_panel()
                    send_json(self, 200, result)
                    return
            except Exception as e:  # noqa: BLE001
                from core import CoordError as CE

                if isinstance(e, CE):
                    send_json(self, e.status, {"error": e.code, "message": e.message})
                    return
                log(f"agent endpoint error: {e}")
                send_json(self, 500, {"error": "internal", "message": str(e)})
                return

        # panel-authenticated endpoints
        sid = panel_session(self.headers)
        if sid:
            if not csrf_ok(self.headers, sid):
                send_json(self, 403, {"error": "csrf"})
                return
            try:
                data = read_json(self)
            except ValueError as e:
                send_json(self, 400, {"error": str(e)})
                return
            try:
                if path == "/api/approvals/decide":
                    r = STATE.store.decide_approval(
                        data.get("approval_id", ""),
                        data.get("decision", ""),
                        data.get("decided_by", "human"),
                        data.get("nonce", ""),
                    )
                    STATE.mark_dirty()
                    send_json(self, 200, r)
                    return
                if path == "/api/policy/propose":
                    r = STATE.store.propose_policy(
                        data.get("workspace", ""), data.get("policy", {})
                    )
                    send_json(self, 200, r)
                    return
                if path == "/api/policy/apply":
                    r = STATE.store.activate_policy(
                        data.get("workspace", ""),
                        data.get("hash", ""),
                        data.get("decided_by", "human"),
                    )
                    STATE.mark_dirty()
                    send_json(self, 200, r)
                    return
            except Exception as e:
                from core import CoordError as CE

                if isinstance(e, CE):
                    send_json(self, e.status, {"error": e.code, "message": e.message})
                    return
                log(f"panel endpoint error: {e}")
                send_json(self, 500, {"error": "internal", "message": str(e)})
                return

        send_json(self, 401, {"error": "unauthorized"})

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.end_headers()


def ticker() -> None:
    from resource_gc import sweep

    flow = Workflow(STATE.store, RUNTIME_DIR / "worktrees")
    while True:
        time.sleep(5.0)
        try:
            STATE.tick()
            sweep(flow)
        except Exception as e:  # noqa: BLE001
            log(f"ticker error: {e}")


def main() -> int:
    global DEFAULT_PORT
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", type=str, default=None)
    parser.add_argument("--foreground", action="store_true")
    parser.add_argument("--ensure", action="store_true")
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()

    if args.ensure:
        try:
            rt = ensure_daemon()
            print(json.dumps(rt))
            return 0
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            return 1

    if args.stop:
        try:
            stop_daemon()
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
            log(f"stop failed: {error}")
            print(str(error), file=sys.stderr)
            return 1
        return 0

    if args.db:
        os.environ["COORD_DB"] = args.db
    STATE.port = args.port
    STATE.db_path = resolve_db_path()

    # bind
    try:
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", STATE.port), Handler)
    except OSError as e:
        # maybe already running
        rt = read_runtime()
        if rt and rt.get("port") == STATE.port:
            try:
                if compatible_runtime():
                    return 0
            except (RuntimeError, ValueError, OSError) as error:
                log(f"existing runtime could not be verified: {error}")
        log(f"bind failed: {e}")
        return 1

    try:
        STATE.init()
        threading.Thread(target=ticker, daemon=True).start()
        log(f"coordd started pid={os.getpid()} port={STATE.port} db={STATE.db_path}")
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("coordd: interrupted, shutting down")
        log("coordd interrupted, shutting down")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
