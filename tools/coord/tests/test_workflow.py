import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import Conflict, Forbidden, Store
from workflow import Workflow


class WorkflowTest(unittest.TestCase):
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
        return self.flow.create(
            dict(
                key=key,
                role=role,
                session=session,
                agent=agent,
                title="Test",
                description="Run task",
                acceptance="Return result",
                directory=str(self.repo),
                origin=str(self.repo),
                **fields,
            )
        )

    def start(self, task, session):
        self.assertEqual(self.flow.dispatch(str(self.repo))["task"]["id"], task["id"])
        self.flow.bound(task["id"], session)
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["session_id"], session
        )
        self.flow.started(task["id"])

    def report(self, task, session):
        return self.flow.report(
            dict(
                id=task["id"],
                session=session,
                agent=task["role"],
                kind="result",
                text="Checked",
            )
        )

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
                session="reviewer",
                action="revise",
                text="More evidence",
            )
        )
        self.assertEqual(self.report(child, "researcher")["session_id"], "researcher")
        self.flow.decide(dict(id=child["id"], session="reviewer", action="accept"))
        self.assertEqual(self.report(parent, "reviewer")["status"], "reported")

    def test_cleanup_refuses_unmerged_commits_then_cleans_safely(self):
        task = self.create("managed", worktree=True)
        self.start(task, "worker")
        path = Path(task["directory"])
        (path / "tracked").write_text("updated\n", encoding="utf-8")
        self.git(path, "commit", "-am", "work")
        self.report(task, "worker")
        self.flow.decide(dict(id=task["id"], session="coordinator", action="accept"))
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
