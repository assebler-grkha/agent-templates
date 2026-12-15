import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys

sys.path.insert(0, sys_path)

import core
from core import Store, CoordError, Conflict, Forbidden, RateLimited, Invalid


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db = os.path.join(self.d, "coord.db")
        self.s = Store(self.db, rate_limit=1000)
        self.ws = os.path.join(self.d, "ws").replace("\\", "/")
        os.makedirs(self.ws, exist_ok=True)
        self.s.register_agent("a1", self.ws, "test", role="architect")
        self.s.register_agent("a2", self.ws, "test", role="refactorer")

    def tearDown(self):
        pass


class TestClaimRace(Base):
    def test_one_winner(self):
        t = self.s.create_task(self.ws, "task", "a1")
        tid = t["task_id"]
        results = {"ok": 0, "fail": 0}
        barrier = threading.Barrier(2)

        def worker(aid):
            barrier.wait()
            try:
                self.s.claim_task(tid, aid, lease_s=60)
                results["ok"] += 1
            except CoordError:
                results["fail"] += 1

        th1 = threading.Thread(target=worker, args=("a1",))
        th2 = threading.Thread(target=worker, args=("a2",))
        th1.start()
        th2.start()
        th1.join()
        th2.join()
        self.assertEqual(results["ok"], 1)
        self.assertEqual(results["fail"], 1)
        task = self.s.get_task(tid)
        self.assertEqual(task["status"], "claimed")
        self.assertIn(task["owner"], ("a1", "a2"))

    def test_stale_version(self):
        t = self.s.create_task(self.ws, "task2", "a1")
        tid = t["task_id"]
        self.s.claim_task(tid, "a1", lease_s=60)
        self.s.update_task(tid, "a1", status="in_progress")
        with self.assertRaises(Conflict):
            self.s.update_task(tid, "a1", status="done", version=1)

    def test_dependency(self):
        d = self.s.create_task(self.ws, "dep", "a1")
        t = self.s.create_task(self.ws, "main", "a1", depends_on=[d["task_id"]])
        with self.assertRaises(Conflict):
            self.s.claim_task(t["task_id"], "a1", lease_s=60)
        self.s.claim_task(d["task_id"], "a1", lease_s=60)
        self.s.complete_task(d["task_id"], "a1")
        r = self.s.claim_task(t["task_id"], "a1", lease_s=60)
        self.assertEqual(r["status"], "claimed")

    def test_lease_expiry_requeues(self):
        t = self.s.create_task(self.ws, "lease", "a1")
        tid = t["task_id"]
        self.s.claim_task(tid, "a1", lease_s=0)
        time.sleep(0.05)
        self.s.expire_all()
        task = self.s.get_task(tid)
        self.assertEqual(task["status"], "todo")
        self.assertIsNone(task["owner"])


class TestMessages(Base):
    def test_idempotent(self):
        m1 = self.s.send_message(
            self.ws, "a1", "a2", "notify", "hi", idempotency_key="k1"
        )
        m2 = self.s.send_message(
            self.ws, "a1", "a2", "notify", "hi2", idempotency_key="k1"
        )
        self.assertEqual(m1["message_id"], m2["message_id"])
        # only one row
        with self.s._conn() as c:
            n = c.execute(
                "SELECT COUNT(*) FROM coord_messages WHERE idempotency_key='k1'"
            ).fetchone()[0]
        self.assertEqual(n, 1)

    def test_hop_limit(self):
        with self.assertRaises(Invalid):
            self.s.send_message(self.ws, "a1", "a2", "notify", "hi", hop_count=4)

    def test_rate_limit(self):
        s = Store(self.db, rate_limit=2)
        s.register_agent("r1", self.ws, "test")
        s.send_message(self.ws, "r1", "a2", "notify", "m1")
        s.send_message(self.ws, "r1", "a2", "notify", "m2")
        with self.assertRaises(RateLimited):
            s.send_message(self.ws, "r1", "a2", "notify", "m3")

    def test_broadcast_inbox(self):
        self.s.send_message(
            self.ws, "a1", None, "notify", "broadcast", requires_ack=True
        )
        msgs_a2 = self.s.inbox("a2", wait=0)
        self.assertEqual(len(msgs_a2), 1)
        msgs_a1 = self.s.inbox("a1", wait=0)
        # sender does not receive own broadcast
        self.assertEqual(len(msgs_a1), 0)
        seq = msgs_a2[0]["seq"]
        self.s.ack("a2", [seq])
        # second inbox empty
        self.assertEqual(self.s.inbox("a2", wait=0), [])

    def test_cursor(self):
        self.s.send_message(self.ws, "a1", "a2", "notify", "m1")
        self.s.send_message(self.ws, "a1", "a2", "notify", "m2")
        first = self.s.inbox("a2", limit=1)
        self.assertEqual(len(first), 1)
        second = self.s.inbox("a2")
        self.assertEqual(len(second), 1)

    def test_message_cursor_no_duplicate(self):
        self.s.send_message(self.ws, "a1", "a2", "notify", "m1")
        self.s.inbox("a2")
        self.assertEqual(self.s.inbox("a2"), [])


