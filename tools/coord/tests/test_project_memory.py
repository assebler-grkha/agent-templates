import json

from test_workflow import WorkflowFixture

import dashboard


class ProjectMemoryTest(WorkflowFixture):
    def operation(self, name, **fields):
        return self.flow.handle(
            name,
            {
                "origin": str(self.repo),
                "agent": "coord-coordinator",
                "session": "coordinator",
                **fields,
            },
        )

    def decision(self, key, text, **fields):
        return self.operation(
            "decision",
            action="record",
            key=key,
            decision_key="storage",
            decision=text,
            reason="reliable storage",
            components=["sessions"],
            **fields,
        )

    def panel(self, view, project=None):
        return dashboard.activity(self.flow.store, view, str(project or self.repo))

    def test_project_decisions_are_current_in_worker_context_and_traceable_on_panel(
        self,
    ):
        old = self.decision("old", "Store JSON")["decision"]["id"]
        self.assertIn(
            str(self.repo).lower(),
            [x.lower() for x in self.panel("architecture")["projects"]],
        )
        self.assertEqual(self.panel("architecture")["counts"]["closed"], 0)
        self.assertEqual(
            self.decision("draft", "Use SQLite")["status"], "review_required"
        )
        self.assertEqual(self.panel("architecture")["total"], 1)
        self.assertIn(
            "Store JSON", self.operation("context", goal="storage")["context"]
        )
        new = self.decision(
            "new",
            "Use SQLite",
            reviewed_conflicts=[old],
            replaces=[old],
            review_note="Replace previous design",
        )["decision"]["id"]
        panel = self.panel("architecture")
        self.assertEqual([r["id"] for r in panel["rows"]], [new, old])
        self.assertEqual(panel["rows"][0]["replaces"], [old])
        self.assertEqual(panel["rows"][1]["superseded_by"], new)
        self.assertNotIn("request_key", panel["rows"][0])
        self.assertNotIn("coordinator", panel["rows"][0])
        self.assertEqual(self.panel("architecture", self.repo.parent)["total"], 0)
        self.assertEqual(self.panel("decisions")["total"], 0)
        task = self.create("delegate", role="coord-researcher", worktree=True)
        self.start(task, "executor")
        for session, agent, origin in [
            ("new-owner", "coord-coordinator", str(self.repo)),
            ("executor", task["role"], task["directory"]),
        ]:
            context = self.operation(
                "context",
                origin=origin,
                session=session,
                agent=agent,
                goal="sessions storage",
            )
            self.assertIn("Use SQLite", context["context"])
            self.assertNotIn("Store JSON", context["context"])
            self.assertEqual(
                [
                    s["reference"]
                    for s in context["sources"]
                    if s["kind"] == "coord_decision"
                ],
                [new],
            )

    def test_short_budget_omits_incomplete_architecture_condition(self):
        self.decision("large", "Never store " + "x" * 800 + " without approval.")
        data = self.operation("context", goal="sessions storage", max_bytes=256)
        self.assertNotIn("Never store", data["context"])
        self.assertGreaterEqual(data["omitted"], 1)
        self.assertLessEqual(data["bytes"], 256)

    def test_generic_agentdb_search_never_assigns_controlled_lessons(self):
        project = str(self.repo)
        with self.flow.transaction() as db:
            for identifier, domain, kind in [
                ("domain", "coord-experience", None),
                ("coord-experience:old", None, None),
                ("kind", "project", "coord-experience"),
                ("other", None, "reference"),
            ]:
                db.execute(
                    "INSERT INTO documents(id, domain, content, metadata) VALUES (?,?,?,?)",
                    (
                        identifier,
                        domain,
                        "deduplication",
                        json.dumps({"project_root": project, "kind": kind}),
                    ),
                )
        result = self.operation("context", goal="deduplication")
        self.assertEqual(
            [s["reference"] for s in result["sources"] if s["kind"] == "agentdb"],
            ["other"],
        )

    def test_only_explicit_lesson_selection_reaches_the_brief(self):
        task = self.create("source", role="coord-researcher")
        self.start(task, "source-session")
        self.report(task, "source-session")
        self.operation("decide", id=task["id"], revision=1, action="accept")
        saved = self.operation(
            "experience",
            action="save",
            task_id=task["id"],
            lesson="deduplication insight",
        )
        lesson_id = saved["lesson"]["id"]
        panel = self.panel("experience")
        self.assertEqual(panel["rows"][0]["lesson"], "deduplication insight")
        self.assertEqual(panel["rows"][0]["task_id"], task["id"])
        self.assertNotIn("report", panel["rows"][0])
        self.assertEqual(self.panel("experience", self.repo.parent)["total"], 0)
        context = self.operation(
            "context", session="future", goal="deduplication insight"
        )
        self.assertNotIn("deduplication insight", context["context"])
        self.assertNotIn(lesson_id, context["context"])
        for key, ids in [("control", []), ("treatment", [lesson_id])]:
            result = self.create(
                key,
                session="future",
                worktree=True,
                experience_ids=ids,
                context=context["context"],
            )
            self.assertEqual("deduplication insight" in result["brief"], bool(ids))
