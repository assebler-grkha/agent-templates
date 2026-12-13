from test_workflow import WorkflowFixture

import scheduling
from core import Conflict, Forbidden, Invalid, NotFound, Store
from worktrees import canonical
from workflow import Workflow


class SchedulingTest(WorkflowFixture):
    def schedule(self, action="status", **fields):
        data = {
            "action": action,
            "session": "coordinator",
            "agent": "coord-coordinator",
            "origin": str(self.repo),
            **fields,
        }
        return self.flow.handle("schedule", data)

    def reader(self, key, **fields):
        return self.create(key, role=fields.pop("role", "coord-researcher"), **fields)

    def decide(self, task, action, **fields):
        return self.flow.decide(
            dict(
                id=task["id"],
                revision=task["revision"],
                session="coordinator",
                action=action,
                **fields,
            )
        )

    def dispatched(self):
        return self.flow.dispatch(str(self.repo))["task"]

    def test_limit_counts_reserved_launch_and_handoff_until_session_stops(self):
        self.schedule("configure", max_parallel=1)
        first = self.reader("first")
        second = self.reader("second")
        self.assertEqual(self.dispatched()["id"], first["id"])
        self.assertEqual(self.schedule()["occupied_slots"], 1)
        self.flow.bound(first["id"], "one")
        self.assertEqual(self.dispatched()["id"], first["id"])
        self.flow.started(first["id"], first["revision"])
        self.assertIsNone(self.dispatched())
        self.flow.checkpoint(
            dict(
                id=first["id"],
                revision=first["revision"],
                session="one",
                key="checkpoint-one",
                agent=first["role"],
                progress="Done",
                next_step="Continue",
            )
        )
        self.flow.request_handoff(
            dict(
                id=first["id"],
                revision=first["revision"],
                session="coordinator",
                agent="coord-coordinator",
            )
        )
        self.assertIsNone(self.dispatched())
        self.schedule("pause")
        self.flow.stopped(
            dict(id=first["id"], revision=first["revision"], session="one")
        )
        self.assertIsNone(self.dispatched())
        waiting = self.schedule("resume")
        self.assertEqual(waiting["recommended_executors"], 1)
        self.schedule("prioritize", task_id=second["id"], priority=2)
        self.start(second, "two")
        self.report(second, "two")
        replacement = self.dispatched()
        self.assertEqual(replacement["id"], first["id"])
        self.assertEqual(replacement["revision"], first["revision"] + 1)
        self.assertEqual(replacement["checkpoint"]["progress"], "Done")

    def test_pause_keeps_checkout_reserved_and_in_flight_session_can_finish_launch(
        self,
    ):
        task = self.create("reserved")
        self.schedule("pause", task_id=task["id"])
        self.assertEqual(self.schedule()["waiting"][0]["blocked_by"], "task_paused")
        self.assertIsNone(self.dispatched())
        with self.assertRaises(Conflict):
            self.create("same-checkout")
        self.flow = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)
        self.assertIsNone(self.dispatched())
        self.schedule("resume", task_id=task["id"])
        self.assertEqual(self.dispatched()["id"], task["id"])
        self.schedule("pause")
        self.flow.bound(task["id"], "one")
        self.assertEqual(self.dispatched()["id"], task["id"])
        self.flow.started(task["id"], task["revision"])
        self.report(task, "one")
        self.decide(task, "accept")
        self.create("same-checkout")
        self.assertIsNone(self.dispatched())

    def test_dependencies_and_priorities_age_without_starvation(self):
        blocker = self.reader("prerequisite")
        blocked = self.reader("blocked", depends_on=[blocker["id"]])
        self.schedule("prioritize", task_id=blocked["id"], priority=10)
        self.start(blocker, "prerequisite")
        self.assertIsNone(self.dispatched())
        self.report(blocker, "prerequisite")
        self.decide(blocker, "accept")
        self.start(blocked, "unblocked")
        self.report(blocked, "unblocked")
        older = self.reader("older")
        self.schedule("configure", max_parallel=1)
        self.schedule("prioritize", task_id=older["id"], priority=-10)
        for index in range(4):
            key = f"urgent-{index}"
            urgent = self.reader(key)
            self.schedule("prioritize", task_id=urgent["id"], priority=10)
            self.start(urgent, key)
            self.report(urgent, key)
        urgent = self.reader("another")
        self.schedule("prioritize", task_id=urgent["id"], priority=10)
        self.start(older, "older")

    def test_depth_and_full_parent_slots_are_explained(self):
        self.schedule("configure", max_parallel=1, max_depth=1)
        parent = self.reader("parent")
        self.start(parent, "parent")
        fields = dict(role="coord-reviewer", session="parent", agent=parent["role"])
        with self.assertRaisesRegex(Conflict, "depth 2"):
            self.reader("child", **fields)
        self.schedule("configure", max_depth=2)
        child = self.reader("child", **fields)
        self.assertIsNone(self.dispatched())
        status = self.schedule()
        self.assertEqual(status["waiting"][0]["blocked_by"], "max_parallel")
        self.assertEqual(status["parents_holding_slots"], [parent["id"]])
        self.assertEqual(status["recommended_executors"], 0)
        self.schedule("configure", max_depth=1)
        self.assertEqual(self.schedule()["waiting"][0]["blocked_by"], "max_depth")
        self.schedule("configure", max_parallel=2, max_depth=None)
        self.start(child, "child")

    def test_retry_and_revision_wait_for_a_slot(self):
        self.schedule("configure", max_parallel=1)
        first = self.reader("first")
        other = self.reader("other")
        self.start(first, "one")
        self.flow.failed(first["id"], "failed", first["revision"])
        self.start(other, "two")
        retry = self.decide(first, "retry")
        self.assertEqual(retry["status"], "start")
        self.assertIsNone(self.dispatched())
        self.report(other, "two")
        with self.flow.transaction() as db:
            self.assertIsNone(
                scheduling.next_task(db, canonical(str(self.repo)), ("coordinator",))
            )
        self.assertEqual(self.dispatched()["id"], first["id"])
        self.flow.started(first["id"], retry["revision"])
        self.schedule("configure", max_parallel=2)
        child = self.reader(
            "child", role="coord-reviewer", session="one", agent=first["role"]
        )
        self.start(child, "child")
        self.report(child, "child")
        self.decide(child, "accept")
        self.report(retry, "one")
        self.schedule("pause")
        revision = self.decide(retry, "revise", text="Check again")
        self.assertEqual(revision["status"], "start")
        notices = self.flow.handle("notifications", {"origin": str(self.repo)})[
            "notifications"
        ]
        self.assertNotIn("one", [notice["recipient"] for notice in notices])
        self.assertIsNone(self.dispatched())
        self.schedule("resume")
        with self.flow.transaction() as db:
            self.assertIsNone(
                scheduling.next_task(db, canonical(str(self.repo)), ("coordinator",))
            )
        status = self.dispatched()
        self.assertEqual(status["revision"], revision["revision"])
        self.assertEqual(status["revision_text"], "Check again")
        notices = self.flow.handle("notifications", {"origin": str(self.repo)})[
            "notifications"
        ]
        self.assertIn("one", [notice["recipient"] for notice in notices])

    def test_coordinator_scope_validation_and_unconfigured_fifo(self):
        first = self.reader("first")
        second = self.reader("second", session="other")
        self.assertEqual(self.schedule()["recommended_executors"], 1)
        with self.assertRaises(Invalid):
            self.schedule("configure", max_parallel=True)
        with self.assertRaises(Forbidden):
            self.schedule("pause", agent="coord-builder")
        with self.assertRaises(NotFound):
            self.schedule("pause", task_id=second["id"])
        self.schedule("pause")
        self.start(second, "two")
        self.assertIsNone(self.dispatched())
        self.schedule("resume")
        self.reader("third")
        self.start(first, "one")

    def test_same_coordinator_has_independent_origins_and_blocked_scope_is_skipped(
        self,
    ):
        elsewhere = self.repo / "elsewhere"
        elsewhere.mkdir()
        local = self.reader("local")
        remote = self.reader("remote", origin=str(elsewhere))
        external = self.reader("external", session="other")
        self.schedule("configure", max_parallel=1)
        with self.flow.transaction() as db:
            self.assertEqual(
                scheduling.next_task(db, canonical(str(self.repo)), ("coordinator",))[
                    "id"
                ],
                external["id"],
            )
        self.assertEqual(self.dispatched()["id"], local["id"])
        self.schedule("pause")
        self.assertIsNone(self.schedule(origin=str(elsewhere))["available_slots"])
        self.assertEqual(
            self.schedule(origin=str(elsewhere))["recommended_executors"], 1
        )
        self.assertEqual(self.flow.dispatch(str(elsewhere))["task"]["id"], remote["id"])
