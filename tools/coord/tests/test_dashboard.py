import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import coordd
from core import Store
from dashboard import LINK_LIMIT, ROW_LIMIT, VIEWS, activity
from worktrees import canonical

CREATED = "2026-01-01T10:00:00Z"


class DashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.store = Store(path / "agentdb.sqlite")
        self.project = canonical(path / "project")
        self.other = canonical(path / "other")
        self.empty = canonical(path / "empty")

    def task(
        self,
        task_id: str,
        project: str | None = None,
        status: str = "queued",
        parent: str | None = None,
    ) -> None:
        project = project or self.project
        with self.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workflow_tasks (
                       id, request_key, coordinator, requester, coordinator_directory, parent_id,
                       role, title, brief, repository, directory, git_dir, branch, base,
                       managed, writable, status, created_at
                   ) VALUES (?, ?, 'owner', 'requester', ?, ?, 'coord-coder', ?, 'private brief',
                       ?, ?, 'common-git-dir', 'main', 'main', 0, 0, ?, ?)""",
                (
                    task_id,
                    task_id,
                    project,
                    parent,
                    task_id.title(),
                    project,
                    project,
                    status,
                    CREATED,
                ),
            )

    def workspace(self) -> None:
        with self.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workspaces (
                       id, coordinator, coordinator_directory, request_key, name, name_key,
                       directory, git_dir, branch, base, base_commit, status, created_at
                   ) VALUES ('workspace', 'owner', ?, 'key', 'Scratch', 'scratch',
                       ?, 'git-dir', 'scratch', 'main', 'commit', 'ready', ?)""",
                (self.empty, canonical(Path(self.empty) / "scratch"), CREATED),
            )

    def message(self, message_id: str, sender: str, recipient: str) -> None:
        task_id = sender if recipient == "coordinator" else recipient
        with self.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workflow_direct_messages (
                       id, request_key, task_id, coordinator, git_dir, sender, recipient,
                       from_address, to_address, text, created_at
                   ) VALUES (?, ?, ?, 'owner', 'common-git-dir', 'sender-session',
                       'recipient-session', ?, ?, 'Private conversation', ?)""",
                (message_id, message_id, task_id, sender, recipient, CREATED),
            )

    def test_project_catalog_includes_workspace_without_tasks(self) -> None:
        self.workspace()
        self.task("running", status="running")
        self.task("closed", status="accepted")
        self.task("other", self.other)
        for view in VIEWS:
            with self.subTest(view=view):
                result = activity(self.store, view, self.project)
                self.assertEqual(
                    result["projects"], sorted([self.project, self.other, self.empty])
                )
                self.assertEqual(
                    result["counts"], {"running": 1, "waiting": 0, "closed": 1}
                )
                self.assertTrue(
                    all(row["project"] == self.project for row in result["rows"])
                )
        result = activity(self.store, "workspaces", self.empty)
        self.assertEqual(result["total"], 2)
        self.assertEqual(
            {row["kind"] for row in result["rows"]}, {"worktree", "original"}
        )

    def test_graph_returns_scoped_links(self) -> None:
        self.task("parent")
        self.task("prerequisite", status="accepted")
        self.task("child", parent="parent")
        self.task("other", self.other)
        with self.store._conn() as db, db:
            db.executemany(
                "INSERT INTO coord_workflow_dependencies VALUES (?, ?)",
                [("parent", "prerequisite"), ("child", "other")],
            )
        result = activity(self.store, "graph", self.project)
        rows = {row["id"]: row for row in result["rows"]}
        self.assertEqual(rows["parent"]["role"], "coord-coder")
        self.assertEqual(
            rows["parent"]["dependencies"],
            [{"id": "prerequisite", "title": "Prerequisite", "status": "accepted"}],
        )
        self.assertEqual(
            rows["prerequisite"]["dependents"],
            [{"id": "parent", "title": "Parent", "status": "queued"}],
        )
        self.assertEqual(
            rows["parent"]["children"],
            [{"id": "child", "title": "Child", "status": "queued"}],
        )
        self.assertEqual(rows["child"]["parent_id"], "parent")
        self.assertEqual(rows["child"]["dependencies"], [])
        self.assertNotIn("other", rows)

    def test_team_and_graph_are_bounded(self) -> None:
        self.task("parent", status="running")
        for index in range(ROW_LIMIT):
            self.task(f"child-{index}", parent="parent")
        team = activity(self.store, "team", self.project)
        self.assertEqual(team["total"], ROW_LIMIT + 1)
        self.assertEqual(len(team["rows"]), ROW_LIMIT)
        self.assertNotIn("brief", team["rows"][0])
        graph = activity(self.store, "graph", self.project)
        self.assertEqual(graph["rows"][0]["id"], "parent")
        self.assertEqual(len(graph["rows"][0]["children"]), LINK_LIMIT)

    def test_history_and_decisions_follow_actual_changes(self) -> None:
        self.task("task")
        with self.store._conn() as db, db:
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'running' WHERE id = 'task'"
            )
            db.execute(
                """INSERT INTO coord_workflow_checkpoints VALUES
                   ('task', 'key', 1, 'private progress', 'private next step', ?)""",
                (CREATED,),
            )
            db.execute(
                """INSERT INTO coord_workflow_acceptance_results (task_id, revision, report, outcome)
                   VALUES ('task', 1, 'private report', ?)""",
                (json.dumps({"issues": ["private issue"]}),),
            )
            db.execute("UPDATE coord_workflow_tasks SET revision = 2 WHERE id = 'task'")
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'reported' WHERE id = 'task'"
            )
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'accepted' WHERE id = 'task'"
            )
            db.execute(
                "UPDATE coord_workflow_tasks SET status = 'accepted' WHERE id = 'task'"
            )

        history = activity(self.store, "history", self.project)
        self.assertEqual(
            [row["kind"] for row in reversed(history["rows"])],
            [
                "created",
                "status",
                "checkpoint",
                "acceptance_check",
                "revised",
                "status",
                "accepted",
            ],
        )
        decisions = activity(self.store, "decisions", self.project)
        self.assertEqual(
            [row["kind"] for row in decisions["rows"]],
            [
                "accepted",
                "revised",
                "acceptance_check",
            ],
        )
        self.assertEqual(decisions["rows"][0]["previous_status"], "reported")
        self.assertEqual(decisions["rows"][1]["revision"], 2)
        self.assertEqual(decisions["rows"][2]["outcome"], "returned")
        self.assertTrue(all(row["created_at"] for row in history["rows"]))
        self.assertNotIn("private", json.dumps(history))

    def test_legacy_rows_preserve_only_known_facts_and_dates(self) -> None:
        with self.store._conn() as db, db:
            db.execute("DROP TRIGGER coord_workflow_activity_create")
            db.execute("DROP TRIGGER coord_workflow_activity_checkpoint")
            db.execute("DROP TRIGGER coord_workflow_activity_acceptance")
        self.task("legacy", status="cancelled")
        with self.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workflow_checkpoints VALUES
                   ('legacy', 'key', 1, 'progress', 'next step', ?)""",
                (CREATED,),
            )
            db.execute(
                """INSERT INTO coord_workflow_acceptance_results (task_id, revision, report, outcome)
                   VALUES ('legacy', 1, 'report', '{"issues": []}')"""
            )
        # Reopening installs the new triggers without backdating transitions.
        self.store = Store(self.store.db_path)
        rows = {
            row["kind"]: row
            for row in activity(self.store, "history", self.project)["rows"]
        }
        self.assertEqual(
            set(rows), {"created", "checkpoint", "cancelled", "acceptance_check"}
        )
        self.assertEqual(rows["created"]["created_at"], CREATED)
        self.assertIsNone(rows["created"]["status"])
        self.assertEqual(rows["checkpoint"]["created_at"], CREATED)
        self.assertIsNone(rows["cancelled"]["created_at"])
        self.assertIsNone(rows["acceptance_check"]["created_at"])

    def test_messages_use_private_direct_records_and_validate_scope(self) -> None:
        self.task("first")
        self.task("second")
        self.task("other", self.other)
        self.message("valid", "first", "second")
        self.message("coord", "first", "coordinator")
        self.message("outside", "other", "coordinator")
        self.message("cross_project", "other", "second")
        with self.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workflow_messages (id, task_id, recipient, text)
                   VALUES ('internal', 'first', 'sender-session', 'Internal prompt')"""
            )
        result = activity(self.store, "messages", self.project, "other")
        self.assertEqual(result["total"], 2)
        reply, direct = result["rows"]
        self.assertEqual(reply["to_role"], "coord-coordinator")
        self.assertEqual(direct["id"], "valid")
        self.assertEqual(direct["text"], "Private conversation")
        self.assertEqual(direct["from_role"], "coord-coder")
        self.assertNotIn("sender-session", json.dumps(result))

    def test_http_new_views_require_session_and_tasks_keep_shape(self) -> None:
        self.workspace()
        self.task("task")
        state = SimpleNamespace(
            store=self.store,
            bootstrap_code="bootstrap",
            panel_sessions=set(),
            panel_csrf={},
        )
        with (
            patch.object(coordd, "STATE", state),
            patch.object(coordd, "log"),
            coordd.http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), coordd.Handler
            ) as server,
        ):
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                conn = http.client.HTTPConnection(*server.server_address, timeout=5)
                self.addCleanup(conn.close)

                conn.request("GET", "/api/activity?view=messages")
                response = conn.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
                conn.request("GET", "/?code=bootstrap")
                response = conn.getresponse()
                self.assertEqual(response.status, 302)
                cookie = response.getheader("Set-Cookie").split(";", 1)[0]
                response.read()
                for query in ("", "?view=tasks", "?view=team"):
                    conn.request(
                        "GET", "/api/activity" + query, headers={"Cookie": cookie}
                    )
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    body = json.loads(response.read())
                    self.assertIn(self.empty, body["projects"])
                    expected = (
                        {"rows", "total"}
                        if query == "?view=team"
                        else {"tasks", "detail"}
                    )
                    self.assertEqual(body.keys(), {"projects", "counts"} | expected)
            finally:
                server.shutdown()
                thread.join(5)


if __name__ == "__main__":
    unittest.main()
