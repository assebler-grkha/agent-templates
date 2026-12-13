import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_workflow
from core import Conflict, Forbidden, Invalid
from workflow import Workflow


class CheckpointTest(unittest.TestCase):
    setUp = test_workflow.WorkflowTest.setUp
    git = staticmethod(test_workflow.WorkflowTest.git)
    create = test_workflow.WorkflowTest.create
    start = test_workflow.WorkflowTest.start
    report = test_workflow.WorkflowTest.report

    def save(self, task, session="worker", key="point", **fields):
        return self.flow.handle(
            "checkpoint",
            {
                "id": task["id"],
                "revision": task["revision"],
                "session": session,
                "agent": task["role"],
                "key": key,
                "progress": "Updated tracked file",
                "next_step": "Run the checks",
                **fields,
            },
        )["checkpoint"]

    def decide(self, task, action, session="coordinator", **fields):
        return self.flow.decide(
            dict(
                id=task["id"],
                revision=task["revision"],
                session=session,
                action=action,
                **fields,
            )
        )

    def listed(self, session, task):
        return next(
            (
                row
                for row in self.flow.handle("list", {"session": session})["tasks"]
                if row["id"] == task["id"]
            ),
            None,
        )

    def test_only_running_assignee_can_save_and_point_is_scoped(self):
        task = self.create("parent", role="coord-reviewer")
        self.start(task, "parent-worker")
        child = self.create(
            "child",
            role="coord-researcher",
            session="parent-worker",
            agent=task["role"],
        )
        self.start(child, "worker")
        with self.assertRaises(Forbidden):
            self.save(child, session="stranger")
        with self.assertRaises(Forbidden):
            self.save(child, agent="coord-builder")
        with self.assertRaises(Conflict):
            self.save(child, revision=2)
        with self.assertRaises(Invalid):
            self.save(child, next_step="  ")

        point = self.save(child)
        for session in ("parent-worker", "coordinator", "worker"):
            self.assertEqual(self.listed(session, child)["checkpoint"], point)
        self.assertIsNone(self.listed("stranger", child))
        self.report(child, "worker")
        with self.assertRaises(Conflict):
            self.save(child, key="after-report")

    def test_duplicate_request_keeps_original_point_without_reordering(self):
        task = self.create("duplicate")
        self.start(task, "worker")
        first = self.save(task)
        second = self.save(task, key="later", progress="More changes")
        self.assertEqual(self.save(task), first)
        with self.assertRaises(Conflict):
            self.save(task, progress="Different changes")
        self.assertEqual(self.listed("coordinator", task)["checkpoint"], second)

    def test_turn_failure_reuses_session_and_retries_with_same_point(self):
        task = self.create("turn")
        self.start(task, "worker")
        point = self.save(task)
        self.flow.session_ended("worker", deleted=False)
        retry = self.decide(task, "retry")
        dispatch = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(retry["revision"], 2)
        self.assertEqual(dispatch["session_id"], "worker")
        self.assertEqual(dispatch["checkpoint"], point)
        self.assertEqual(dispatch["session_generation"], 1)
        with self.assertRaises(Conflict):
            self.save(task)
        self.flow.started(task["id"], 1)
        self.flow.failed(task["id"], "Old prompt failed", 1)
        self.assertEqual(self.flow.dispatch(str(self.repo))["task"]["revision"], 2)
        self.flow.session_ended("worker", deleted=False)
        self.decide(retry, "retry")
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["checkpoint"], point
        )

    def test_deleted_session_reuses_worktree_and_transfers_child_tasks(self):
        task = self.create("deleted", worktree=True)
        self.start(task, "worker")
        running = self.listed("worker", task)
        root = Path(running["directory"])
        (root / "tracked").write_text("dirty", encoding="utf-8")
        (root / "untracked").write_text("keep", encoding="utf-8")
        child = self.create(
            "child", role="coord-reviewer", session="worker", agent=running["role"]
        )
        self.start(child, "child-worker")
        self.report(child, "child-worker")
        point = self.save(task)
        deleted = self.flow.session_ended("worker", deleted=True)["task"]
        self.assertEqual(deleted["status"], "failed")
        self.assertIsNone(deleted["session_id"])
        self.assertIsNone(self.flow.session_ended("worker", deleted=True)["task"])
        self.flow = Workflow(self.flow.store, self.flow.worktrees)
        with self.assertRaises(Conflict):
            self.create("collision", directory=str(root))

        retry = self.decide(task, "retry")
        dispatch = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(dispatch["session_generation"], 2)
        self.assertEqual(dispatch["directory"], str(root))
        self.assertEqual(dispatch["branch"], running["branch"])
        self.assertEqual(dispatch["checkpoint"], point)
        self.assertIsNone(dispatch["session_id"])
        with self.assertRaises(Conflict):
            self.flow.bound(task["id"], "old-bind", task["revision"])
        self.flow.bound(task["id"], "new-worker", retry["revision"])
        self.assertEqual(self.listed("new-worker", child)["requester"], "new-worker")
        self.assertIsNone(self.listed("worker", child))
        recipients = {
            notice["recipient"]
            for notice in self.flow.handle("notifications", {"origin": str(self.repo)})[
                "notifications"
            ]
            if notice["task_id"] == child["id"]
        }
        self.assertEqual(recipients, {"coordinator", "new-worker"})
        self.assertEqual(
            self.decide(child, "accept", "new-worker")["status"], "accepted"
        )
        self.assertEqual((root / "tracked").read_text(encoding="utf-8"), "dirty")
        self.assertEqual((root / "untracked").read_text(encoding="utf-8"), "keep")

    def test_revise_keeps_old_point_in_list_and_retries_revision_instructions(self):
        task = self.create("revise")
        self.start(task, "worker")
        point = self.save(task)
        self.report(task, "worker")
        revised = self.decide(task, "revise", text="Add another case")
        self.flow.session_ended("worker", deleted=True)
        self.decide(revised, "retry")
        dispatch = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(dispatch["revision"], 3)
        self.assertEqual(dispatch["revision_text"], "Add another case")
        self.assertIsNone(dispatch.get("checkpoint"))
        self.assertEqual(self.listed("coordinator", task)["checkpoint"], point)

    def test_cancelling_a_deleted_session_releases_checkout(self):
        task = self.create("cancel")
        self.start(task, "worker")
        self.save(task)
        self.flow.session_ended("worker", deleted=True)
        self.assertEqual(self.decide(task, "cancel")["status"], "cancelled")
        self.assertEqual(self.create("replacement")["status"], "queued")

    def test_ambiguous_initial_create_reuses_the_first_session_generation(self):
        task = self.create("ambiguous")
        first = self.flow.dispatch(str(self.repo))["task"]
        self.flow.failed(task["id"], "Creation response lost", task["revision"])
        self.decide(task, "retry")
        retry = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(retry["session_generation"], first["session_generation"])
        self.assertEqual(retry["revision"], 2)
