from test_workflow import WorkflowFixture
from core import Conflict, Forbidden, Store
from workflow import Workflow


class HandoffTest(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.task = self.create("original")
        self.start(self.task, "worker")
        self.owner = dict(
            id=self.task["id"],
            session="coordinator",
            revision=1,
            agent="coord-coordinator",
        )
        self.worker = dict(
            id=self.task["id"], session="worker", revision=1, agent=self.task["role"]
        )

    def request(self):
        self.flow.handle(
            "checkpoint",
            dict(**self.worker, progress="Read", next_step="Test", key="saved"),
        )
        self.flow.handle("handoff", self.owner)

    def test_restart_between_request_and_stop(self):
        self.request()
        self.flow = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)
        self.assertEqual(self.flow.handle("handoff", self.owner)["status"], "stopping")
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.flow.session_ended("worker", deleted=False)
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.flow.stopped(dict(self.worker, session="someone-else"))
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.flow.stopped(self.worker)
        self.flow = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)
        replacement = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(replacement["session_generation"], 2)
        self.assertEqual(replacement["revision"], 2)
        self.assertEqual(replacement["checkpoint"]["next_step"], "Test")
        self.assertEqual(replacement["directory"], self.task["directory"])
        self.assertIsNone(replacement["session_id"])
        self.flow.bound(self.task["id"], "new", 2)
        self.assertIsNone(self.flow.session_ended("worker", deleted=True)["task"])
        with self.assertRaises(Forbidden):
            self.report(self.task, "worker")

    def test_deleted_while_stopping_is_confirmed_once(self):
        self.request()
        self.flow.session_ended("worker", deleted=True)
        with self.assertRaises(Conflict):
            self.flow.stopped(self.worker)
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["session_generation"], 2
        )

    def test_owner_checkpoint_and_cancellation(self):
        with self.assertRaises(Forbidden):
            self.flow.handle("handoff", dict(self.owner, session="another"))
        with self.assertRaises(Conflict):
            self.flow.handle("handoff", self.owner)
        self.request()
        self.flow.decide(dict(self.owner, action="cancel"))
        self.assertEqual(self.flow.stopped(self.worker)["status"], "cancelled")
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
