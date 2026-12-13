from concurrent.futures import ThreadPoolExecutor

from test_workflow import WorkflowFixture
from core import Conflict, Forbidden, Invalid, Store
from workflow import Workflow


CRITERIA = [
    {"id": "test", "kind": "test", "description": "Relevant tests pass"},
    {"id": "aislop", "kind": "aislop", "description": "Aislop scan passes"},
]
CHECKS = [
    {"criterion_id": "test", "status": "pass", "details": "3 tests passed"},
    {"criterion_id": "aislop", "status": "pass", "details": "Scan score: 100"},
]


class AcceptanceTest(WorkflowFixture):
    def submit(self, task, session, **fields):
        return self.flow.report(
            {
                "id": task["id"],
                "revision": task["revision"],
                "session": session,
                "agent": task["role"],
                "kind": "result",
                "text": "Result",
                **fields,
            }
        )

    def decide(self, task, action="accept", **fields):
        return self.flow.decide(
            {
                "id": task["id"],
                "revision": task["revision"],
                "session": "coordinator",
                "action": action,
                **fields,
            }
        )

    def start_review(self, task, suffix):
        review_task = self.create(
            f"review-{suffix}",
            role="coord-reviewer",
            worktree=True,
            base=task["branch"],
        )
        self.assertNotEqual(review_task["directory"], task["directory"])
        self.start(review_task, f"reviewer-{suffix}")
        return review_task

    @staticmethod
    def review(task, status="pass"):
        return {
            "task_id": task["id"],
            "revision": task["revision"],
            "status": status,
            "details": "Inspected the result and verification evidence",
        }

    def test_legacy_task_and_validation(self):
        with self.assertRaises(Invalid):
            self.create(
                "invalid-limit", acceptance_checks=CRITERIA, max_acceptance_returns=True
            )
        with self.assertRaises(Invalid):
            self.create("duplicate-criteria", acceptance_checks=CRITERIA + CRITERIA)
        task = self.create("legacy", require_independent_review=False)
        self.start(task, "worker")
        with self.assertRaises(Invalid):
            self.submit(task, "worker", checks=CHECKS)
        self.assertNotIn("acceptance_verification", self.submit(task, "worker"))
        self.assertEqual(self.decide(task)["status"], "accepted")

    def test_automatic_return_uses_one_attempt_for_concurrent_reports(self):
        task = self.create("work", acceptance_checks=CRITERIA)
        self.start(task, "worker")

        def duplicate(_):
            try:
                return self.submit(task, "worker", key="same", checks=CHECKS[:1])
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(duplicate, range(2)))
        (returned,) = [result for result in results if result]
        self.assertEqual((returned["status"], returned["revision"]), ("running", 2))
        self.assertEqual(returned["acceptance_verification"]["automatic_returns"], 1)

        self.flow = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)
        with self.assertRaises(Conflict):
            self.submit(task, "worker", key="new", checks=CHECKS)
        with self.assertRaises(Conflict):
            self.submit(returned, "worker", key="same", checks=CHECKS)
        failed = {**CHECKS[1], "status": "fail"}
        escalated = self.submit(
            returned, "worker", key="second", checks=[CHECKS[0], failed]
        )
        self.assertEqual(escalated["status"], "reported")
        self.assertEqual(
            escalated["acceptance_submission"]["issues"], ["Failed: aislop"]
        )
        self.assertTrue(escalated["acceptance_submission"]["escalated"])
        notices = self.flow.handle("notifications", {"origin": str(self.repo)})[
            "notifications"
        ]
        self.assertTrue(
            any("Эскалация координатору" in notice["text"] for notice in notices)
        )
        with self.assertRaises(Conflict):
            self.decide(escalated)
        revised = self.decide(escalated, "revise", text="Address the scan findings")
        self.assertEqual(revised["revision"], 3)
        self.assertNotIn("acceptance_submission", revised)
        ready = self.submit(revised, "worker", checks=CHECKS)
        self.assertEqual(ready["acceptance_submission"]["source"], "agent_reported")
        self.assertEqual(self.submit(revised, "worker", checks=CHECKS[::-1]), ready)
        with self.assertRaises(Conflict):
            self.submit(revised, "worker", checks=CHECKS[:1])
        self.assertEqual(self.decide(ready)["status"], "accepted")

    def test_independent_review_requires_accepted_passing_current_revision(self):
        task = self.create(
            "work", require_independent_review=True, acceptance_checks=CRITERIA
        )
        self.start(task, "worker")
        with self.assertRaises(Forbidden):
            self.submit(task, "worker", checks=CHECKS, review=self.review(task))
        task = self.submit(task, "worker", checks=CHECKS)
        with self.assertRaises(Conflict):
            self.decide(task)
        old_review = self.start_review(task, "old")
        review_report = self.submit(
            old_review, "reviewer-old", review=self.review(task)
        )
        self.assertEqual(
            review_report["acceptance_submission"]["source"], "agent_reported"
        )
        with self.assertRaises(Conflict):
            self.decide(task, review_task_id=old_review["id"])
        self.decide(review_report)

        task = self.decide(task, "revise", text="Update the result")
        task = self.submit(task, "worker", checks=CHECKS)
        with self.assertRaises(Conflict):
            self.decide(task, review_task_id=old_review["id"])
        negative = self.start_review(task, "negative")
        self.submit(
            negative, "reviewer-negative", review=self.review(task, status="fail")
        )
        self.decide(negative)
        with self.assertRaises(Conflict):
            self.decide(task, review_task_id=negative["id"])

        current = self.start_review(task, "current")
        with self.assertRaises(Conflict):
            self.submit(
                current, "reviewer-current", review={**self.review(task), "revision": 1}
            )
        with self.assertRaises(Forbidden):
            self.submit(current, "reviewer-current", review=self.review(current))
        self.submit(current, "reviewer-current", review=self.review(task))
        self.decide(current)
        accepted = self.decide(task, review_task_id=current["id"])
        self.assertEqual(accepted["status"], "accepted")
        self.assertEqual(
            accepted["acceptance_submission"]["review_task_id"], current["id"]
        )
        self.assertEqual(self.decide(task, review_task_id=current["id"]), accepted)
        with self.assertRaises(Conflict):
            self.decide(task, review_task_id=negative["id"])