class TestLocks(Base):
    def test_fencing(self):
        r1 = self.s.acquire_lock(self.ws, "file:x", "a1", ttl_s=60)
        token = r1["fencing_token"]
        # expired lease -> new token
        # force expiry by direct update
        with self.s._conn() as c:
            c.execute(
                "UPDATE coord_locks SET expires_at=0 WHERE workspace=? AND resource=?",
                (self.ws, "file:x"),
            )
            c.commit()
        r2 = self.s.acquire_lock(self.ws, "file:x", "a2", ttl_s=60)
        self.assertNotEqual(r2["fencing_token"], token)
        with self.assertRaises(Forbidden):
            self.s.release_lock(self.ws, "file:x", "a1", token)
        self.assertTrue(
            self.s.release_lock(self.ws, "file:x", "a2", r2["fencing_token"])[
                "released"
            ]
        )

    def test_check(self):
        self.s.acquire_lock(self.ws, "res", "a1", ttl_s=60)
        self.assertFalse(self.s.check_lock(self.ws, "res", "a2")["allowed"])
        self.assertTrue(self.s.check_lock(self.ws, "res", "a1")["allowed"])

    def test_conflict(self):
        self.s.acquire_lock(self.ws, "res2", "a1", ttl_s=60)
        with self.assertRaises(Conflict):
            self.s.acquire_lock(self.ws, "res2", "a2", ttl_s=60)


class TestApprovals(Base):
    def test_timeout(self):
        ap = self.s.request_approval(self.ws, "a1", "git:push", "high", ttl_s=0)
        time.sleep(0.05)
        self.s.expire_all()
        got = self.s.get_approval(ap["approval_id"])
        self.assertEqual(got["status"], "expired")
        with self.assertRaises(Conflict):
            self.s.decide_approval(ap["approval_id"], "approved", "human", ap["nonce"])

    def test_decide(self):
        ap = self.s.request_approval(self.ws, "a1", "deploy", "high", ttl_s=60)
        r = self.s.decide_approval(ap["approval_id"], "approved", "human", ap["nonce"])
        self.assertEqual(r["status"], "approved")
        with self.assertRaises(Conflict):
            self.s.decide_approval(ap["approval_id"], "denied", "human", ap["nonce"])

    def test_bad_nonce(self):
        ap = self.s.request_approval(self.ws, "a1", "deploy", "high", ttl_s=60)
        with self.assertRaises(Forbidden):
            self.s.decide_approval(ap["approval_id"], "approved", "human", "wrong")


class TestPolicy(Base):
    def test_propose_activate(self):
        p = self.s.propose_policy(self.ws, {"autonomy": "workspace", "allow": ["read"]})
        h = p["_hash"]
        r = self.s.activate_policy(self.ws, h, "human")
        self.assertEqual(r["status"], "active")
        with self.assertRaises(Conflict):
            self.s.activate_policy(self.ws, "bad", "human")

    def test_default(self):
        p = self.s.get_policy(self.ws)
        self.assertEqual(p["status"], "draft")
        self.assertIn("read", p["allow"])


class TestBoardDoc(Base):
    def test_write(self):
        self.s.create_task(self.ws, "t", "a1")
        self.s.write_board_doc(self.ws)
        with self.s._conn() as c:
            row = c.execute(
                "SELECT content FROM documents WHERE id=?", (f"coord-board:{self.ws}",)
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("t", row[0])


class TestEvents(Base):
    def test_events_since(self):
        self.s.send_message(self.ws, "a1", "a2", "notify", "m")
        evs = self.s.events_since(self.ws, 0)
        self.assertTrue(any(e["type"] == "message.sent" for e in evs))
        last = evs[-1]["seq"]
        self.assertEqual(self.s.events_since(self.ws, last), [])


class TestDatabasePath(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        legacy = (
            self.root
            / ".opencode-mcp"
            / "pathfinder-app"
            / ".agentdb"
            / "pathfinder.db"
        )
        legacy.parent.mkdir(parents=True)
        legacy.touch()
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key
            not in (
                "COORD_DB",
                "AGENTDB_PATH",
                "OPENCODE_AGENTDB_PATH",
                "COORD_RUNTIME_DIR",
            )
        }
        self.env["COORD_RUNTIME_DIR"] = str(self.runtime)
        self.home = self.enterContext(
            patch.object(core.Path, "home", return_value=self.root)
        )
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

    def test_default_database_is_created_without_legacy_fallback(self):
        expected = self.runtime / "coord.db"
        self.assertEqual(core.resolve_db_path(), expected)
        self.assertEqual(core.ensure_schema(), expected)
        self.assertTrue(expected.is_file())
        conn = sqlite3.connect(expected)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        self.assertIn("coord_workflow_tasks", tables)
        self.assertIn("documents", tables)

    def test_coord_mcp_main_initializes_database(self):
        import runpy
        import fastmcp

        script = Path(__file__).resolve().parents[1] / "coord_mcp.py"
        with patch.object(fastmcp.FastMCP, "run", lambda self: None):
            runpy.run_path(str(script), run_name="__main__")
        self.assertTrue((self.runtime / "coord.db").is_file())

    def test_env_override_and_db_path_file(self):
        override = self.root / "override.db"
        with patch.dict(os.environ, {"COORD_DB": str(override)}):
            self.assertEqual(core.resolve_db_path(), override)
        configured = self.root / "configured.db"
        (self.runtime / "db-path.txt").write_text(str(configured), encoding="utf-8")
        self.assertEqual(core.resolve_db_path(), configured)


if __name__ == "__main__":
    unittest.main()
