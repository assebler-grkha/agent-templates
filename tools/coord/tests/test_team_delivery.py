import json
from pathlib import Path

from test_workflow import WorkflowFixture
from core import Conflict


class TeamDeliveryTest(WorkflowFixture):
    def test_replacement_retains_policy_and_areas_before_integration(self):
        owner = dict(
            session="coordinator", agent="coord-coordinator", origin=str(self.repo)
        )
        (self.repo / "AGENTS.md").write_text("Use the existing API", encoding="utf-8")
        context = self.flow.handle(
            "context", dict(**owner, goal="Check API", directory=str(self.repo))
        )
        self.assertIn("Use the existing API", context["context"])
        change = self.create(
            "change",
            worktree=True,
            context=context["context"],
            work_areas=["tracked"],
            acceptance_checks=[dict(id="api", description="Verify API", kind="test")],
        )
        self.start(change, "builder")
        self.flow.handle(
            "checkpoint",
            dict(
                id=change["id"],
                session="builder",
                agent=change["role"],
                key="saved",
                revision=1,
                progress="Read API",
                next_step="Update tracked",
            ),
        )
        self.flow.handle("handoff", dict(**owner, id=change["id"], revision=1))
        self.flow.stopped(dict(id=change["id"], session="builder", revision=1))
        resumed = self.flow.dispatch(str(self.repo))["task"]
        self.assertIn("Use the existing API", json.loads(resumed["brief"])["context"])
        self.assertEqual(resumed["checkpoint"]["next_step"], "Update tracked")
        self.assertEqual(resumed["acceptance_verification"]["checks"][0]["id"], "api")
        self.flow.bound(change["id"], "replacement", resumed["revision"])
        self.flow.dispatch(str(self.repo))
        self.flow.started(change["id"], resumed["revision"])
        path = Path(change["directory"])
        (path / "tracked").write_text("Updated", encoding="utf-8")
        self.git(path, "commit", "-am", "Implement API")
        second = self.create("other", worktree=True, work_areas=["tracked"])
        comparison = self.flow.handle(
            "conflicts", dict(**owner, task_ids=[change["id"], second["id"]])
        )
        self.assertIn("path_overlap", {row["kind"] for row in comparison["conflicts"]})
        report = self.flow.report(
            dict(
                id=change["id"],
                session="replacement",
                agent=change["role"],
                revision=resumed["revision"],
                kind="result",
                text="API checked",
                checks=[
                    dict(criterion_id="api", status="pass", details="API tests passed")
                ],
            )
        )
        self.assertEqual(report["status"], "reported")
        workspace = self.flow.handle(
            "workspace-create",
            dict(**owner, key="stage", name="Stage", directory=str(self.repo)),
        )
        self.flow.decide(
            dict(
                **owner, id=change["id"], revision=resumed["revision"], action="accept"
            )
        )
        plan = self.flow.handle(
            "integration",
            dict(
                **owner,
                action="plan",
                workspace_id=workspace["id"],
                task_ids=[change["id"]],
            ),
        )
        self.assertEqual(
            plan["items"][0]["commit"], self.git(path, "rev-parse", "HEAD")
        )
        with self.assertRaises(Conflict):
            self.flow.handle("workspace-remove", dict(**owner, id=workspace["id"]))
