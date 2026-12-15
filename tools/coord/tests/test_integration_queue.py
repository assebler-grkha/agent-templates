from pathlib import Path

from test_workflow import WorkflowFixture
from core import Conflict, Forbidden
from workflow import Workflow


class IntegrationTest(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.owner = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        self.git(self.repo, "config", "user.name", "Coord test")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        self.workspace = self.flow.handle(
            "workspace-create",
            dict(**self.owner, key="stage", directory=str(self.repo), name="Staging"),
        )

    def branch(self, key, filename):
        task = self.create(key, worktree=True)
        self.start(task, key)
        directory = Path(task["directory"])
        (directory / filename).write_text(key, encoding="utf-8")
        self.git(directory, "add", filename)
        self.git(directory, "commit", "-m", key)
        self.report(task, key)
        self.flow.decide(
            dict(id=task["id"], session="coordinator", revision=1, action="accept")
        )
        return task["id"]

    def step(self, action, previous=None, **options):
        payload = dict(
            self.owner, action=action, workspace_id=self.workspace["id"], **options
        )
        if previous:
            payload.update(head=previous["head"], position=previous["position"])
        return self.flow.handle("integration", payload)

    def test_order_and_checks_survive_restart(self):
        first = self.branch("first", "a.txt")
        second = self.branch("second", "b.txt")
        base = self.git(self.repo, "rev-parse", "HEAD")
        plan = self.step("plan", task_ids=[first, second])
        target = Path(plan["directory"])
        with self.assertRaises(Conflict):
            self.create("collision", directory=str(target))
        merged = self.step("merge", plan)
        self.assertTrue((target / "a.txt").is_file())
        self.assertFalse((target / "b.txt").exists())
        self.assertEqual(
            self.step("fail", merged, details="tests failed")["state"], "failed"
        )
        self.flow = Workflow(self.flow.store, self.flow.worktrees)
        self.assertEqual(self.step("status")["state"], "failed")
        with self.assertRaises(Conflict):
            self.step("merge", merged)
        with self.assertRaises(Conflict):
            self.flow.handle(
                "workspace-remove", dict(self.owner, id=self.workspace["id"])
            )
        ready = self.step("pass", merged, details="rerun succeeded")
        with self.assertRaises(Conflict):
            self.step("merge", plan)
        next_check = self.step("merge", ready)
        self.assertTrue((target / "b.txt").is_file())
        self.assertEqual(
            self.step("pass", next_check, details="suite passed")["state"], "complete"
        )
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), base)
        with self.assertRaises(Conflict):
            self.flow.handle(
                "workspace-remove", dict(self.owner, id=self.workspace["id"])
            )
        self.git(self.repo, "merge", "--ff-only", self.workspace["branch"])
        self.flow.handle("workspace-remove", dict(self.owner, id=self.workspace["id"]))
        self.assertFalse(target.exists())

    def test_conflict_retains_workspace(self):
        one = self.branch("one", "tracked")
        two = self.branch("two", "tracked")
        plan = self.step("plan", task_ids=[one, two])
        ready = self.step("pass", self.step("merge", plan), details="tests succeeded")
        blocked = self.step("merge", ready)
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn(
            "UU tracked", self.git(blocked["directory"], "status", "--porcelain")
        )
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")
        with self.assertRaises(Conflict):
            self.step("pass", blocked, details="cannot accept")

    def test_rejects_unaccepted_task(self):
        task = self.create("queued", worktree=True)
        with self.assertRaises(Forbidden):
            self.step("plan", task_ids=[task["id"]])
