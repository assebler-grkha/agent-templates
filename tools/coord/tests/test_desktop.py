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
from core import Forbidden, Invalid, Store
from dashboard import DESKTOP_VIEWS, ROW_LIMIT, TASK_DETAIL_LIMIT, DesktopActivity
from test_workflow import WorkflowFixture
from workflow import Workflow
from worktrees import canonical


class DesktopTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = canonical(root / "project")
        self.other = canonical(root / "other-project")
        self.worker = canonical(root / "worker")
        self.store = Store(root / "coord.sqlite")
        self.flow = Workflow(self.store, root / "worktrees")

    def task(
        self,
        task_id: str,
        *,
        coordinator: str = "owner",
        project: str | None = None,
        directory: str | None = None,
        worker_session: str | None = None,
        status: str = "queued",
        parent: str | None = None,
    ) -> None:
        project = project or self.project
        with self.store._conn() as db, db:
            db.execute(
                """INSERT INTO coord_workflow_tasks (
                       id, request_key, coordinator, requester, coordinator_directory, parent_id,
                       role, title, brief, repository, directory, git_dir, branch, base,
                       managed, writable, status, created_at, session_id, report, error
                   ) VALUES (?, ?, ?, ?, ?, ?, 'coord-builder', ?, 'private brief',
                       ?, ?, 'common-git-dir', 'main', 'main', 1, 1, ?,
                       '2026-01-01T10:00:00Z', ?, ?, ?)""",
                (
                    task_id,
                    task_id,
                    coordinator,
                    coordinator,
                    project,
                    parent,
                    task_id,
                    project,
                    directory or project,
                    status,
                    worker_session,
                    "r" * (TASK_DETAIL_LIMIT + 1),
                    "e" * (TASK_DETAIL_LIMIT + 1),
                ),
            )

    def query(
        self,
        view: str = "tasks",
        session: str = "owner",
        origin: str | None = None,
        **fields: object,
    ) -> DesktopActivity:
        return self.flow.desktop(
            {
                "origin": origin or self.project,
                "session": session,
                "view": view,
                **fields,
            }
        )

    def test_scopes_all_views_and_allows_completed_bound_worker(self) -> None:
        self.task(
            "own-private",
            status="accepted",
            worker_session="worker",
            directory=self.worker,
        )
        self.task("other-team-task", coordinator="other-team")
        self.task("other-project-task", project=self.other)
        for view in DESKTOP_VIEWS:
            with self.subTest(view=view):
                result = self.query(view)
                self.assertEqual(set(result), {"project", "counts", "rows", "total"})
                self.assertEqual(result["project"], self.project)
                self.assertEqual(
                    result["counts"], {"running": 0, "waiting": 0, "closed": 1}
                )
                self.assertEqual(
                    result, self.query(view, session="worker", origin=self.worker)
                )
                serialized = json.dumps(result)
                self.assertNotIn("other-team-task", serialized)
                self.assertNotIn("other-project-task", serialized)
                self.assertNotIn("private brief", serialized)
        self.assertEqual(self.query("resources")["rows"][0]["id"], "own-private")

    def test_rejects_mismatched_unknown_and_unbound_sessions(self) -> None:
        self.task("bound", worker_session="worker", directory=self.worker)
        self.task("other", project=self.other, coordinator="other-owner")
        for session, origin in (
            ("worker", self.project),
            ("worker", self.other),
            ("owner", self.worker),
            ("owner", self.other),
            ("other-owner", self.project),
            ("unknown", self.project),
        ):
            with (
                self.subTest(session=session, origin=origin),
                self.assertRaises(Forbidden),
            ):
                self.query(session=session, origin=origin)
        for view in ("projects", "invalid", ""):
            with self.subTest(view=view), self.assertRaises(Invalid):
                self.query(view=view)
        for origin in ("relative", self.project + "\0"):
            with self.subTest(origin=origin), self.assertRaises(Invalid):
                self.query(origin=origin)

    def test_discloses_bounded_details_for_scoped_tasks(self) -> None:
        self.task("elsewhere", project=self.other)
        self.task("selected", parent="elsewhere")
        for number in range(ROW_LIMIT):
            self.task(f"task-{number}")
        listing = self.query()
        self.assertEqual(listing["total"], ROW_LIMIT + 1)
        self.assertEqual(len(listing["rows"]), ROW_LIMIT)
        self.assertNotIn("selected", {row["id"] for row in listing["rows"]})
        self.assertNotIn("elsewhere", {row["id"] for row in listing["rows"]})
        for row in listing["rows"]:
            self.assertEqual(row["report"], "r" * TASK_DETAIL_LIMIT)
            self.assertEqual(row["error"], "e" * TASK_DETAIL_LIMIT)
        for task_id in ("elsewhere", "selected"):
            rows = {row["id"]: row for row in self.query(task=task_id)["rows"]}
            self.assertNotIn("elsewhere", rows)
            for row in rows.values():
                if row["id"] == "selected":
                    self.assertIsNone(row["parent_id"])
                    self.assertEqual(row["report"], "r" * TASK_DETAIL_LIMIT)
                    self.assertEqual(row["error"], "e" * TASK_DETAIL_LIMIT)
                else:
                    self.assertIsNone(row["report"])
                    self.assertIsNone(row["error"])

    def test_http_route_requires_agent_authentication(self) -> None:
        self.task("task")
        with (
            patch.object(
                coordd, "STATE", SimpleNamespace(store=self.store, token="test-token")
            ),
            patch.object(coordd, "log"),
            coordd.http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), coordd.Handler
            ) as server,
        ):
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            connection = http.client.HTTPConnection(*server.server_address, timeout=5)
            try:
                for headers, session, status in (
                    ({}, "owner", 401),
                    ({"Authorization": "Bearer test-token"}, "unknown", 403),
                    ({"Authorization": "Bearer test-token"}, "owner", 200),
                ):
                    body = (
                        json.dumps(
                            {
                                "origin": self.project,
                                "session": session,
                                "view": "tasks",
                            }
                        )
                        if headers
                        else None
                    )
                    connection.request(
                        "POST",
                        "/opencode/desktop",
                        body,
                        {"Connection": "close", **headers},
                    )
                    response = connection.getresponse()
                    self.assertEqual(response.status, status)
                    response_body = response.read()
                    connection.close()
                    self.assertNotIn(b"test-token", response_body)
                    if status == 200:
                        self.assertEqual(
                            response.getheader("Cache-Control"), "no-store"
                        )
                        self.assertEqual(
                            json.loads(response_body)["rows"][0]["id"], "task"
                        )
            finally:
                connection.close()
                server.shutdown()
                thread.join(5)


