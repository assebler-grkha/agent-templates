import json
from pathlib import Path

from test_workflow import WorkflowFixture
from core import Forbidden, Invalid


class TaskContextTest(WorkflowFixture):
    def context(self, **fields):
        data = {
            "goal": "Check deduplication for task creation retries",
            "session": "coordinator",
            "agent": "coord-coordinator",
            "origin": str(self.repo),
            **fields,
        }
        return self.flow.handle("context", data)

    def store_document(self, doc_id, text, metadata):
        with self.flow.transaction() as db:
            db.execute(
                "INSERT INTO documents (id, domain, content, metadata) VALUES (?, ?, ?, ?)",
                (doc_id, "project-decisions", text, json.dumps(metadata)),
            )

    def evidence(self, kind, reference, content=""):
        return {
            "kind": kind,
            "project_root": str(self.repo),
            "reference": reference,
            "text": content,
        }

    def test_scoped_context_is_ready_to_use_in_create(self):
        module = self.repo / "module"
        module.mkdir()
        (self.repo / "AGENTS.md").write_text("Use local SQLite.", encoding="utf-8-sig")
        (module / "AGENTS.md").write_text("Check idempotency.", encoding="utf-8")
        (module / "secret.txt").write_text("Unrelated file.", encoding="utf-8")
        parent = self.repo.parent
        (parent / "AGENTS.md").write_text("Parent project.", encoding="utf-8")
        self.store_document(
            "retry-decision", "Retries reuse request_key.", {"path": str(self.repo)}
        )
        self.store_document("foreign", "Task retries foreign.", {"path": str(parent)})
        self.store_document("unbound", "Task retries unbound.", {})
        self.store_document("unused", "Reverse pagination.", {"path": str(self.repo)})
        result = self.context(
            directory=str(module),
            evidence=[
                self.evidence("arch_tree", "node-workflow"),
                self.evidence(
                    "codebase_memory", "Workflow.create", "Queries the existing task."
                ),
            ],
        )
        self.assertEqual(
            [source["reference"] for source in result["sources"]],
            [
                "AGENTS.md",
                "module/AGENTS.md",
                "retry-decision",
                "node-workflow",
                "Workflow.create",
            ],
        )
        for text in (
            "Parent project.",
            "foreign",
            "unbound",
            "Reverse pagination.",
            "Unrelated file.",
        ):
            self.assertNotIn(text, result["context"])
        self.assertIn("caller supplied", result["context"])
        task = self.create("context", directory=str(module), context=result["context"])
        self.assertEqual(json.loads(task["brief"])["context"], result["context"])

        (module / "AGENTS.md").write_text(
            "Check revision boundaries.", encoding="utf-8"
        )
        self.assertIn(
            "Check revision boundaries.", self.context(directory=str(module))["context"]
        )

    def test_budget_counts_utf8_bytes_and_keeps_source_order(self):
        module = self.repo / "nested"
        module.mkdir()
        for directory in (self.repo, module):
            (directory / "AGENTS.md").write_text("Правила " * 800, encoding="utf-8")
        result = self.context(
            directory=str(module),
            max_bytes=370,
            evidence=[
                self.evidence("arch_tree", "node", "Архитектура " * 70),
                self.evidence("codebase_memory", "Workflow.create", "Символ " * 150),
                self.evidence("codebase_memory", "w" * 280, "Второй символ"),
            ],
        )
        actual = len(result["context"].encode("utf-8"))
        self.assertEqual(result["bytes"], actual)
        self.assertLessEqual(actual, 370)
        self.assertEqual(
            actual, sum(source["bytes"] for source in result["sources"]) + 6
        )
        self.assertEqual(
            [source["kind"] for source in result["sources"]],
            ["rules", "rules", "arch_tree", "codebase_memory"],
        )
        self.assertTrue(all(source["truncated"] for source in result["sources"]))
        self.assertEqual(result["omitted"], 1)

    def test_workspace_must_belong_to_requester_and_current_project(self):
        space = self.flow.handle(
            "workspace-create",
            {
                "origin": str(self.repo),
                "directory": str(self.repo),
                "session": "coordinator",
                "agent": "coord-coordinator",
                "name": "context",
                "key": "context-space",
            },
        )
        path = Path(space["directory"])
        (path / "AGENTS.md").write_text("Current allocation rules.", encoding="utf-8")
        self.store_document(
            "retry-note",
            "Task retries are idempotent.",
            {"project_root": str(self.repo)},
        )
        context = self.context(workspace_id=space["id"])["context"]
        self.assertIn("Current allocation rules.", context)
        self.assertIn("Task retries are idempotent.", context)

        with self.assertRaises(Forbidden):
            self.context(directory=str(path), session="outsider")
        with self.assertRaises(Forbidden):
            self.context(agent="coord-reviewer")
        other = self.repo.parent / "other"
        other.mkdir()
        self.git(other, "init", "-b", "main")
        (other / "AGENTS.md").write_text("Other project rules.", encoding="utf-8")
        with self.assertRaises(Forbidden):
            self.context(directory=str(other))
        with self.assertRaises(Forbidden):
            self.context(
                evidence=[
                    {**self.evidence("arch_tree", "node"), "project_root": str(other)}
                ]
            )

    def test_rule_alias_outside_checkout_is_rejected(self):
        target = self.repo.parent / "unrelated.txt"
        target.write_text("Outside project", encoding="utf-8")
        path = self.repo / "AGENTS.md"
        try:
            path.symlink_to(target)
        except OSError:
            # Windows may require developer mode to create a symlink.
            path.hardlink_to(target)
        with self.assertRaises(Forbidden):
            self.context()

    def test_limits_validate_before_context_is_returned(self):
        for fields in (
            {"goal": " "},
            {"max_bytes": True},
            {"max_bytes": 16_001},
            {"evidence": [self.evidence("arch_tree", "node")] * 13},
            {"evidence": [self.evidence("codebase_memory", "symbol", "\ud800")]},
        ):
            with self.subTest(fields=fields), self.assertRaises(Invalid):
                self.context(**fields)

    def test_equal_budget_comparison_for_coord_create_retry_review(self):
        (self.repo / "AGENTS.md").write_text(
            "Run focused WorkflowFixture tests.", encoding="utf-8"
        )
        self.store_document(
            "retry-requirement",
            "Task creation retries reuse the existing task.",
            {"project_root": str(self.repo)},
        )
        manual = (
            "Use WorkflowFixture to check that task creation retries reuse the existing task. "
            "Workflow.create looks up request_key in coord_workflow_tasks before inserting."
        )
        budget = 550
        assembled = self.context(
            max_bytes=budget,
            evidence=[
                self.evidence(
                    "codebase_memory",
                    "Workflow.create",
                    "Looks up request_key in coord_workflow_tasks before inserting.",
                ),
                self.evidence(
                    "arch_tree", "coord-workflow", "Reached from coord_create."
                ),
            ],
        )
        facts = (
            "WorkflowFixture",
            "reuse the existing task",
            "request_key",
            "coord_workflow_tasks",
            "coord_create",
        )
        self.assertLessEqual(len(manual.encode("utf-8")), budget)
        self.assertLessEqual(assembled["bytes"], budget)
        self.assertEqual(sum(fact in manual for fact in facts), 4)
        self.assertEqual(sum(fact in assembled["context"] for fact in facts), 5)
