import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Conflict, Forbidden, Invalid, Store
from workflow import Workflow


class WorkflowFixture(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        workspace = Path(root.name)
        self.repo = workspace / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "tracked").write_text("base\n", encoding="utf-8")
        self.git(self.repo, "add", "tracked")
        self.git(self.repo, "commit", "-m", "initial")
        self.flow = Workflow(Store(workspace / "coord.sqlite"), workspace / "worktrees")

    @staticmethod
    def git(directory, *args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(directory),
                "-c",
                "user.name=Coord test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

    def create(
        self,
        key,
        role="coord-builder",
        session="coordinator",
        agent="coord-coordinator",
        **fields,
    ):
        if "workspace_id" not in fields:
            fields.setdefault("directory", str(self.repo))
        fields.setdefault("origin", str(self.repo))
        return self.flow.create(
            dict(
                key=key,
                role=role,
                session=session,
                agent=agent,
                title="Test",
                description="Run task",
                acceptance="Return result",
                **fields,
            )
        )

    def start(self, task, session):
        self.assertEqual(self.flow.dispatch(str(self.repo))["task"]["id"], task["id"])
        self.flow.bound(task["id"], session)
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["session_id"], session
        )
        self.flow.started(task["id"], task["revision"])

    def report(self, task, session, agent=None):
        return self.flow.report(
            dict(
                id=task["id"],
                revision=task["revision"],
                session=session,
                agent=agent or task["role"],
                kind="result",
                text="Checked",
            )
        )


