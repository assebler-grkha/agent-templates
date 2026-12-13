import unittest

import test_workflow
from core import Conflict, Forbidden, Invalid, NotFound


class DependenciesTest(unittest.TestCase):
    setUp = test_workflow.WorkflowTest.setUp
    git = staticmethod(test_workflow.WorkflowTest.git)
    create = test_workflow.WorkflowTest.create
    start = test_workflow.WorkflowTest.start
    report = test_workflow.WorkflowTest.report

    def decide(self, task, action):
        return self.flow.decide(
            dict(id=task["id"], session="coordinator", revision=1, action=action)
        )

    def listed(self, task):
        return next(
            row
            for row in self.flow.handle("list", {"session": "coordinator"})["tasks"]
            if row["id"] == task["id"]
        )

    def test_waits_until_every_prerequisite_is_accepted(self):
        first = self.create("first", worktree=True)
        second = self.create("second", worktree=True)
        dependency_ids = [first["id"], second["id"]]
        dependent = self.create("dependent", worktree=True, depends_on=dependency_ids)
        self.assertEqual(dependent["depends_on"], dependency_ids)
        self.assertEqual(self.create("dependent")["depends_on"], dependency_ids)
        self.assertEqual(self.listed(first)["depends_on"], [])
        self.assertEqual(
            self.listed(dependent)["blockers"],
            [{"id": task_id, "status": "queued"} for task_id in dependency_ids],
        )

        self.start(first, "one")
        self.report(first, "one")
        self.start(second, "two")
        self.report(second, "two")
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])

        self.decide(first, "accept")
        self.assertEqual(
            self.listed(dependent)["blockers"],
            [{"id": second["id"], "status": "reported"}],
        )
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.decide(second, "accept")
        self.assertEqual(self.listed(dependent)["blockers"], [])
        self.start(dependent, "three")

    def test_cancelled_prerequisite_blocks_only_related_tasks(self):
        first = self.create("cancelled", worktree=True)
        dependent = self.create("waiting", worktree=True, depends_on=[first["id"]])
        independent = self.create("ready", worktree=True)
        self.decide(first, "cancel")
        self.start(independent, "independent")
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.assertEqual(
            self.listed(dependent)["blockers"],
            [{"id": first["id"], "status": "cancelled"}],
        )
        self.assertEqual(self.decide(dependent, "cancel")["status"], "cancelled")
        self.assertEqual(self.listed(dependent)["blockers"], [])

    def test_validates_dependency_shape_owner_and_git_repository(self):
        first = self.create("first", worktree=True)
        for value in (None, first["id"], [None], [""], [first["id"], first["id"]]):
            with self.subTest(value=value), self.assertRaises(Invalid):
                self.create("invalid", worktree=True, depends_on=value)
        with self.assertRaises(NotFound):
            self.create("missing", worktree=True, depends_on=["absent"])
        with self.assertRaises(Forbidden):
            self.create(
                "foreign-owner",
                session="other",
                worktree=True,
                depends_on=[first["id"]],
            )
        other_repo = self.repo.parent / "other"
        other_repo.mkdir()
        self.git(other_repo, "init", "-b", "main")
        with self.assertRaises(Forbidden):
            self.create(
                "foreign-repo", directory=str(other_repo), depends_on=[first["id"]]
            )

    def test_accepts_dependency_from_another_worktree_in_the_same_repository(self):
        first = self.create("first", worktree=True)
        self.start(first, "one")
        self.report(first, "one")
        self.decide(first, "accept")
        dependent = self.create(
            "local",
            directory=first["directory"],
            depends_on=[first["id"]],
        )
        self.assertEqual(dependent["blockers"], [])
        self.start(dependent, "two")

    def test_preserves_checkout_reservations_before_and_after_waiting(self):
        on_checkout = self.create("on-checkout")
        with self.assertRaisesRegex(Conflict, on_checkout["id"]):
            self.create("same-checkout", depends_on=[on_checkout["id"]])
        self.decide(on_checkout, "cancel")

        first = self.create("first", worktree=True)
        dependent = self.create("dependent", depends_on=[first["id"]])
        with self.assertRaisesRegex(Conflict, dependent["id"]):
            self.create("would-overlap", depends_on=[first["id"]])
        self.decide(dependent, "cancel")
        self.assertEqual(self.create("would-overlap")["status"], "queued")

    def test_rejects_direct_and_indirect_waits_for_own_ancestor(self):
        parent = self.create("parent", worktree=True)
        self.start(parent, "parent-worker")
        child = self.create(
            "child",
            session="parent-worker",
            role="coord-tester",
            agent=parent["role"],
            worktree=True,
        )
        self.start(child, "child-worker")
        sibling = self.create("sibling", worktree=True, depends_on=[parent["id"]])
        for dependency in (child, parent, sibling):
            with (
                self.subTest(dependency=dependency["id"]),
                self.assertRaisesRegex(Conflict, "wait for each other"),
            ):
                self.create(
                    "grandchild",
                    session="child-worker",
                    role="coord-reviewer",
                    agent=child["role"],
                    worktree=True,
                    depends_on=[dependency["id"]],
                )
        self.assertEqual(
            len(self.flow.handle("list", {"session": "coordinator"})["tasks"]), 3
        )

    def test_recovery_keeps_connected_tasks_in_the_same_coordinator(self):
        actor = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        workspace = self.flow.handle(
            "workspace-create",
            dict(**actor, key="space", name="Space", directory=str(self.repo)),
        )
        first = self.create("first", workspace_id=workspace["id"])
        self.create(
            "cross-origin",
            worktree=True,
            origin=str(self.repo.parent),
            depends_on=[first["id"]],
        )
        with self.assertRaisesRegex(Conflict, "split dependent tasks"):
            self.flow.handle(
                "workspace-recover",
                dict(actor, session="replacement", owner_session="coordinator"),
            )
        self.assertEqual(self.listed(first)["coordinator"], "coordinator")
