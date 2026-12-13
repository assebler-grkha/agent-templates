from concurrent.futures import ThreadPoolExecutor
from itertools import count
from typing import ClassVar

from test_workflow import WorkflowFixture

from core import Conflict, Forbidden, Invalid, Store
from decisions import active_decisions
from workflow import Workflow


class DecisionTest(WorkflowFixture):
    calls: ClassVar[count] = count()

    def request(
        self, flow: Workflow | None = None, **fields: object
    ) -> dict[str, object]:
        data = {
            "action": "record",
            "origin": str(self.repo),
            "session": "coordinator",
            "agent": "coord-coordinator",
            "key": f"call-{next(self.calls)}",
            "decision_key": "Storage.Engine",
            "decision": "Use SQLite for project decisions.",
            "reason": "The daemon already owns a local store.",
            "components": ["Storage", "Workflow"],
            **fields,
        }
        if data["action"] == "list" and "decision_key" not in fields:
            del data["decision_key"]
        return (flow or self.flow).handle("decision", data)

    def test_records_and_exposes_a_project_decision_to_future_sessions(self) -> None:
        result = self.request()
        decision = result["decision"]
        self.assertEqual(result["status"], "recorded")
        self.assertEqual(decision["decision_key"], "storage.engine")
        self.assertEqual(decision["components"], ["storage", "workflow"])
        self.assertRegex(decision["created_at"], r"^\d{4}-\d{2}-\d{2}T.*Z$")
        duplicate = self.request(components=["WORKFLOW", " storage "])
        self.assertEqual(duplicate, {"status": "unchanged", "decision": decision})
        history = self.request(action="list", session="future", origin=f"{self.repo}/.")
        self.assertEqual(history, {"decisions": [decision], "next_offset": None})

    def test_replays_request_and_rejects_changes_to_its_content(self) -> None:
        created = self.request(key="duplicate-call")
        self.assertEqual(
            self.request(key="duplicate-call")["decision"], created["decision"]
        )
        with self.assertRaises(Conflict):
            self.request(key="duplicate-call", reason="Changed.")

        old = created["decision"]["id"]
        replaced = self.request(
            key="replace-call",
            decision="Use different storage.",
            replaces=[old],
            reviewed_conflicts=[old],
            review_note="Supersede the old storage choice.",
        )["decision"]
        replay = self.request(key="duplicate-call")
        self.assertEqual(replay["status"], "unchanged")
        self.assertEqual(replay["decision"]["superseded_by"], replaced["id"])
        self.assertEqual(
            self.request(
                key="replace-call",
                decision="Use different storage.",
                replaces=[old],
                reviewed_conflicts=[old],
                review_note="Supersede the old storage choice.",
            ),
            {"status": "unchanged", "decision": replaced},
        )

    def test_conflict_requires_explicit_review_and_same_key_requires_replacement(
        self,
    ) -> None:
        old = self.request()["decision"]
        old_id = old["id"]
        proposal = {"decision": "Use an external database.", "components": ["daemon"]}
        pending = self.request(**proposal)
        self.assertEqual(
            pending,
            {
                "status": "review_required",
                "candidates": [
                    {
                        "id": old_id,
                        "decision_key": "storage.engine",
                        "same_key": True,
                        "shared_components": [],
                    }
                ],
            },
        )
        reviewed = {"reviewed_conflicts": [old_id], "review_note": "Switch storage."}
        self.assertEqual(self.request(**proposal, **reviewed), pending)
        self.assertEqual(self.request(**proposal, replaces=[old_id]), pending)
        self.assertEqual(self.request(action="list")["decisions"], [old])

        recorded = self.request(**proposal, **reviewed, replaces=[old_id])["decision"]
        self.assertEqual(recorded["replaces"], [old_id])
        self.assertEqual(recorded["reviewed_conflicts"], [old_id])
        self.assertEqual(recorded["review_note"], "Switch storage.")
        history = self.request(action="list", history=True)["decisions"]
        self.assertEqual(history, [recorded, {**old, "superseded_by": recorded["id"]}])
        self.assertEqual(self.request(action="list")["decisions"], [recorded])

    def test_distinct_keys_can_coexist_after_reviewing_component_overlap(self) -> None:
        old_id = self.request()["decision"]["id"]
        proposal = {"decision_key": "workflow.audit", "components": ["WORKFLOW"]}
        pending = self.request(**proposal)
        self.assertEqual(
            pending["candidates"],
            [
                {
                    "id": old_id,
                    "decision_key": "storage.engine",
                    "same_key": False,
                    "shared_components": ["workflow"],
                }
            ],
        )
        recorded = self.request(
            **proposal, reviewed_conflicts=[old_id], review_note="Independent concerns."
        )
        self.assertEqual(recorded["status"], "recorded")
        self.assertEqual(len(self.request(action="list")["decisions"]), 2)

    def test_stale_review_reports_the_current_candidates(self) -> None:
        first_id = self.request()["decision"]["id"]
        proposal = {"decision_key": "scaling", "components": ["Storage"]}
        self.assertEqual(self.request(**proposal)["status"], "review_required")
        second_id = self.request(
            decision_key="storage.cache",
            components=["storage"],
            reviewed_conflicts=[first_id],
            review_note="Cache and engine are compatible.",
        )["decision"]["id"]
        actual = self.request(
            **proposal,
            reviewed_conflicts=[first_id],
            review_note="Reviewed the engine.",
        )
        self.assertEqual(actual["status"], "review_required")
        self.assertEqual(
            {candidate["id"] for candidate in actual["candidates"]},
            {first_id, second_id},
        )
        self.assertEqual(len(self.request(action="list")["decisions"]), 2)

    def test_cross_project_replacement_is_rejected(self) -> None:
        old_id = self.request()["decision"]["id"]
        other_repo = self.repo.parent / "other-project"
        other_repo.mkdir()
        self.git(other_repo, "init", "-b", "main")
        (other_repo / "tracked").write_text("base", encoding="utf-8")
        self.git(other_repo, "add", "tracked")
        self.git(other_repo, "commit", "-m", "initial")
        other = {"origin": str(other_repo)}
        with self.assertRaises(Conflict):
            self.request(
                **other,
                replaces=[old_id],
                reviewed_conflicts=[old_id],
                review_note="Tentative.",
                key="other-project-call",
            )
        recorded = self.request(**other)["decision"]
        self.assertNotEqual(recorded["id"], old_id)
        self.assertEqual(self.request(action="list", **other)["decisions"], [recorded])

    def test_current_and_detached_workers_cannot_record_decisions(self) -> None:
        task = self.create("worker-task")
        self.start(task, "worker")
        with self.assertRaises(Forbidden):
            self.request(agent=task["role"], session="worker")
        with self.assertRaises(Forbidden):
            self.request(session="worker")

        with self.flow.transaction() as db:
            self.flow.detach_session(db, self.flow.task(db, task["id"]))
        with self.assertRaises(Forbidden):
            self.request(session="worker")
        self.assertEqual(self.request(action="list")["decisions"], [])

    def test_input_is_bounded_and_context_prefers_relevant_active_decisions(
        self,
    ) -> None:
        invalid = [
            {"decision_key": "  "},
            {"reason": "a" * 2049},
            {"components": []},
            {"components": ["A", " a "]},
            {"components": ["invalid\0label"]},
            {"replaces": ["unknown"] * 101},
            {"reviewed_conflicts": ["unexplained"]},
            {"review_note": "With no reviewed IDs."},
        ]
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(Invalid):
                self.request(**fields)
        intended = self.request()["decision"]
        self.request(decision_key="interface.theme", components=["theme"])
        with self.flow.store._conn() as db:
            selected = active_decisions(db, str(self.repo), terms={"Storage"}, limit=1)
        self.assertEqual(selected, [intended])

    def test_concurrent_replacements_cannot_both_win(self) -> None:
        old_id = self.request()["decision"]["id"]
        peer = Workflow(Store(self.flow.store.db_path), self.flow.worktrees)

        def replace(flow: Workflow, value: str) -> str:
            try:
                result = self.request(
                    flow,
                    decision=value,
                    replaces=[old_id],
                    reviewed_conflicts=[old_id],
                    review_note="Approved replacement.",
                )
                return str(result["status"])
            except Conflict:
                return "conflict"

        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(replace, self.flow, "Replacement one")
            second = pool.submit(replace, peer, "Replacement two")
        self.assertCountEqual(
            [first.result(), second.result()], ["recorded", "conflict"]
        )
        self.assertEqual(len(self.request(action="list", history=True)["decisions"]), 2)
        self.assertEqual(len(self.request(action="list")["decisions"]), 1)
