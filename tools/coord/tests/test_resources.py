import json
import os
import subprocess
import sys
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from opencode_role_e2e import port, request, wait_for
from test_workflow import WorkflowFixture

import resource_gc
import resources
from core import Conflict, Forbidden, Invalid, Store
from workflow import Workflow


class ResourceTest(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.root = self.flow.worktrees.parent
        self.config = self.root / "resources.json"
        self.owner = dict(
            origin=str(self.repo), session="coordinator", agent="coord-coordinator"
        )
        self.configure()

    def configure(self, **overrides):
        self.config.write_text(
            json.dumps(
                {
                    "disk_floor_gib": 0,
                    "artifact_floor_gib": 0,
                    "task_disk_gib": 0,
                    "cleanup_grace_seconds": 0,
                    **overrides,
                }
            ),
            encoding="utf-8",
        )

    def decide(self, task, action):
        return self.flow.decide(
            dict(id=task["id"], revision=1, session="coordinator", action=action)
        )

    def restart(self):
        self.flow = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)

    # AGENT:MOCK host storage measurements. Git worktrees and the database are real.
    @staticmethod
    def measure(free, *, monitored=None):
        def usage(path):
            same = monitored is not None and os.path.normcase(
                os.path.abspath(path)
            ) == os.path.normcase(os.path.abspath(monitored))
            return SimpleNamespace(
                free=free if monitored is None or same else 200 * resources.GIB
            )

        return patch("resources.shutil.disk_usage", side_effect=usage)

    def test_disk_pressure_blocks_git_creation_and_survives_restart(self):
        self.configure(disk_floor_gib=60, task_disk_gib=12)
        first = self.create("first", worktree=True)
        second = self.create("second", worktree=True)
        with self.measure(59 * resources.GIB):
            snapshot = self.flow.dispatch(str(self.repo))
            self.assertEqual(snapshot["resource_block"]["reason"], "disk_space")
            self.assertIsNone(snapshot["task"])
            self.assertFalse(Path(first["directory"]).exists())
            with self.assertRaisesRegex(Conflict, "disk_space"):
                self.flow.workspaces.create(
                    dict(
                        **self.owner,
                        key="space",
                        name="Space",
                        directory=str(self.repo),
                    )
                )
            with self.flow.transaction() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM coord_workspaces WHERE name = 'Space'"
                    ).fetchone()
                )
        with self.measure(80 * resources.GIB):
            self.start(first, "one")
            self.restart()
            status = self.flow.handle("schedule", dict(**self.owner, action="status"))
            self.assertEqual(status["waiting"][0]["blocked_by"], "disk_space")
            self.assertEqual(status["recommended_executors"], 0)
            self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
            self.assertFalse(Path(second["directory"]).exists())
            self.report(first, "one")
            self.decide(first, "accept")
            self.start(second, "two")

    def test_parallel_dispatches_share_reservations_across_projects(self):
        self.configure(disk_floor_gib=60, task_disk_gib=12)
        another = self.root / "another"
        self.git(self.root, "clone", str(self.repo), str(another))
        self.create("first", worktree=True)
        self.create(
            "second", origin=str(another), directory=str(another), worktree=True
        )
        with (
            self.measure(80 * resources.GIB),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            dispatched = list(
                pool.map(self.flow.dispatch, (str(self.repo), str(another)))
            )
        self.assertEqual(sum(row["task"] is not None for row in dispatched), 1)
        self.assertEqual(
            [row["resource_block"]["reason"] for row in dispatched if not row["task"]],
            ["disk_space"],
        )

    def test_disk_pressure_checks_repository_volume(self):
        self.configure(disk_floor_gib=60, task_disk_gib=12)
        task = self.create("repository-volume", worktree=True)
        git_dir = Path(self.repo) / ".git"
        with self.measure(59 * resources.GIB, monitored=git_dir):
            blocked = self.flow.dispatch(str(self.repo))
        self.assertEqual(blocked["resource_block"]["reason"], "disk_space")
        self.assertEqual(
            os.path.normcase(blocked["resource_block"]["path"]),
            os.path.normcase(str(git_dir)),
        )
        self.assertFalse(Path(task["directory"]).exists())

    def test_resource_check_rejects_wrong_agent(self):
        with self.assertRaises(Forbidden):
            self.flow.check_resources({**self.owner, "agent": "coord-builder"})

    def test_checks_protected_volume_and_ram(self):
        protected = self.root / "docker"
        protected.mkdir()
        self.configure(
            disk_floor_gib=60, ram_floor_mib=4096, protected_paths=[str(protected)]
        )
        second = self.create("check", worktree=True)
        with self.measure(30 * resources.GIB, monitored=protected):
            reply = self.flow.check_resources(self.owner)
            self.assertEqual(reply["path"], str(protected))
            self.assertEqual(reply["reason"], "disk_space")
        # AGENT:MOCK available physical memory raised to normal for the second probe.
        with (
            self.measure(200 * resources.GIB),
            patch("resources.available_ram", return_value=0),
        ):
            self.assertEqual(
                self.flow.dispatch(str(self.repo))["resource_block"]["reason"],
                "memory_pressure",
            )
        with (
            self.measure(200 * resources.GIB),
            patch("resources.available_ram", return_value=5 * resources.GIB),
        ):
            reply = self.flow.dispatch(str(self.repo))
            self.assertEqual(reply["task"]["id"], second["id"])
        if sys.platform in {"win32", "linux"}:
            self.assertGreater(resources.available_ram(), 0)  # Actual host probe.

    def artifacts(self, key, *, directory=None):
        task = self.create(key, worktree=True)
        allocation = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(allocation["id"], task["id"])
        path = Path(allocation["artifact_directory"])
        path.mkdir(exist_ok=True)
        (path / "build.out").write_text("reproducible", encoding="utf-8")
        self.start(task, f"worker-{key}")
        if directory is not None:
            self.assertEqual(path.parent, directory)
        return task, path

    def test_gc_preserves_open_tasks_and_unknown_changes(self):
        task, path = self.artifacts("live")
        worktree = Path(task["directory"])
        (worktree / "keep-me").write_text("valuable", encoding="utf-8")
        resource_gc.sweep(self.flow)
        self.assertTrue(path.exists())
        self.report(task, "worker-live")
        resource_gc.sweep(self.flow)
        self.assertTrue(path.exists())
        self.decide(task, "accept")
        self.restart()
        resource_gc.sweep(self.flow)
        self.assertFalse(path.exists())
        self.assertEqual((worktree / "keep-me").read_text(encoding="utf-8"), "valuable")
        status = self.flow.check_resources(self.owner)
        self.assertEqual(
            {row["kind"]: row["outcome"] for row in status["cleanup"]},
            {"task": "blocked", "artifacts": "removed"},
        )

    def test_gc_removes_safe_worktree_and_retries_locked_artifacts(self):
        task, path = self.artifacts("finish")
        self.report(task, "worker-finish")
        self.decide(task, "accept")
        # AGENT:MOCK first cleanup gets a Windows sharing violation.
        with patch(
            "resource_gc.remove_artifacts", side_effect=PermissionError("file in use")
        ):
            resource_gc.sweep(self.flow)
        self.assertTrue(path.exists())
        self.assertFalse(Path(task["directory"]).exists())
        self.configure(artifact_root=str(self.root / "new-output"))
        self.restart()
        with self.flow.transaction() as db:
            db.execute("UPDATE coord_resource_cleanup SET attempted_at = 1")
        resource_gc.sweep(self.flow)
        self.assertFalse(path.exists())
        self.assertTrue(
            all(
                row["outcome"] == "removed"
                for row in self.flow.check_resources(self.owner)["cleanup"]
            )
        )

    def test_named_workspace_requires_opt_in_and_respects_reservations(self):
        workspace = self.flow.workspaces.create(
            dict(
                **self.owner,
                key="space",
                name="Space",
                directory=str(self.repo),
            )
        )
        with self.flow.transaction() as db:
            db.execute("UPDATE coord_workspaces SET created_at='2000-01-01T00:00:00Z'")
        resource_gc.sweep(self.flow)
        self.assertTrue(Path(workspace["directory"]).exists())
        self.configure(idle_workspace_seconds=1)
        task = self.create("reserved", workspace_id=workspace["id"])
        resource_gc.sweep(self.flow)
        self.assertTrue(Path(workspace["directory"]).exists())
        self.decide(task, "cancel")
        with self.flow.transaction() as db:
            db.execute("UPDATE coord_resource_cleanup SET attempted_at = 1")
            db.execute(
                "UPDATE coord_workflow_activity SET created_at='2000-01-01T00:00:00Z'"
            )
        resource_gc.sweep(self.flow)
        self.assertFalse(Path(workspace["directory"]).exists())

    def test_gc_rejects_tampered_artifact_path(self):
        task, path = self.artifacts("tampered")
        victim_root = self.root / "other-root"
        victim = victim_root / task["id"]
        victim.mkdir(parents=True)
        (victim / "keep.txt").write_text("keep", encoding="utf-8")
        with self.flow.transaction() as db:
            db.execute(
                "UPDATE coord_resource_artifacts SET directory = ? WHERE task_id = ?",
                (str(victim), task["id"]),
            )
        self.report(task, "worker-tampered")
        self.decide(task, "accept")
        resource_gc.sweep(self.flow)
        self.assertTrue((victim / "keep.txt").exists())
        outcomes = {
            row["kind"]: row["outcome"]
            for row in self.flow.check_resources(self.owner)["cleanup"]
        }
        self.assertEqual(outcomes["artifacts"], "blocked")

    def test_gc_honors_cleanup_grace_period(self):
        self.configure(cleanup_grace_seconds=3600)
        task, path = self.artifacts("grace")
        self.report(task, "worker-grace")
        self.decide(task, "accept")
        resource_gc.sweep(self.flow)
        self.assertTrue(path.exists())
        self.assertFalse(
            any(
                row["kind"] == "artifacts"
                for row in self.flow.check_resources(self.owner)["cleanup"]
            )
        )

    def test_invalid_configuration_prevents_launch(self):
        task = self.create("first", worktree=True)
        self.configure(disk_floor_gib=-1)
        with self.assertRaisesRegex(Invalid, "disk_floor_gib"):
            self.flow.dispatch(str(self.repo))
        self.assertFalse(Path(task["directory"]).exists())

    def test_artifact_root_cannot_be_a_link(self):
        target = self.root / "unmanaged"
        target.mkdir()
        sentinel = target / "keep"
        sentinel.touch()
        linked = self.root / "linked"
        try:
            linked.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks are unavailable: {exc}")
        self.configure(artifact_root=str(linked))
        self.create("outside")
        with self.assertRaisesRegex(Conflict, "contains a link"):
            self.flow.dispatch(str(self.repo))
        self.assertEqual(list(target.iterdir()), [sentinel])

    @contextmanager
    def daemon(self):
        state = self.root / "runtime"
        state.mkdir(exist_ok=True)
        startup = state / "runtime.json"
        startup.unlink(missing_ok=True)
        listener = port()
        daemon = Path(__file__).resolve().parents[1] / "coordd.py"
        env = dict(
            os.environ,
            COORD_RUNTIME_DIR=str(state),
            COORD_DB=str(self.flow.store.db_path),
        )
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(daemon),
                "--foreground",
                "--port",
                str(listener),
            ],
            cwd=self.root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        endpoint = f"http://127.0.0.1:{listener}"

        def healthy():
            if process.poll() is not None:
                self.fail(f"Isolated daemon exited with {process.returncode}")
            try:
                request(endpoint + "/health", "")
                return startup.is_file()
            except urllib.error.URLError:
                return False

        try:
            wait_for(healthy, "resource daemon readiness", 40)
            authorization = (
                "Bearer " + json.loads(startup.read_text(encoding="utf-8"))["token"]
            )
            yield lambda operation, **data: request(
                f"{endpoint}/opencode/{operation}",
                authorization,
                {"origin": str(self.repo), **data},
            )
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=20)

    def test_isolated_http_daemon_resumes_and_cleans_after_restart(self):
        state = self.root / "runtime"
        state.mkdir()
        self.config = state / "resources.json"
        self.configure(disk_floor_gib=2**31 - 1, auto_cleanup=False)
        owner = dict(session="coordinator", agent="coord-coordinator")
        with self.daemon() as api:
            task = api(
                "create",
                **owner,
                key="http",
                role="coord-builder",
                directory=str(self.repo),
                title="HTTP task",
                description="Verify storage",
                acceptance="Recover",
                worktree=True,
            )
            self.assertEqual(api("dispatch")["resource_block"]["reason"], "disk_space")
            self.assertFalse(Path(task["directory"]).exists())
            self.configure(auto_cleanup=False)
            assigned = api("dispatch")["task"]
            path = Path(assigned["artifact_directory"])
            api("bind", id=task["id"], session="http-worker", revision=1)
            self.assertEqual(api("dispatch")["task"]["id"], task["id"])
            api("started", id=task["id"], revision=1)
            preflight = api(
                "resource-check",
                origin=task["directory"],
                session="http-worker",
                agent="coord-builder",
            )
            self.assertTrue(preflight["enabled"])
            self.assertIsNone(preflight["reason"])
            self.assertTrue(preflight["disks"])
            (path / "build.out").write_text("reproducible", encoding="utf-8")
            api(
                "report",
                id=task["id"],
                session="http-worker",
                agent="coord-builder",
                revision=1,
                kind="result",
                text="Checked",
            )
            api("decide", id=task["id"], **owner, revision=1, action="accept")
        self.assertTrue(path.exists())
        self.assertTrue(Path(task["directory"]).exists())
        self.configure()
        with self.daemon() as api:

            def cleanup_done():
                results = api("resource-check", **owner)["cleanup"]
                outcomes = {row["kind"]: row["outcome"] for row in results}
                return outcomes == {"task": "removed", "artifacts": "removed"}

            wait_for(
                cleanup_done,
                "automatic cleanup after a daemon restart",
                40,
            )
            self.assertFalse(path.exists())
            self.assertFalse(Path(task["directory"]).exists())
            results = api("resource-check", **owner)["cleanup"]
            self.assertEqual(
                next(
                    row["artifact_bytes"]
                    for row in results
                    if row["kind"] == "artifacts"
                ),
                len("reproducible"),
            )