class WorkflowTest(WorkflowFixture):
    def test_dependencies_survive_peer_message_and_checkpoint_retry(self):
        first = self.create("first", role="coord-researcher")
        second = self.create("second", role="coord-reviewer")
        final = self.create(
            "final", role="coord-reviewer", depends_on=[first["id"], second["id"]]
        )
        self.start(first, "one")
        self.start(second, "two")
        origin = str(self.repo)
        sender = dict(origin=origin, session="one", agent=first["role"])
        message = dict(**sender, to=second["id"], key="ask", text="Check the API")
        self.flow.handle("send", message)
        self.flow.handle("send", message)
        inbox = self.flow.handle(
            "inbox", dict(origin=origin, session="two", agent=second["role"])
        )
        self.assertEqual([row["text"] for row in inbox["messages"]], ["Check the API"])
        self.flow.handle(
            "checkpoint",
            dict(
                **sender,
                id=first["id"],
                key="save",
                revision=1,
                progress="Read API",
                next_step="Verify schema",
            ),
        )
        self.flow.session_ended("one", deleted=False)
        # Reopen the store as the daemon would after a restart.
        self.flow = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)
        tasks = self.flow.handle("list", {"session": "coordinator"})["tasks"]
        rows = {task["id"]: task for task in tasks}
        self.assertEqual(rows[first["id"]]["checkpoint"]["progress"], "Read API")
        self.assertEqual(len(rows[final["id"]]["blockers"]), 2)
        with self.assertRaises(Conflict):
            self.create("writer")

        def decide(task, action):
            return self.flow.decide(
                dict(
                    id=task["id"],
                    revision=task["revision"],
                    session="coordinator",
                    action=action,
                    text="Check edge cases",
                )
            )

        resumed = decide(first, "retry")
        dispatch = self.flow.dispatch(origin)["task"]
        self.assertEqual(dispatch["session_id"], "one")
        self.assertEqual(dispatch["checkpoint"]["next_step"], "Verify schema")
        self.flow.started(resumed["id"], resumed["revision"])
        self.report(resumed, "one")
        decide(resumed, "accept")
        self.report(second, "two")
        self.assertIsNone(self.flow.dispatch(origin)["task"])
        revision = decide(second, "revise")
        self.assertIsNone(self.flow.dispatch(origin)["task"])
        self.report(revision, "two")
        decide(revision, "accept")
        self.start(final, "three")
        self.assertIsNone(self.flow.dispatch(origin)["task"])
        self.report(final, "three")
        decide(final, "accept")
        self.assertEqual(self.create("writer")["status"], "queued")

    def test_activity_filters_projects_and_limits_reports_to_the_selected_task(self):
        task = self.create("report", role="coord-researcher")
        self.start(task, "worker")
        self.report(task, "worker")
        running = self.create("running", role="coord-researcher")
        self.start(running, "other-worker")
        other = self.create(
            "queue", role="coord-reviewer", origin=str(self.repo.parent)
        )
        all_projects = self.flow.activity(None, task["id"])
        self.assertEqual(
            all_projects["counts"], {"running": 1, "waiting": 2, "closed": 0}
        )
        self.assertEqual(all_projects["tasks"][0]["id"], running["id"])
        self.assertEqual(all_projects["detail"]["report"], "Checked")
        for row in all_projects["tasks"]:
            self.assertNotIn("brief", row)
            self.assertNotIn("report", row)
        filtered = self.flow.activity(str(self.repo.parent), task["id"])
        self.assertEqual([row["id"] for row in filtered["tasks"]], [other["id"]])
        self.assertEqual(
            filtered["detail"], {"id": other["id"], "report": None, "error": None}
        )

    def test_task_model_and_variant_survive_replay(self):
        model = {"provider_id": "test-provider", "id": "test-model", "variant": "high"}
        first = self.create("model", model=model)
        self.assertEqual(json.loads(first["brief"])["model"], model)
        self.assertEqual(self.create("model", model=model)["id"], first["id"])
        with self.assertRaises(Conflict):
            self.create("model", model={**model, "variant": "low"})
        for bad in [
            {"id": "test-model"},
            {**model, "variant": " "},
            {**model, "extra": 1},
        ]:
            with self.assertRaises(Invalid):
                self.create("invalid", model=bad)

    def test_create_reserves_git_checkout_and_is_idempotent(self):
        task = self.create("first")
        self.assertEqual(self.create("first")["id"], task["id"])
        with self.assertRaises(Conflict):
            self.create("reader", role="coord-reviewer")
        with self.assertRaises(Forbidden):
            self.create(
                "unassigned", session="unrelated", agent="coord-builder", worktree=True
            )
        isolated = self.create("isolated", worktree=True)
        self.assertNotEqual(isolated["directory"], task["directory"])
        self.start(task, "first-worker")
        self.start(isolated, "isolated-worker")
        self.assertEqual(
            self.git(isolated["directory"], "symbolic-ref", "HEAD"), isolated["branch"]
        )

    def test_assigned_task_authorizes_report_and_delegation_by_session(self):
        parent = self.create("bound-parent", role="coord-reviewer")
        self.start(parent, "worker")
        child = self.create(
            "bound-child", role="coord-researcher", session="worker", agent="build"
        )
        self.start(child, "child-worker")
        with self.assertRaises(Forbidden):
            self.report(child, "unassigned", agent="build")
        with self.assertRaises(Forbidden):
            self.create("unbound", session="lost", agent="build", worktree=True)
        self.assertEqual(
            self.report(child, "child-worker", agent="build")["status"], "reported"
        )
        self.flow.decide(
            dict(id=child["id"], revision=1, session="worker", action="accept")
        )
        self.assertEqual(
            self.report(parent, "worker", agent="build")["status"], "reported"
        )

    def test_nested_report_delivery_and_revision(self):
        parent = self.create("parent", role="coord-reviewer")
        self.start(parent, "reviewer")
        child = self.create(
            "child", role="coord-researcher", session="reviewer", agent="coord-reviewer"
        )
        self.start(child, "researcher")
        with self.assertRaises(Conflict):
            self.report(parent, "reviewer")
        self.report(child, "researcher")
        self.report(child, "researcher")
        notices = self.flow.handle("notifications", {"origin": str(self.repo)})[
            "notifications"
        ]
        self.assertEqual(
            {notice["recipient"] for notice in notices}, {"reviewer", "coordinator"}
        )
        self.assertEqual(len(notices), 2)
        self.flow.decide(
            dict(
                id=child["id"],
                revision=1,
                session="reviewer",
                action="revise",
                text="More evidence",
            )
        )
        with self.assertRaises(Conflict):
            self.report(child, "researcher")
        child = {**child, "revision": 2}
        self.assertEqual(self.report(child, "researcher")["session_id"], "researcher")
        with self.assertRaises(Conflict):
            self.flow.decide(
                dict(id=child["id"], revision=1, session="reviewer", action="accept")
            )
        self.flow.decide(
            dict(id=child["id"], revision=2, session="reviewer", action="accept")
        )
        self.assertEqual(self.report(parent, "reviewer")["status"], "reported")

    def test_cleanup_refuses_unmerged_commits_then_cleans_safely(self):
        task = self.create("managed", worktree=True)
        self.start(task, "worker")
        path = Path(task["directory"])
        (path / "tracked").write_text("updated\n", encoding="utf-8")
        self.git(path, "commit", "-am", "work")
        self.report(task, "worker")
        self.flow.decide(
            dict(id=task["id"], revision=1, session="coordinator", action="accept")
        )
        with self.assertRaises(Conflict):
            self.flow.cleanup(task["id"], "coordinator")
        self.git(self.repo, "merge", "--ff-only", task["branch"])
        (path / "keep-me").touch()
        with self.assertRaises(Conflict):
            self.flow.cleanup(task["id"], "coordinator")
        (path / "keep-me").unlink()
        self.assertFalse(self.flow.cleanup(task["id"], "coordinator")["managed"])
        self.assertFalse(path.exists())
        self.assertNotIn(
            task["branch"], self.git(self.repo, "for-each-ref", "--format=%(refname)")
        )

    def test_interrupted_creation_is_reconciled_without_spawning_again(self):
        task = self.create("interrupted")
        self.flow.dispatch(str(self.repo))
        recovered = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(recovered["status"], "creating")
        self.assertEqual(recovered["id"], task["id"])
        self.flow.bound(task["id"], "retained")
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["session_id"], "retained"
        )
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["session_id"], "retained"
        )

    def test_running_cancellation_waits_for_confirmed_stop(self):
        task = self.create("first")
        self.start(task, "worker")
        decision = dict(
            id=task["id"], revision=1, session="coordinator", action="cancel"
        )
        self.assertEqual(self.flow.decide(decision)["status"], "stopping")
        with self.assertRaises(Conflict):
            self.create("second")
        self.flow.stopped(dict(id=task["id"], revision=1, session="worker"))
        self.assertEqual(self.create("second")["status"], "queued")

    def test_deleted_session_releases_checkout(self):
        task = self.create("first")
        self.start(task, "worker")
        self.assertEqual(
            self.flow.session_ended("worker", deleted=True)["task"]["status"],
            "cancelled",
        )
        self.assertEqual(self.create("second")["status"], "queued")

    def test_workspace_is_reused_and_cannot_be_removed_while_reserved(self):
        actor = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        request = dict(**actor, key="open", directory=str(self.repo), name="Release")
        workspace = self.flow.handle("workspace-create", request)
        self.assertEqual(workspace["status"], "ready")
        self.assertEqual(
            self.git(workspace["directory"], "symbolic-ref", "HEAD"),
            workspace["branch"],
        )
        repeated = self.flow.handle(
            "workspace-create", {**request, "key": "again", "name": "release"}
        )
        self.assertEqual(repeated["id"], workspace["id"])
        task = self.create("first", workspace_id=workspace["id"])
        self.assertEqual(task["workspace_id"], workspace["id"])
        self.assertEqual(task["directory"], workspace["directory"])
        with self.assertRaises(Forbidden):
            self.create("foreign", session="other", directory=workspace["directory"])
        with self.assertRaises(Conflict):
            self.flow.handle("workspace-remove", {**actor, "id": workspace["id"]})
        inventory = self.flow.handle("workspace-list", actor)["workspaces"]
        self.assertEqual(inventory[0]["active_tasks"][0]["id"], task["id"])
        self.flow.decide(
            dict(id=task["id"], session="coordinator", revision=1, action="cancel")
        )
        next_task = self.create("second", directory=workspace["directory"])
        self.assertEqual(next_task["workspace_id"], workspace["id"])
        self.flow.decide(
            dict(id=next_task["id"], session="coordinator", revision=1, action="cancel")
        )
        (Path(workspace["directory"]) / "local.txt").touch()
        with self.assertRaises(Conflict):
            self.flow.handle("workspace-remove", {**actor, "id": workspace["id"]})
        (Path(workspace["directory"]) / "local.txt").unlink()
        removed = self.flow.handle("workspace-remove", {**actor, "id": workspace["id"]})
        self.assertEqual(removed["status"], "removed")
        self.assertEqual(self.flow.handle("workspace-list", actor)["workspaces"], [])
        self.assertFalse(Path(workspace["directory"]).exists())
        replay = self.flow.handle(
            "workspace-create", {**request, "key": "again", "name": "release"}
        )
        self.assertEqual((replay["id"], replay["status"]), (workspace["id"], "removed"))
        self.assertFalse(Path(workspace["directory"]).exists())

    def test_workspace_removal_uses_the_selected_base_branch(self):
        actor = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        self.git(self.repo, "branch", "release")
        workspace = self.flow.handle(
            "workspace-create",
            dict(
                **actor,
                key="release",
                directory=str(self.repo),
                name="Release",
                base="refs/heads/release",
            ),
        )
        self.git(
            workspace["directory"], "commit", "--allow-empty", "-m", "release work"
        )
        with self.assertRaises(Conflict):
            self.flow.handle("workspace-remove", {**actor, "id": workspace["id"]})
        self.git(self.repo, "branch", "-f", "release", workspace["branch"])
        self.flow.handle("workspace-remove", {**actor, "id": workspace["id"]})
        self.assertFalse(Path(workspace["directory"]).exists())
        self.assertNotIn(
            workspace["branch"],
            self.git(self.repo, "for-each-ref", "--format=%(refname)"),
        )

    def test_nested_checkout_cannot_bypass_workspace_ownership(self):
        actor = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        workspace = self.flow.handle(
            "workspace-create",
            dict(**actor, key="open", directory=str(self.repo), name="Release"),
        )
        nested = Path(workspace["directory"]) / "nested"
        nested.mkdir()
        self.git(nested, "init", "-b", "main")
        with self.assertRaises(Forbidden):
            self.create("foreign", session="other", directory=str(nested))
        with self.assertRaises(Conflict):
            self.create("nested", directory=str(nested))

    def test_workspace_recovery_transfers_tasks_and_undelivered_reports_in_its_project(
        self,
    ):
        actor = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        workspace = self.flow.handle(
            "workspace-create",
            dict(**actor, key="open", directory=str(self.repo), name="Release"),
        )
        task = self.create("work", workspace_id=workspace["id"])
        self.start(task, "worker")
        self.report(task, "worker")
        replacement = dict(
            session="replacement",
            agent=actor["agent"],
            origin=actor["origin"],
            owner_session=actor["session"],
        )
        other_dir = self.repo.parent
        self.assertEqual(
            self.flow.handle(
                "workspace-candidates", {**replacement, "origin": str(other_dir)}
            )["candidates"],
            [],
        )
        candidates = self.flow.handle("workspace-candidates", replacement)["candidates"]
        self.assertEqual(candidates[0]["id"], workspace["id"])
        result = self.flow.handle("workspace-recover", replacement)
        self.assertEqual(result, {"workspace_ids": [workspace["id"]], "task_count": 1})
        self.assertEqual(self.flow.handle("workspace-list", actor)["workspaces"], [])
        recovered = self.flow.handle("list", replacement)["tasks"][0]
        self.assertEqual(
            (recovered["coordinator"], recovered["requester"]),
            ("replacement", "replacement"),
        )
        notices = self.flow.handle("notifications", replacement)["notifications"]
        self.assertTrue(
            any(
                notice["recipient"] == "replacement" and notice["task_id"] == task["id"]
                for notice in notices
            )
        )
        self.flow.decide(
            dict(id=task["id"], session="replacement", revision=1, action="accept")
        )
        self.flow.handle("workspace-remove", {**replacement, "id": workspace["id"]})
        self.assertFalse(Path(workspace["directory"]).exists())

    def test_legacy_task_cleanup_protects_checkout_reused_by_another_task(self):
        task = self.create("legacy", worktree=True)
        self.start(task, "worker")
        self.report(task, "worker")
        self.flow.decide(
            dict(id=task["id"], session="coordinator", revision=1, action="accept")
        )
        self.create("next", directory=task["directory"])
        with self.assertRaises(Conflict):
            self.flow.cleanup(task["id"], "coordinator")
        self.assertTrue(Path(task["directory"]).exists())
