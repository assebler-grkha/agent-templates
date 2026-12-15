from test_workflow import WorkflowFixture

import dashboard
from core import Conflict, Forbidden, Invalid, NotFound
from workflow import Workflow


class BudgetTest(WorkflowFixture):
    def operation(self, operation, **data):
        return self.flow.handle(operation, {"origin": str(self.repo), **data})

    def budget(self, coordinator="coordinator", **data):
        return self.operation(
            "budget", **{"session": coordinator, "agent": "coord-coordinator", **data}
        )

    def sample(self, session, tokens, cost, start, idle, at=9000, **extra):
        return self.operation(
            "budget-record",
            session_id=session,
            sampled_at=at,
            input_tokens=tokens,
            output_tokens=2,
            reasoning_tokens=3,
            cache_read_tokens=5,
            cache_write_tokens=7,
            cost_usd=cost,
            busy_at=start,
            idle_at=idle,
            **extra,
        )

    def test_cumulative_usage_survives_replay_report_and_daemon_reopen(self):
        task = self.create("original")
        self.start(task, "executor")
        self.assertEqual(self.budget()["coverage"]["unobserved_sessions"], 1)
        self.sample("executor", 100, 0.125, 1000, None, at=1500)
        self.sample("executor", 110, 0.25, 1000, 1300, at=1600)
        self.sample("executor", 100, 0.125, 1000, None, at=1700)
        self.sample("executor", 200, 0.5, 4000, 4400)
        self.sample("executor", 200, 0.5, 4000, 4400)
        self.report(task, "executor")
        self.flow = Workflow(self.flow.store, self.flow.worktrees)
        usage = self.budget(task_id=task["id"])
        self.assertEqual(usage["total"]["tokens"], 217)
        self.assertEqual(usage["total"]["active_ms"], 700)
        self.assertEqual(usage["total"]["cost_usd"], 0.5)
        self.assertEqual(usage["task"]["status"], "reported")
        self.assertEqual(usage["task"]["observed_sessions"], 1)
        self.assertEqual(usage["task"]["unfinished_windows"], 0)
        self.assertEqual(usage["by_role"]["coord-builder"], usage["total"])

    def test_handoff_keeps_old_usage_and_late_sample(self):
        task = self.create("handoff")
        self.start(task, "old-session")
        actor = dict(id=task["id"], revision=task["revision"])
        self.flow.checkpoint(
            dict(
                **actor,
                session="old-session",
                agent=task["role"],
                key="handoff-checkpoint",
                progress="Done",
                next_step="Continue",
            )
        )
        self.sample("old-session", 100, 0.125, 1000, 1500)
        self.flow.request_handoff(
            dict(**actor, session="coordinator", agent="coord-coordinator")
        )
        self.flow.stopped(dict(**actor, session="old-session"))
        self.sample("old-session", 120, 0.25, 4000, 4300)
        self.operation("budget-record", session_id="old-session", unavailable=True)
        resumed = self.flow.dispatch(str(self.repo))["task"]
        self.flow.bound(task["id"], "new-session", resumed["revision"])
        self.sample("new-session", 20, 0.125, 2000, 2200)
        usage = self.budget(task_id=task["id"])["task"]
        self.assertEqual(usage["tokens"], 174)
        self.assertEqual(usage["active_ms"], 1000)
        self.assertEqual(usage["cost_usd"], 0.375)
        self.assertEqual(usage["observed_sessions"], 2)
        self.assertEqual(usage["unavailable_sessions"], 1)

    def test_limit_at_exact_usage_skips_own_queue_without_stopping_or_blocking_peer(
        self,
    ):
        running = self.create("running", "coord-researcher")
        self.start(running, "running-session")
        own = self.create("own", "coord-reviewer")
        other = self.create("other", "coord-reviewer", session="other")
        self.sample("running-session", 3, 0.125, 1000, 2000)
        result = self.budget(
            limits={"tokens": 20, "cost_usd": 0.125, "active_ms": 1000}
        )
        self.assertEqual(result["exhausted"], ["tokens", "cost_usd", "active_ms"])
        self.assertEqual(self.flow.dispatch(str(self.repo))["task"]["id"], other["id"])
        self.flow.bound(other["id"], "other-session")
        self.flow.dispatch(str(self.repo))
        self.flow.started(other["id"], other["revision"])
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.report(running, "running-session")
        with self.assertRaises(Conflict):
            self.flow.decide(
                dict(
                    id=running["id"],
                    revision=running["revision"],
                    session="coordinator",
                    action="revise",
                    text="Another execution",
                )
            )
        still_blocked = self.budget(limits={"tokens": None, "cost_usd": 0.2})
        self.assertEqual(still_blocked["exhausted"], ["active_ms"])
        self.budget(limits={"active_ms": None})
        self.assertEqual(self.flow.dispatch(str(self.repo))["task"]["id"], own["id"])

    def test_budget_can_block_first_prompt_after_binding_before_tokens_are_spent(self):
        task = self.create("bound")
        self.flow.dispatch(str(self.repo))
        self.flow.bound(task["id"], "executor")
        self.assertEqual(self.budget(limits={"tokens": 0})["exhausted"], ["tokens"])
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.budget(limits={"tokens": None})
        self.assertEqual(
            self.flow.dispatch(str(self.repo))["task"]["session_id"], "executor"
        )

    def test_queue_rechecks_budget_and_pause_before_revision(self):
        def schedule(**args):
            return self.operation(
                "schedule", session="coordinator", agent="coord-coordinator", **args
            )

        schedule(action="configure", max_parallel=1)
        task = self.create("revision")
        self.start(task, "worker")
        self.report(task, "worker")
        schedule(action="pause")
        self.flow.decide(
            dict(
                id=task["id"],
                revision=1,
                session="coordinator",
                action="revise",
                text="Repeat the check",
            )
        )
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.budget(limits={"tokens": 0})
        state = schedule(action="resume")
        self.assertEqual(state["recommended_executors"], 0)
        self.assertEqual(state["waiting"][0]["blocked_by"], "budget")
        self.assertIsNone(self.flow.dispatch(str(self.repo))["task"])
        self.budget(limits={"tokens": None})
        self.assertEqual(schedule()["recommended_executors"], 1)
        resumed = self.flow.dispatch(str(self.repo))["task"]
        self.assertEqual(resumed["session_id"], "worker")
        self.assertEqual(resumed["revision_text"], "Repeat the check")
        self.assertEqual(resumed["revision"], 2)
        decisions = dashboard.activity(self.flow.store, "decisions", str(self.repo))
        self.assertEqual(decisions["rows"][0]["kind"], "revised")

    def test_dashboard_scopes_observations_and_admission_to_project(self):
        project = str(self.repo)
        first = self.create("first", role="coord-researcher")
        self.start(first, "observed")
        self.sample(
            "observed",
            11,
            0.125,
            1000,
            1300,
            model={"provider_id": "test", "id": "model"},
        )
        waiting = self.create("waiting", role="coord-reviewer")
        self.create(
            "outside",
            session="other",
            origin=str(self.repo.parent),
            role="coord-researcher",
        )
        self.budget(limits={"tokens": 1})

        def panel(view):
            return {
                r["id"]: r
                for r in dashboard.activity(self.flow.store, view, project)["rows"]
            }

        resources = panel("resources")
        self.assertEqual(set(resources), {first["id"], waiting["id"]})
        self.assertEqual(resources[first["id"]]["tokens"], 28)
        self.assertEqual(resources[first["id"]]["active_ms"], 300)
        self.assertEqual(resources[first["id"]]["observed_models"][0]["id"], "model")
        self.assertEqual(resources[waiting["id"]]["observed_sessions"], 0)
        for view in ("team", "graph"):
            self.assertEqual(panel(view)[waiting["id"]]["blocked_by"], "budget")

    def test_compare_matches_task_and_base_and_preserves_default_and_override(self):
        left = self.create("inherited", worktree=True)
        model = {"provider_id": "test-provider", "id": "test-model"}
        right = self.create("overridden", worktree=True, model=model)
        self.start(left, "first")
        self.start(right, "second")
        self.sample(
            "first",
            10,
            0.125,
            1000,
            1300,
            model={"provider_id": "test-provider", "id": "default"},
        )
        self.sample("second", 20, 0.25, 4000, 4700, model=model)
        comparison = self.budget(compare=[left["id"], right["id"]])["comparison"]
        self.assertIsNone(comparison[0]["requested_model"])
        self.assertEqual(comparison[0]["observed_models"][0]["id"], "default")
        self.assertEqual(comparison[1]["observed_models"], [model])
        self.assertEqual(comparison[1]["requested_model"], model)
        self.assertEqual([task["active_ms"] for task in comparison], [300, 700])
        different = self.create("different", worktree=True, rules="Another task")
        with self.assertRaises(Invalid):
            self.budget(compare=[left["id"], different["id"]])
        with self.assertRaises(NotFound):
            self.budget("other", compare=[left["id"], right["id"]])

    def test_limits_and_observations_require_valid_values_and_known_scope(self):
        with self.assertRaises(Forbidden):
            self.budget(agent="coord-builder", limits={"tokens": 0})
        for limits in ({"tokens": True}, {"cost_usd": float("inf")}, {"active_ms": -2}):
            with self.subTest(limits=limits), self.assertRaises(Invalid):
                self.budget(limits=limits)
        self.assertFalse(self.sample("unknown", 1, 0, 1000, 1100)["recorded"])
        task = self.create("bound")
        self.start(task, "executor")
        self.assertEqual(self.operation("budget-sessions")["sessions"], [])
        self.assertEqual(
            self.operation(
                "budget-sessions", session="coordinator", agent="coord-coordinator"
            )["sessions"],
            ["executor"],
        )
        self.budget(limits={"tokens": 100})
        self.assertEqual(self.operation("budget-sessions")["sessions"], ["executor"])
