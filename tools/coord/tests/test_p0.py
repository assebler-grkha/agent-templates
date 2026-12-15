import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import desktop_api
import desktop_roles
import roles
import core
from core import Conflict, Forbidden, Invalid, NotFound, Store
from test_workflow import WorkflowFixture
from workflow import Workflow
from worktrees import canonical


CRITERIA = [
    {"id": "test", "kind": "test", "description": "Relevant tests pass"},
]


class SchemaMigrationTest(unittest.TestCase):
    def test_v8_to_v9_migration_is_additive_and_idempotent(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "coord.db"
        schema = core.SCHEMA_PATH.read_text(encoding="utf-8")
        conn = sqlite3.connect(path)
        try:
            conn.executescript(schema)
            conn.executescript(
                """
                DROP TABLE coord_acceptance_defaults;
                DROP TABLE coord_task_templates;
                DROP TABLE coord_project_rules;
                DROP TABLE coord_roles;
                DROP TABLE coord_workflow_acceptance;
                CREATE TABLE coord_workflow_acceptance (
                    task_id TEXT PRIMARY KEY REFERENCES coord_workflow_tasks(id),
                    checks TEXT NOT NULL,
                    require_independent_review INTEGER NOT NULL,
                    max_acceptance_returns INTEGER NOT NULL,
                    automatic_returns INTEGER NOT NULL DEFAULT 0
                );
                UPDATE coord_meta SET value = '8' WHERE key = 'schema_version';
                """
            )
            core.init_schema(conn)
            core.init_schema(conn)
            version = conn.execute(
                "SELECT value FROM coord_meta WHERE key = 'schema_version'"
            ).fetchone()[0]
            self.assertEqual(version, "9")
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            for table in (
                "coord_roles",
                "coord_acceptance_defaults",
                "coord_task_templates",
                "coord_project_rules",
            ):
                self.assertIn(table, tables)
            columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(coord_workflow_acceptance)")
            }
            self.assertIn("auto_accept", columns)
            ids = {
                row[0]
                for row in conn.execute("SELECT id FROM coord_roles WHERE builtin = 1")
            }
            self.assertEqual(
                ids,
                {
                    "coord-coordinator",
                    "coord-builder",
                    "coord-reviewer",
                    "coord-tester",
                    "coord-researcher",
                },
            )
        finally:
            conn.close()


class RolesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.flow = Workflow(
            Store(Path(temp.name) / "coord.db"), Path(temp.name) / "wt"
        )

    def db(self):
        return self.flow.store._conn()

    def test_builtin_seed_protections_and_crud(self):
        with self.db() as db, db:
            roles.ensure_builtin_roles(db)
            seeded = {role["id"]: role for role in roles.public_list(db)}
            self.assertTrue(seeded["coord-coordinator"]["protected"])
            self.assertEqual(seeded["coord-coordinator"]["kind"], "coordinator")
            self.assertTrue(seeded["coord-builder"]["writable"])
            self.assertTrue(seeded["coord-reviewer"]["reviewer"])
            self.assertFalse(roles.is_reviewer(db, "coord-builder"))
            self.assertTrue(roles.is_reviewer(db, "coord-reviewer"))
            self.assertTrue(roles.writable_for(db, "coord-tester"))
            self.assertFalse(roles.writable_for(db, "coord-researcher"))

            for bad in ("builder", "coord-", "coord-A", "coord-a b", "other"):
                with self.subTest(bad=bad), self.assertRaises(Invalid):
                    roles.create(db, {"id": bad, "label": "Bad"})
            with self.assertRaises(Invalid):
                roles.create(db, {"id": "coord-qa", "label": "QA", "extra": 1})
            created = roles.create(
                db,
                {
                    "id": "coord-qa",
                    "label": "Проверка",
                    "description": "QA",
                    "writable": True,
                },
            )
            self.assertEqual(created["id"], "coord-qa")
            self.assertTrue(created["writable"])
            with self.assertRaises(Conflict):
                roles.create(db, {"id": "coord-qa", "label": "Again"})
            updated = roles.update(db, "coord-qa", {"label": "QA 2"})
            self.assertEqual(updated["label"], "QA 2")
            self.assertEqual(updated["id"], "coord-qa")
            with self.assertRaises(Invalid):
                roles.update(db, "coord-qa", {"id": "coord-other"})
            with self.assertRaises(Forbidden):
                roles.delete(db, "coord-builder")
            with self.assertRaises(Forbidden):
                roles.delete(db, "coord-coordinator")
            with self.assertRaises(Forbidden):
                roles.update(db, "coord-coordinator", {"enabled": False})
            with self.assertRaises(Forbidden):
                roles.update(db, "coord-builder", {"writable": False})
            with self.assertRaises(NotFound):
                roles.delete(db, "coord-missing")

            task = self._task(db, "t1", "coord-qa", "running")
            self.assertIsNotNone(task)
            with self.assertRaises(Conflict):
                roles.update(db, "coord-qa", {"enabled": False})
            with self.assertRaises(Conflict):
                roles.delete(db, "coord-qa")
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'accepted' WHERE id = 't1'"
            )
            archived = roles.delete(db, "coord-qa")
            self.assertTrue(archived["archived"])
            self.assertNotIn("coord-qa", [r["id"] for r in roles.public_list(db)])
            self.assertIsNotNone(roles.get(db, "coord-qa"))
            with self.assertRaises(Invalid):
                roles.require_worker_role(db, "coord-qa")
            with self.assertRaises(Conflict):
                roles.update(db, "coord-qa", {"label": "Archived"})
            custom = roles.create(db, {"id": "coord-ops", "label": "Ops"})
            disabled = roles.update(db, "coord-ops", {"enabled": False})
            self.assertFalse(disabled["enabled"])
            self.assertFalse(roles.writable_for(db, "coord-ops"))
            self.assertIsNone(roles.get(db, "coord-missing"))
            with self.assertRaises(Invalid):
                roles.require_worker_role(db, "coord-coordinator")
            with self.assertRaises(Invalid):
                roles.require_worker_role(db, "missing")

    def _task(self, db, task_id, role, status):
        db.execute(
            """INSERT INTO coord_workflow_tasks (
                   id, request_key, coordinator, requester, coordinator_directory,
                   role, title, brief, repository, directory, git_dir, branch, base,
                   managed, writable, status, created_at
               ) VALUES (?, ?, 'owner', 'owner', '/tmp/project', ?, 'T', '{}',
                   '/tmp/project', '/tmp/project', '/tmp/project', 'main', 'main',
                   0, 0, ?, '2026-01-01T00:00:00Z')""",
            (task_id, task_id, role, status),
        )
        return db.execute(
            "SELECT * FROM coord_workflow_tasks WHERE id = ?", (task_id,)
        ).fetchone()


class DesktopApiTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = root / "project"
        self.other = root / "other"
        self.project.mkdir()
        self.other.mkdir()
        self.flow = Workflow(Store(root / "coord.db"), root / "worktrees")

    def task(
        self, task_id, coordinator="owner", project=None, session=None, status="running"
    ):
        project = canonical(project or self.project)
        with self.flow.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workflow_tasks (
                       id, request_key, coordinator, requester, coordinator_directory,
                       role, title, brief, repository, directory, git_dir, branch, base,
                       managed, writable, status, created_at, session_id
                   ) VALUES (?, ?, ?, ?, ?, 'coord-builder', 'T', '{}', ?, ?, ?, 'main',
                       'main', 0, 1, ?, '2026-01-01T00:00:00Z', ?)""",
                (
                    task_id,
                    task_id,
                    coordinator,
                    coordinator,
                    str(project),
                    str(project),
                    str(project),
                    str(project),
                    status,
                    session,
                ),
            )

    def body(self, action="noop", **fields):
        return {
            "origin": str(self.project),
            "session": "owner",
            "agent": "coord-coordinator",
            "action": action,
            **fields,
        }

    def test_resolve_allows_new_coordinator_project_only(self):
        actor = desktop_api.resolve(self.flow, self.body())
        self.assertEqual(actor.origin, canonical(self.project))
        self.assertEqual(actor.session, "owner")
        self.assertEqual(actor.agent, "coord-coordinator")
        with self.assertRaises(Forbidden):
            desktop_api.resolve(self.flow, {**self.body(), "agent": "coord-builder"})
        with self.assertRaises(Forbidden):
            desktop_api.resolve(self.flow, {**self.body(), "agent": "missing"})
        relative = {**self.body(), "origin": "relative/path"}
        with self.assertRaises(Invalid):
            desktop_api.resolve(self.flow, relative)
        self.task("worker-task", session="worker")
        with self.assertRaises(Forbidden):
            desktop_api.resolve(self.flow, {**self.body(), "session": "worker"})
        self.task("foreign", coordinator="other", project=self.other)
        with self.assertRaises(Forbidden):
            desktop_api.resolve(self.flow, {**self.body(), "origin": str(self.other)})
        with self.assertRaises(Invalid):
            desktop_api.resolve(self.flow, {**self.body(), "extra": "x"})

    def test_whitelist_spoofing_and_idempotency(self):
        calls = []

        def noop(actor, payload):
            calls.append((actor.session, dict(payload)))
            return {"echo": payload.get("value")}

        with (
            patch.dict(desktop_roles.ACTIONS, {"noop": noop}),
            patch.dict(desktop_api.ACTION_FIELDS, {"noop": frozenset({"value"})}),
        ):
            with self.assertRaises(Invalid):
                desktop_api.command(
                    self.flow, self.body(action="other", requestId="r0")
                )
            with self.assertRaises(Invalid):
                desktop_api.command(
                    self.flow, {**self.body(requestId="r1"), "extra": 1}
                )
            for payload in ({"origin": str(self.other)}, {"agent": "coord-builder"}):
                with self.subTest(payload=payload), self.assertRaises(Invalid):
                    desktop_api.command(
                        self.flow,
                        self.body(action="noop", requestId="r2", payload=payload),
                    )
            with self.assertRaises(Invalid):
                desktop_api.command(self.flow, self.body(action="noop"))
            with self.assertRaises(Invalid):
                desktop_api.read(
                    self.flow,
                    self.body(action="noop", payload={"value": 1, "extra": 2}),
                )
            first = desktop_api.command(
                self.flow,
                self.body(action="noop", requestId="req-1", payload={"value": 7}),
            )
            second = desktop_api.command(
                self.flow,
                self.body(action="noop", requestId="req-1", payload={"value": 7}),
            )
            self.assertEqual(first, {"echo": 7})
            self.assertEqual(second, first)
            self.assertEqual(len(calls), 1)
            with self.flow.store._conn() as db:
                row = db.execute(
                    "SELECT value FROM coord_meta WHERE key = ?",
                    ("desktop:owner:noop:req-1",),
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row["value"])["result"], {"echo": 7})
            third = desktop_api.command(
                self.flow,
                self.body(action="noop", requestId="req-2", payload={"value": 8}),
            )
            self.assertEqual(third, {"echo": 8})
            self.assertEqual(len(calls), 2)
            direct = desktop_api.read(
                self.flow, self.body(action="noop", payload={"value": 9})
            )
            self.assertEqual(direct, {"echo": 9})
            self.assertEqual(len(calls), 3)
            alternative = desktop_api.command(
                self.flow,
                {
                    **{k: v for k, v in self.body(action="noop").items()},
                    "requestID": "req-3",
                    "payload": {"value": 10},
                },
            )
            self.assertEqual(alternative, {"echo": 10})
        with self.assertRaises(Invalid):
            desktop_api.read(self.flow, self.body(action="noop"))

    def test_roles_operation_and_custom_reviewer_acceptance(self):
        with self.flow.store._conn() as db, db:
            roles.create(
                db,
                {
                    "id": "coord-auditor",
                    "label": "Аудитор",
                    "writable": False,
                    "reviewer": True,
                },
            )
        listed = self.flow.handle("roles", {})["roles"]
        self.assertIn("coord-auditor", [role["id"] for role in listed])
        with self.flow.store._conn() as db:
            self.assertTrue(roles.is_reviewer(db, "coord-auditor"))


class CustomReviewerWorkflowTest(WorkflowFixture):
    def test_custom_reviewer_role_is_used_by_acceptance(self):
        with self.flow.store._conn() as db, db:
            roles.create(
                db,
                {
                    "id": "coord-auditor",
                    "label": "Аудитор",
                    "writable": False,
                    "reviewer": True,
                },
            )
        target = self.create(
            "work",
            require_independent_review=True,
            acceptance_checks=CRITERIA,
        )
        self.start(target, "worker")
        report = self.flow.report(
            {
                "id": target["id"],
                "revision": target["revision"],
                "session": "worker",
                "agent": target["role"],
                "kind": "result",
                "text": "Result",
                "checks": [{"criterion_id": "test", "status": "pass", "details": "ok"}],
            }
        )
        review_task = self.create(
            "review",
            role="coord-auditor",
            worktree=True,
            base=target["branch"],
        )
        self.start(review_task, "auditor")
        review = {
            "task_id": target["id"],
            "revision": target["revision"],
            "status": "pass",
            "details": "Independent check passed",
        }
        reviewed = self.flow.report(
            {
                "id": review_task["id"],
                "revision": review_task["revision"],
                "session": "auditor",
                "agent": "coord-auditor",
                "kind": "result",
                "text": "Reviewed",
                "review": review,
            }
        )
        self.flow.decide(
            {
                "id": review_task["id"],
                "revision": reviewed["revision"],
                "session": "coordinator",
                "action": "accept",
            }
        )
        accepted = self.flow.decide(
            {
                "id": report["id"],
                "revision": report["revision"],
                "session": "coordinator",
                "action": "accept",
                "review_task_id": review_task["id"],
            }
        )
        self.assertEqual(accepted["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
