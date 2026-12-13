import json

from test_workflow import WorkflowFixture

from core import Conflict, Forbidden, Invalid, NotFound
from experience import DOMAIN, PREFIX


MODEL = {"provider_id": "test-provider", "id": "test-model"}


class ExperienceTest(WorkflowFixture):
    def operation(self, action, **data):
        return self.flow.handle(
            "experience",
            {
                "action": action,
                "session": "coordinator",
                "agent": "coord-coordinator",
                "origin": str(self.repo),
                **data,
            },
        )

    def decide(self, task, action="accept", **data):
        return self.flow.decide(
            {
                "id": task["id"],
                "revision": task["revision"],
                "session": "coordinator",
                "action": action,
                **data,
            }
        )

    def source(self):
        task = self.create("source", context="private context")
        self.start(task, "source-worker")
        self.report(task, "source-worker")
        return self.decide(task)

    def publish(self, task, text="Reuse an idempotency key."):
        return self.operation("save", task_id=task["id"], lesson=text)["lesson"]

    def acknowledge(self, task, session, ids, revision=None):
        return self.flow.handle(
            "started",
            {
                "id": task["id"],
                "revision": revision if revision is not None else task["revision"],
                "session": session,
                "experience_ids": ids,
            },
        )

    def sample(self, session, model=MODEL, cost=0, busy=1000, idle=1200):
        self.flow.handle(
            "budget-record",
            {
                "origin": str(self.repo),
                "session_id": session,
                "sampled_at": 2000,
                "input_tokens": 1,
                "output_tokens": 1,
                "reasoning_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "cost_usd": cost,
                "busy_at": busy,
                "idle_at": idle,
                "model": model,
            },
        )

    def trial(self, key, ids):
        return self.create(key, experience_ids=ids, worktree=True, model=MODEL)

    def comparison(self, with_task, without_task):
        return self.operation(
            "compare", with_task_id=with_task["id"], without_task_id=without_task["id"]
        )

    def test_explicit_publication_is_idempotent_and_visible_in_the_same_project(self):
        task = self.create("source", context="private context")
        with self.assertRaises(Conflict):
            self.publish(task)
        self.start(task, "source-worker")
        self.report(task, "source-worker")
        task = self.decide(task)
        with self.assertRaises(NotFound):
            self.operation("save", session="future", task_id=task["id"], lesson="Other")
        with self.assertRaises(Forbidden):
            self.operation(
                "save", session="source-worker", task_id=task["id"], lesson="Other"
            )
        with self.assertRaises(Invalid):
            self.publish(task, " ")
        self.assertEqual(self.operation("list")["lessons"], [])
        lesson = self.publish(task)
        self.assertEqual(self.publish(task, "  Reuse an idempotency key.  "), lesson)
        with self.assertRaises(Conflict):
            self.publish(task, "Different text")
        self.assertEqual(self.operation("list", session="future")["lessons"], [lesson])
        with self.assertRaises(Forbidden):
            self.create("worker-trial", session="source-worker", experience_ids=[])
        project = self.repo / "nested"
        project.mkdir()
        self.assertEqual(self.operation("list", origin=str(project))["lessons"], [])
        with self.flow.transaction() as db:
            row = db.execute(
                "SELECT domain, content, metadata FROM documents WHERE id = ?",
                (lesson["id"],),
            ).fetchone()
            self.assertEqual(row["domain"], DOMAIN)
            self.assertEqual(row["content"], lesson["lesson"])
            self.assertEqual(
                json.loads(row["metadata"])["project_root"], lesson["project_root"]
            )

    def test_foreign_document_collision_and_dangling_reference_are_rejected(self):
        task = self.source()
        lesson_id = PREFIX + task["id"]
        with self.flow.transaction() as db:
            db.execute(
                "INSERT INTO documents (id, domain, content) VALUES (?, ?, ?)",
                (lesson_id, "foreign", "Untouched"),
            )
        with self.assertRaises(Conflict):
            self.publish(task)
        with self.assertRaises(NotFound):
            self.trial("missing", [lesson_id])
        with self.flow.transaction() as db:
            self.assertEqual(
                db.execute(
                    "SELECT content FROM documents WHERE id = ?", (lesson_id,)
                ).fetchone()[0],
                "Untouched",
            )
            db.execute("DELETE FROM documents WHERE id = ?", (lesson_id,))
        self.publish(task)
        with self.assertRaises(Invalid):
            self.trial("duplicate", [lesson_id, lesson_id])
        project = self.repo / "nested"
        project.mkdir()
        with self.assertRaises(NotFound):
            self.create("foreign", origin=str(project), experience_ids=[lesson_id])
        trial = self.trial("valid", [lesson_id])
        with self.flow.transaction() as db:
            db.execute("DELETE FROM documents WHERE id = ?", (lesson_id,))
        self.assertEqual(self.operation("list")["lessons"], [])
        self.assertEqual(self.trial("valid", [lesson_id])["id"], trial["id"])
        self.assertEqual(
            json.loads(trial["brief"])["experience"],
            [{"id": lesson_id, "lesson": "Reuse an idempotency key."}],
        )
        with self.assertRaises(Conflict):
            self.trial("valid", [])
        with self.assertRaises(NotFound):
            self.trial("dangling", [lesson_id])

    def test_pair_uses_delivered_groups_and_compares_after_cleanup(self):
        lesson_id = self.publish(self.source())["id"]
        control = self.trial("control", [])
        treatment = self.trial("treatment", [lesson_id])
        self.start(control, "control-worker")
        self.start(treatment, "treatment-worker")
        self.acknowledge(control, "control-worker", [])
        with self.assertRaises(Forbidden):
            self.acknowledge(treatment, "control-worker", [lesson_id])
        with self.assertRaises(Invalid):
            self.acknowledge(treatment, "treatment-worker", [])
        self.acknowledge(treatment, "treatment-worker", [lesson_id], revision=2)
        self.assertIsNone(
            self.comparison(treatment, control)["with_experience"][
                "prompt_delivered_at"
            ]
        )
        self.acknowledge(treatment, "treatment-worker", [lesson_id])
        self.flow.failed(treatment["id"], "Interrupted")
        treatment = self.decide(treatment, "retry")
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["id"], treatment["id"]
        )
        self.acknowledge(treatment, "treatment-worker", [lesson_id])
        self.flow.checkpoint(
            {
                "id": treatment["id"],
                "session": "treatment-worker",
                "agent": treatment["role"],
                "key": "save-progress",
                "revision": treatment["revision"],
                "progress": "Read implementation",
                "next_step": "Finish the review",
            }
        )
        self.flow.request_handoff(
            {
                "id": treatment["id"],
                "session": "coordinator",
                "agent": "coord-coordinator",
                "revision": treatment["revision"],
            }
        )
        treatment = self.flow.stopped(
            {
                "id": treatment["id"],
                "session": "treatment-worker",
                "revision": treatment["revision"],
            }
        )
        self.start(treatment, "replacement-worker")
        self.acknowledge(treatment, "replacement-worker", [lesson_id])
        self.report(control, "control-worker")
        control = self.decide(control, "revise", text="Address an uncovered case")
        self.report(control, "control-worker")
        self.decide(control)
        self.report(treatment, "replacement-worker")
        self.decide(treatment)
        self.sample("control-worker", cost=0.25, idle=1500)
        self.sample("treatment-worker", cost=0, idle=1000)
        self.sample("replacement-worker", cost=0, idle=1200)
        result = self.comparison(treatment, control)
        self.assertTrue(result["comparable"], result["differences"])
        self.assertEqual(
            result["delta_with_minus_without"],
            {"rework_count": -1, "active_ms": -300, "cost_usd": -0.25},
        )
        self.assertEqual(result["with_experience"]["cost_usd"], 0)
        self.assertEqual(result["with_experience"]["retry_count"], 1)
        self.assertEqual(result["with_experience"]["replacement_sessions"], 1)
        for task in (treatment, control):
            self.flow.cleanup(task["id"], "coordinator")
        self.assertEqual(
            self.comparison(treatment, control)["delta_with_minus_without"],
            result["delta_with_minus_without"],
        )

    def test_missing_measurements_and_different_models_are_reported(self):
        lesson_id = self.publish(self.source())["id"]
        control = self.trial("control", [])
        treatment = self.trial("treatment", [lesson_id])
        for task, worker, ids in ((control, "c", []), (treatment, "t", [lesson_id])):
            self.start(task, worker)
            self.acknowledge(task, worker, ids)
            self.report(task, worker)
            self.decide(task)
        self.sample("c", busy=None, idle=None)
        result = self.comparison(treatment, control)
        self.assertIsNone(result["with_experience"]["cost_usd"])
        self.assertIsNone(result["without_experience"]["active_ms"])
        self.assertEqual(result["without_experience"]["cost_usd"], 0)
        self.sample("t", model={**MODEL, "id": "different"}, idle=None)
        result = self.comparison(treatment, control)
        self.assertFalse(result["comparable"])
        self.assertIn({"field": "observed_models"}, result["differences"])
        self.assertIsNone(result["with_experience"]["active_ms"])
        self.assertIsNone(result["delta_with_minus_without"]["cost_usd"])