class DesktopWorktreeTest(WorkflowFixture):
    def test_real_worker_checkout_maps_to_its_coordinator_team(self) -> None:
        task = self.create("desktop-worker", worktree=True)
        self.start(task, "worker")
        foreign = self.create(
            "foreign-team", session="other-coordinator", worktree=True
        )
        origin = task["directory"]
        self.assertNotEqual(origin, canonical(self.repo))
        self.assertTrue(Path(origin).is_dir())
        for view in ("tasks", "team", "graph", "resources"):
            with self.subTest(view=view):
                coordinator = self.flow.desktop(
                    {"view": view, "origin": str(self.repo), "session": "coordinator"}
                )
                worker = self.flow.desktop(
                    {"view": view, "origin": origin, "session": "worker"}
                )
                self.assertEqual(worker, coordinator)
                self.assertEqual(worker["project"], canonical(self.repo))
                self.assertEqual(
                    worker["counts"], {"running": 1, "waiting": 0, "closed": 0}
                )
                self.assertEqual([row["id"] for row in worker["rows"]], [task["id"]])
                self.assertNotIn(foreign["id"], json.dumps(worker))
        with self.assertRaises(Forbidden):
            self.flow.desktop(
                {"view": "team", "origin": str(self.repo), "session": "worker"}
            )
