"""coord core: storage, transactions, leases, locks, policy."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = "9"

RATE_LIMIT_DEFAULT = 20
HOP_LIMIT = 3


class CoordError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class NotFound(CoordError):
    def __init__(self, message: str = "not found") -> None:
        super().__init__("not_found", message, 404)


class Conflict(CoordError):
    def __init__(self, message: str = "conflict") -> None:
        super().__init__("conflict", message, 409)


class Forbidden(CoordError):
    def __init__(self, message: str = "forbidden") -> None:
        super().__init__("forbidden", message, 403)


class RateLimited(CoordError):
    def __init__(self, message: str = "rate limited") -> None:
        super().__init__("rate_limited", message, 429)


class Invalid(CoordError):
    def __init__(self, message: str = "invalid") -> None:
        super().__init__("invalid", message, 400)


def now_ts() -> float:
    return time.time()


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def norm_workspace(path: str) -> str:
    if not path:
        raise Invalid("workspace required")
    p = os.path.abspath(path).replace("\\", "/")
    return p.rstrip("/")


def resolve_db_path() -> Path:
    value = os.environ.get("COORD_DB")
    if value:
        return Path(value).expanduser()
    runtime = Path(
        os.environ.get("COORD_RUNTIME_DIR")
        or Path.home() / ".agent-templates" / "coord"
    )
    configured = runtime / "db-path.txt"
    if configured.is_file():
        value = configured.read_text(encoding="utf-8-sig").strip()
        if value:
            return Path(value).expanduser()
    return runtime / "coord.db"


def connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = db_path or resolve_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = conn.execute("PRAGMA table_info(coord_workflow_tasks)").fetchall()
        column_names = {column[1] for column in columns}
        if "revision" not in column_names:
            conn.execute(
                "ALTER TABLE coord_workflow_tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
            )
        if "workspace_id" not in column_names:
            conn.execute(
                "ALTER TABLE coord_workflow_tasks ADD COLUMN workspace_id TEXT REFERENCES coord_workspaces(id)"
            )
        workspace_columns = conn.execute(
            "PRAGMA table_info(coord_workspaces)"
        ).fetchall()
        if not any(
            column[1] == "coordinator_directory" for column in workspace_columns
        ):
            conn.execute(
                "ALTER TABLE coord_workspaces ADD COLUMN coordinator_directory TEXT"
            )
            conn.execute(
                """UPDATE coord_workspaces SET coordinator_directory = (
                       SELECT MIN(coordinator_directory) FROM coord_workflow_tasks
                       WHERE workspace_id = coord_workspaces.id AND coordinator = coord_workspaces.coordinator
                       HAVING COUNT(*) > 0 AND COUNT(DISTINCT coordinator_directory) = 1
                   )"""
            )
        acceptance_columns = conn.execute(
            "PRAGMA table_info(coord_workflow_acceptance)"
        ).fetchall()
        if not any(column[1] == "auto_accept" for column in acceptance_columns):
            conn.execute(
                "ALTER TABLE coord_workflow_acceptance ADD COLUMN auto_accept INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS coord_workspace_origin ON coord_workspaces(coordinator_directory, coordinator)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS coord_workflow_checkout ON coord_workflow_tasks(git_dir, status)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO coord_meta(key, value, updated_at) VALUES (?,?,?)",
            ("schema_version", SCHEMA_VERSION, now_ts()),
        )


@dataclass
class Store:
    db_path: Path
    rate_limit: int = RATE_LIMIT_DEFAULT
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = connect(self.db_path)
        try:
            init_schema(conn)
        finally:
            conn.close()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def register_agent(
        self,
        agent_id: str,
        workspace: str,
        app: str,
        session_id: Optional[str] = None,
        label: Optional[str] = None,
        role: Optional[str] = None,
        capabilities: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        if not agent_id:
            raise Invalid("agent_id required")
        ts = now_ts()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO coord_agents(agent_id, workspace, app, session_id, label, role,
                    capabilities, status, registered_at, last_seen, inbox_seq)
                VALUES (?,?,?,?,?,?,?,'online',?,?,0)
                ON CONFLICT(agent_id) DO UPDATE SET
                    workspace=excluded.workspace,
                    app=excluded.app,
                    session_id=excluded.session_id,
                    label=excluded.label,
                    role=excluded.role,
                    capabilities=excluded.capabilities,
                    status='online',
                    last_seen=excluded.last_seen
                """,
                (
                    agent_id,
                    ws,
                    app,
                    session_id,
                    label,
                    role,
                    json.dumps(capabilities or []),
                    iso_now(),
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    ts,
                    ws,
                    "agent.registered",
                    agent_id,
                    agent_id,
                    json.dumps({"app": app, "role": role}),
                ),
            )
            conn.commit()
        return self.get_agent(agent_id) or {"agent_id": agent_id}

    def heartbeat(self, agent_id: str) -> Dict[str, Any]:
        ts = now_ts()
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE coord_agents SET status='online', last_seen=? WHERE agent_id=?",
                (ts, agent_id),
            )
            if cur.rowcount == 0:
                raise NotFound("agent not registered")
            conn.commit()
        return {"agent_id": agent_id, "last_seen": ts}

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_agents WHERE agent_id=?", (agent_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_agents(self, workspace: str) -> List[Dict[str, Any]]:
        ws = norm_workspace(workspace)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM coord_agents WHERE workspace=? ORDER BY registered_at",
                (ws,),
            ).fetchall()
            return [dict(r) for r in rows]

    def send_message(
        self,
        workspace: str,
        from_agent: str,
        to_agent: Optional[str],
        kind: str,
        summary: str,
        body: Optional[str] = None,
        thread_id: Optional[str] = None,
        requires_ack: bool = False,
        idempotency_key: Optional[str] = None,
        hop_count: int = 0,
        priority: int = 5,
        expires_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        if not summary:
            raise Invalid("summary required")
        if hop_count > HOP_LIMIT:
            raise Invalid("hop_count exceeds limit")
        if kind not in ("request", "reply", "notify", "handoff"):
            raise Invalid("bad kind")
        if requires_ack and kind == "notify":
            pass
        ts = now_ts()
        with self._lock, self._conn() as conn:
            # rate limit
            cutoff = ts - 60.0
            cnt = conn.execute(
                "SELECT COUNT(*) FROM coord_messages WHERE from_agent=? AND created_at >= ?",
                (from_agent, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cutoff))),
            ).fetchone()[0]
            if cnt >= self.rate_limit:
                raise RateLimited("too many messages per minute")

            if idempotency_key:
                row = conn.execute(
                    "SELECT * FROM coord_messages WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if row:
                    conn.commit()
                    return dict(row)

            msg_id = new_id("msg")
            conn.execute(
                """
                INSERT INTO coord_messages(message_id, workspace, thread_id, from_agent, to_agent,
                    kind, priority, summary, body, requires_ack, hop_count, idempotency_key,
                    created_at, expires_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    msg_id,
                    ws,
                    thread_id,
                    from_agent,
                    to_agent,
                    kind,
                    priority,
                    summary,
                    body,
                    1 if requires_ack else 0,
                    hop_count,
                    idempotency_key,
                    iso_now(),
                    expires_at,
                ),
            )
            seq = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    ts,
                    ws,
                    "message.sent",
                    from_agent,
                    msg_id,
                    json.dumps({"to": to_agent, "kind": kind, "seq": seq}),
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM coord_messages WHERE seq=?", (seq,)
            ).fetchone()
            return dict(row) if row else {"seq": seq, "message_id": msg_id}

    def inbox(
        self,
        agent_id: str,
        wait: float = 0.0,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        agent = self.get_agent(agent_id)
        if not agent:
            raise NotFound("agent not registered")
        ws = agent["workspace"]
        deadline = now_ts() + max(0.0, wait)
        while True:
            rows = self._inbox_once(agent_id, ws, limit)
            if rows or now_ts() >= deadline:
                return rows
            time.sleep(0.5)

    def _inbox_once(self, agent_id: str, ws: str, limit: int) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            agent = conn.execute(
                "SELECT inbox_seq FROM coord_agents WHERE agent_id=?", (agent_id,)
            ).fetchone()
            cursor = agent["inbox_seq"] if agent else 0
            cutoff = now_ts()
            rows = conn.execute(
                """
                SELECT m.* FROM coord_messages m
                WHERE m.workspace=? AND m.seq > ?
                  AND ((m.to_agent IS NULL AND m.from_agent <> ?) OR m.to_agent=?)
                  AND (m.expires_at IS NULL OR m.expires_at > ?)
                ORDER BY m.priority DESC, m.seq ASC
                LIMIT ?
                """,
                (ws, cursor, agent_id, agent_id, cutoff, limit),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            max_seq = cursor
            for r in rows:
                d = dict(r)
                max_seq = max(max_seq, d["seq"])
                # materialize delivery
                conn.execute(
                    """
                    INSERT OR IGNORE INTO coord_deliveries(message_seq, agent_id, state, delivered_at)
                    VALUES (?,?, 'delivered', ?)
                    """,
                    (d["seq"], agent_id, now_ts()),
                )
                # only update if pending
                conn.execute(
                    """
                    UPDATE coord_deliveries SET state='delivered', delivered_at=COALESCE(delivered_at,?)
                    WHERE message_seq=? AND agent_id=? AND state='pending'
                    """,
                    (now_ts(), d["seq"], agent_id),
                )
                out.append(d)
            if max_seq > cursor:
                conn.execute(
                    "UPDATE coord_agents SET inbox_seq=? WHERE agent_id=?",
                    (max_seq, agent_id),
                )
            conn.commit()
            return out

    def ack(self, agent_id: str, message_seqs: List[int]) -> Dict[str, Any]:
        ts = now_ts()
        with self._lock, self._conn() as conn:
            for seq in message_seqs:
                conn.execute(
                    """
                    UPDATE coord_deliveries SET state='acked', acked_at=?
                    WHERE message_seq=? AND agent_id=? AND state IN ('pending','delivered')
                    """,
                    (ts, seq, agent_id),
                )
            conn.commit()
        return {"acked": len(message_seqs)}

    def create_task(
        self,
        workspace: str,
        title: str,
        created_by: str,
        body: Optional[str] = None,
        required_role: Optional[str] = None,
        priority: int = 5,
        risk: str = "normal",
        depends_on: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        if not title:
            raise Invalid("title required")
        task_id = new_id("task")
        ts = iso_now()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO coord_tasks(task_id, workspace, title, body, status, required_role,
                    priority, risk, version, depends_on, created_by, created_at, updated_at)
                VALUES (?,?,?,?, 'todo', ?,?,?,?,?,?,?,?)
                """,
                (
                    task_id,
                    ws,
                    title,
                    body,
                    required_role,
                    priority,
                    risk,
                    1,
                    json.dumps(depends_on or []),
                    created_by,
                    ts,
                    ts,
                ),
            )
            now = now_ts()
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    now,
                    ws,
                    "task.created",
                    created_by,
                    task_id,
                    json.dumps({"title": title}),
                ),
            )
            conn.commit()
        return self.get_task(task_id) or {"task_id": task_id}

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_tasks(
        self, workspace: str, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        ws = norm_workspace(workspace)
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM coord_tasks WHERE workspace=? AND status=? ORDER BY priority DESC, created_at",
                    (ws, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM coord_tasks WHERE workspace=? ORDER BY priority DESC, created_at",
                    (ws,),
                ).fetchall()
            return [dict(r) for r in rows]

    def claim_task(
        self, task_id: str, agent_id: str, lease_s: int = 900
    ) -> Dict[str, Any]:
        agent = self.get_agent(agent_id)
        if not agent:
            raise NotFound("agent not registered")
        ws = agent["workspace"]
        now = now_ts()
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if not row:
                raise NotFound("task not found")
            if row["workspace"] != ws:
                raise Invalid("task not in agent workspace")
            # dependencies
            deps = json.loads(row["depends_on"] or "[]")
            if deps:
                unfinished = conn.execute(
                    "SELECT COUNT(*) FROM coord_tasks WHERE task_id IN (%s) AND status != 'done'"
                    % ",".join("?" * len(deps)),
                    deps,
                ).fetchone()[0]
                if unfinished:
                    raise Conflict("dependencies not done")
            if row["required_role"] and agent.get("role") != row["required_role"]:
                raise Forbidden("role mismatch")
            if row["status"] not in ("todo",) and not (
                row["status"] == "claimed" and row["owner"] == agent_id
            ):
                raise Conflict("task not claimable")
            if row["status"] == "claimed" and row["owner"] == agent_id:
                # renew
                conn.execute(
                    "UPDATE coord_tasks SET lease_until=?, updated_at=? WHERE task_id=?",
                    (now + lease_s, iso_now(), task_id),
                )
                conn.commit()
                return self.get_task(task_id) or {}
            if (
                row["lease_until"]
                and row["lease_until"] > now
                and row["status"] in ("claimed", "in_progress")
            ):
                raise Conflict("task leased by another agent")
            cur = conn.execute(
                """
                UPDATE coord_tasks
                SET owner=?, status='claimed', lease_until=?, version=version+1, updated_at=?
                WHERE task_id=? AND status='todo' AND version=?
                """,
                (agent_id, now + lease_s, iso_now(), task_id, row["version"]),
            )
            if cur.rowcount == 0:
                raise Conflict("task already claimed")
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    now,
                    ws,
                    "task.claimed",
                    agent_id,
                    task_id,
                    json.dumps({"lease_until": now + lease_s}),
                ),
            )
            conn.commit()
        return self.get_task(task_id) or {"task_id": task_id}

    def update_task(
        self,
        task_id: str,
        agent_id: str,
        status: Optional[str] = None,
        note: Optional[str] = None,
        version: Optional[int] = None,
    ) -> Dict[str, Any]:
        ts = now_ts()
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if not row:
                raise NotFound("task not found")
            if row["owner"] != agent_id:
                raise Forbidden("not owner")
            if version is not None and version != row["version"]:
                raise Conflict("stale version")
            sets = ["updated_at=?"]
            params: List[Any] = [iso_now()]
            if status:
                if status not in (
                    "todo",
                    "claimed",
                    "in_progress",
                    "blocked",
                    "review",
                    "done",
                    "cancelled",
                ):
                    raise Invalid("bad status")
                sets.append("status=?")
                params.append(status)
                if status == "done":
                    sets.append("lease_until=NULL")
            if note:
                body = (row["body"] or "") + ("\n" if row["body"] else "") + note
                sets.append("body=?")
                params.append(body)
            sets.append("version=version+1")
            params.append(task_id)
            conn.execute(
                f"UPDATE coord_tasks SET {', '.join(sets)} WHERE task_id=?", params
            )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    ts,
                    row["workspace"],
                    "task.updated",
                    agent_id,
                    task_id,
                    json.dumps({"status": status}),
                ),
            )
            conn.commit()
        return self.get_task(task_id) or {}

    def complete_task(
        self, task_id: str, agent_id: str, summary: Optional[str] = None
    ) -> Dict[str, Any]:
        task = self.update_task(task_id, agent_id, status="done", note=summary)
        ws = task.get("workspace")
        if ws:
            self._write_task_doc(task)
        return task

    def _write_task_doc(self, task: Dict[str, Any]) -> None:
        doc_id = f"coord-task:{task['task_id']}"
        content = f"# {task['title']}\n\nStatus: {task['status']}\nOwner: {task['owner']}\n\n{task.get('body') or ''}"
        meta = json.dumps(
            {
                "task_id": task["task_id"],
                "workspace": task["workspace"],
                "status": task["status"],
            }
        )
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO documents(id, domain, content, metadata, created_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET content=excluded.content, metadata=excluded.metadata, created_at=excluded.created_at
                """,
                (doc_id, f"coord:{task['workspace']}", content, meta, iso_now()),
            )
            conn.commit()

    def acquire_lock(
        self,
        workspace: str,
        resource: str,
        agent_id: str,
        ttl_s: int = 900,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        if not resource:
            raise Invalid("resource required")
        now = now_ts()
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_locks WHERE workspace=? AND resource=?",
                (ws, resource),
            ).fetchone()
            if row and row["expires_at"] > now and row["owner"] != agent_id:
                raise Conflict("locked by another agent")
            if row and row["owner"] == agent_id and row["expires_at"] > now:
                token = row["fencing_token"]
            else:
                token = (row["fencing_token"] if row else 0) + 1
                conn.execute(
                    """
                    INSERT INTO coord_locks(workspace, resource, owner, fencing_token, reason, acquired_at, expires_at)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(workspace, resource) DO UPDATE SET
                        owner=excluded.owner, fencing_token=excluded.fencing_token,
                        reason=excluded.reason, acquired_at=excluded.acquired_at,
                        expires_at=excluded.expires_at
                    """,
                    (ws, resource, agent_id, token, reason, now, now + ttl_s),
                )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    now,
                    ws,
                    "lock.acquired",
                    agent_id,
                    resource,
                    json.dumps({"token": token}),
                ),
            )
            conn.commit()
        return {
            "resource": resource,
            "owner": agent_id,
            "fencing_token": token,
            "expires_at": now + ttl_s,
        }

    def release_lock(
        self,
        workspace: str,
        resource: str,
        agent_id: str,
        token: int,
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_locks WHERE workspace=? AND resource=?",
                (ws, resource),
            ).fetchone()
            if not row:
                return {"released": False}
            if row["owner"] != agent_id or row["fencing_token"] != token:
                raise Forbidden("not lock owner")
            conn.execute(
                "DELETE FROM coord_locks WHERE workspace=? AND resource=?",
                (ws, resource),
            )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (now_ts(), ws, "lock.released", agent_id, resource, "{}"),
            )
            conn.commit()
        return {"released": True}

    def check_lock(
        self, workspace: str, resource: str, agent_id: str
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        now = now_ts()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_locks WHERE workspace=? AND resource=?",
                (ws, resource),
            ).fetchone()
            if not row or row["expires_at"] <= now:
                return {"allowed": True}
            if row["owner"] == agent_id:
                return {"allowed": True, "token": row["fencing_token"]}
            return {
                "allowed": False,
                "owner": row["owner"],
                "expires_at": row["expires_at"],
            }

    def request_approval(
        self,
        workspace: str,
        requested_by: str,
        action: str,
        risk: str,
        details: Optional[str] = None,
        ttl_s: int = 900,
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        aid = new_id("apr")
        nonce = new_id("nonce")
        now = now_ts()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO coord_approvals(approval_id, workspace, requested_by, action, risk,
                    details, status, nonce, expires_at, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    aid,
                    ws,
                    requested_by,
                    action,
                    risk,
                    details,
                    "pending",
                    nonce,
                    now + ttl_s,
                    iso_now(),
                ),
            )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    now,
                    ws,
                    "approval.requested",
                    requested_by,
                    aid,
                    json.dumps({"action": action, "risk": risk}),
                ),
            )
            conn.commit()
        return {
            "approval_id": aid,
            "nonce": nonce,
            "expires_at": now + ttl_s,
            "status": "pending",
        }

    def get_approval(self, approval_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_approvals WHERE approval_id=?", (approval_id,)
            ).fetchone()
            return dict(row) if row else None

    def decide_approval(
        self,
        approval_id: str,
        decision: str,
        decided_by: str,
        nonce: str,
    ) -> Dict[str, Any]:
        if decision not in ("approved", "denied"):
            raise Invalid("bad decision")
        now = now_ts()
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM coord_approvals WHERE approval_id=?", (approval_id,)
            ).fetchone()
            if not row:
                raise NotFound("approval not found")
            if row["status"] != "pending":
                raise Conflict("already decided")
            if row["nonce"] != nonce:
                raise Forbidden("bad nonce")
            if row["expires_at"] <= now:
                conn.execute(
                    "UPDATE coord_approvals SET status='expired' WHERE approval_id=?",
                    (approval_id,),
                )
                conn.commit()
                raise Conflict("approval expired")
            conn.execute(
                "UPDATE coord_approvals SET status=?, decided_by=?, decided_at=? WHERE approval_id=?",
                (decision, decided_by, now, approval_id),
            )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    now,
                    row["workspace"],
                    "approval.decided",
                    decided_by,
                    approval_id,
                    json.dumps({"decision": decision}),
                ),
            )
            conn.commit()
        return self.get_approval(approval_id) or {}

    def list_approvals(
        self, workspace: str, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        ws = norm_workspace(workspace)
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM coord_approvals WHERE workspace=? AND status=? ORDER BY created_at DESC",
                    (ws, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM coord_approvals WHERE workspace=? ORDER BY created_at DESC",
                    (ws,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_policy(self, workspace: str) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value FROM coord_meta WHERE key=?", (f"policy:{ws}",)
            ).fetchone()
            if row:
                return json.loads(row["value"])
            return {
                "autonomy": "ask",
                "allow": ["read"],
                "ask": [
                    "edit",
                    "git:commit",
                    "git:push",
                    "delete",
                    "network",
                    "outside_workspace",
                ],
                "deny": ["secrets:read"],
                "approval_ttl_s": 900,
                "on_timeout": "deny",
                "status": "draft",
            }

    def propose_policy(self, workspace: str, policy: Dict[str, Any]) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        policy = dict(policy)
        policy["status"] = "draft"
        import hashlib

        h = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
        policy["_hash"] = h
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO coord_meta(key, value, updated_at) VALUES (?,?,?)",
                (f"policy:{ws}", json.dumps(policy), now_ts()),
            )
            conn.commit()
        return policy

    def activate_policy(
        self, workspace: str, policy_hash: str, decided_by: str
    ) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        policy = self.get_policy(ws)
        if policy.get("_hash") != policy_hash:
            raise Conflict("policy hash mismatch")
        policy["status"] = "active"
        policy["approved_by"] = decided_by
        policy["approved_at"] = iso_now()
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO coord_meta(key, value, updated_at) VALUES (?,?,?)",
                (f"policy:{ws}", json.dumps(policy), now_ts()),
            )
            conn.execute(
                "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                (
                    now_ts(),
                    ws,
                    "policy.activated",
                    decided_by,
                    ws,
                    json.dumps({"hash": policy_hash}),
                ),
            )
            conn.commit()
        return policy

    def events_since(
        self, workspace: str, since_seq: int = 0, limit: int = 100
    ) -> List[Dict[str, Any]]:
        ws = norm_workspace(workspace)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM coord_events WHERE workspace=? AND seq>? ORDER BY seq ASC LIMIT ?",
                (ws, since_seq, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def expire_all(self) -> Dict[str, int]:
        now = now_ts()
        with self._lock, self._conn() as conn:
            # leases
            rows = conn.execute(
                "SELECT task_id, workspace FROM coord_tasks WHERE lease_until IS NOT NULL AND lease_until < ? AND status IN ('claimed','in_progress')",
                (now,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE coord_tasks SET status='todo', owner=NULL, lease_until=NULL, updated_at=? WHERE task_id=?",
                    (iso_now(), r["task_id"]),
                )
                conn.execute(
                    "INSERT INTO coord_events(ts, workspace, type, actor, subject, payload) VALUES (?,?,?,?,?,?)",
                    (
                        now,
                        r["workspace"],
                        "task.released",
                        "system",
                        r["task_id"],
                        "{}",
                    ),
                )
            # locks
            conn.execute("DELETE FROM coord_locks WHERE expires_at < ?", (now,))
            # approvals
            conn.execute(
                "UPDATE coord_approvals SET status='expired' WHERE status='pending' AND expires_at < ?",
                (now,),
            )
            conn.commit()
        return {"released_tasks": len(rows)}

    def board(self, workspace: str) -> Dict[str, Any]:
        ws = norm_workspace(workspace)
        agents = self.list_agents(ws)
        tasks = self.list_tasks(ws)
        with self._conn() as conn:
            locks = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM coord_locks WHERE workspace=? AND expires_at > ?",
                    (ws, now_ts()),
                ).fetchall()
            ]
            pending = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM coord_approvals WHERE workspace=? AND status='pending' ORDER BY created_at DESC LIMIT 10",
                    (ws,),
                ).fetchall()
            ]
        return {
            "workspace": ws,
            "agents": agents,
            "tasks": tasks,
            "locks": locks,
            "pending_approvals": pending,
        }

    def write_board_doc(self, workspace: str) -> None:
        ws = norm_workspace(workspace)
        b = self.board(ws)
        lines = [f"# Coord board: {ws}", "", "## Agents"]
        for a in b["agents"]:
            lines.append(
                f"- {a['agent_id']} ({a['app']}, {a['status']}, role={a.get('role')})"
            )
        lines.append("")
        lines.append("## Tasks")
        for t in b["tasks"]:
            lines.append(
                f"- [{t['status']}] {t['task_id']}: {t['title']} (owner={t.get('owner')})"
            )
        lines.append("")
        lines.append("## Locks")
        for lock in b["locks"]:
            lines.append(
                f"- {lock['resource']} -> {lock['owner']} (token {lock['fencing_token']})"
            )
        lines.append("")
        lines.append("## Pending approvals")
        for a in b["pending_approvals"]:
            lines.append(f"- {a['approval_id']}: {a['action']} ({a['risk']})")
        content = "\n".join(lines)
        if len(content) > 8000:
            content = content[:7900] + "\n...truncated..."
        doc_id = f"coord-board:{ws}"
        meta = json.dumps(
            {"workspace": ws, "agents": len(b["agents"]), "tasks": len(b["tasks"])}
        )
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO documents(id, domain, content, metadata, created_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    domain=excluded.domain, content=excluded.content,
                    metadata=excluded.metadata, created_at=excluded.created_at
                """,
                (doc_id, f"coord:{ws}", content, meta, iso_now()),
            )
            conn.commit()


def backup_db(db_path: Path) -> Path:
    db_path = Path(db_path)
    if not db_path.exists():
        return db_path
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    dst = db_path.with_name(db_path.name + f".coord-backup-{ts}")
    import shutil

    shutil.copy2(db_path, dst)
    # copy sidecars if present
    for suf in ("-wal", "-shm"):
        side = Path(str(db_path) + suf)
        if side.exists():
            shutil.copy2(side, Path(str(dst) + suf))
    return dst


def ensure_schema(db_path: Optional[Path] = None) -> Path:
    path = db_path or resolve_db_path()
    conn = connect(path)
    try:
        init_schema(conn)
    finally:
        conn.close()
    return path
