import unittest

import test_workflow
from core import Conflict, Forbidden, Invalid, NotFound


class MessagingTest(unittest.TestCase):
    setUp = test_workflow.WorkflowTest.setUp
    git = staticmethod(test_workflow.WorkflowTest.git)
    create = test_workflow.WorkflowTest.create
    start = test_workflow.WorkflowTest.start

    def setUpParticipants(self):
        first = self.create("first", role="coord-reviewer")
        second = self.create("second", role="coord-tester", worktree=True)
        third = self.create("third", role="coord-reviewer", session="other-coordinator")
        for task, session in (
            (first, "reviewer"),
            (second, "tester"),
            (third, "unrelated"),
        ):
            self.start(task, session)
        self.reviewer = dict(
            origin=str(self.repo), session="reviewer", agent=first["role"]
        )
        self.tester = dict(
            origin=second["directory"], session="tester", agent=second["role"]
        )
        self.owner = dict(
            origin=str(self.repo), session="coordinator", agent="coord-coordinator"
        )
        return first, second, third

    def send(self, actor, address, text="Проверка", key="send-1"):
        return self.flow.handle("send", dict(actor, to=address, key=key, text=text))[
            "message"
        ]

    def inbox(self, actor, **fields):
        return self.flow.handle("inbox", dict(actor, **fields))

    def notifications(self, directory=None):
        return self.flow.handle(
            "notifications", {"origin": str(directory or self.repo)}
        )["notifications"]

    def test_delivery_history_retry_and_task_state(self):
        first, second, _ = self.setUpParticipants()
        peer = self.send(self.reviewer, second["id"])
        report = self.flow.report(
            dict(
                id=first["id"],
                session="reviewer",
                agent=first["role"],
                revision=1,
                kind="question",
                text="Formal question",
            )
        )
        self.assertEqual(self.send(self.reviewer, second["id"]), peer)
        with self.assertRaises(Conflict):
            self.send(self.reviewer, "coordinator")
        with self.assertRaises(Conflict):
            self.send(self.reviewer, second["id"], text="Changed text")
        to_owner = self.send(self.reviewer, "coordinator", key="send-2")
        from_owner = self.send(self.owner, first["id"], key="send-3")

        notices = self.notifications()
        by_id = {notice["id"]: notice for notice in notices}
        self.assertEqual(by_id[peer["id"]]["recipient"], "tester")
        self.assertEqual(by_id[peer["id"]]["from_address"], first["id"])
        self.assertEqual(by_id[to_owner["id"]]["recipient"], "coordinator")
        self.assertEqual(by_id[from_owner["id"]]["recipient"], "reviewer")
        event = next(
            notice for notice in notices if "Formal question" in notice["text"]
        )
        self.assertNotIn("from_address", event)
        self.assertEqual(self.notifications(self.tester["origin"]), [])
        self.flow.handle("ack", {"id": peer["id"], "origin": self.tester["origin"]})
        self.assertIn(peer["id"], {notice["id"] for notice in self.notifications()})
        self.flow.handle("defer", {"id": peer["id"], "origin": str(self.repo)})
        self.assertNotIn(peer["id"], {notice["id"] for notice in self.notifications()})
        with self.flow.transaction() as db:
            db.execute(
                "UPDATE coord_workflow_direct_messages SET retry_after = 0 WHERE id = ?",
                (peer["id"],),
            )
        self.assertEqual(
            next(n for n in self.notifications() if n["id"] == peer["id"]),
            by_id[peer["id"]],
        )
        self.flow.handle("ack", {"id": peer["id"], "origin": str(self.repo)})
        self.assertNotIn(peer["id"], {notice["id"] for notice in self.notifications()})
        self.assertEqual(
            self.inbox(self.tester)["messages"], [dict(peer, state="delivered")]
        )

        page = self.inbox(self.reviewer, limit=1)
        self.assertEqual(
            page, {"messages": [from_owner], "next_before": from_owner["id"]}
        )
        page = self.inbox(self.reviewer, before=page["next_before"])
        self.assertEqual(
            page,
            {
                "messages": [to_owner, dict(peer, state="delivered")],
                "next_before": None,
            },
        )
        self.assertEqual(self.inbox(self.tester, before=to_owner["id"])["messages"], [])
        self.assertEqual(report["status"], "running")
        for task in self.flow.handle("list", {"session": "reviewer"})["tasks"]:
            self.assertEqual(
                (task["status"], task["revision"], task["report"]), ("running", 1, None)
            )

    def test_recipient_lookup_is_scoped_to_coordinator_and_git_repository(self):
        first, second, third = self.setUpParticipants()
        foreign_repo = self.repo.parent / "foreign"
        self.git(self.repo, "clone", "--no-local", str(self.repo), str(foreign_repo))
        foreign = self.create(
            "foreign", role="coord-reviewer", directory=str(foreign_repo)
        )
        self.start(foreign, "foreign-worker")
        all_visible = self.flow.handle("recipients", self.reviewer)["recipients"]
        self.assertEqual(
            {row["address"] for row in all_visible}, {"coordinator", second["id"]}
        )
        self.assertEqual(
            {
                row["address"]
                for row in self.flow.handle("recipients", self.owner)["recipients"]
            },
            {first["id"], second["id"]},
        )
        for address in (first["id"], third["id"], foreign["id"], "task_unknown"):
            with self.assertRaisesRegex(NotFound, "^Coord recipient is unavailable$"):
                self.send(self.reviewer, address)
        self.send(self.reviewer, second["id"])
        unrelated = dict(self.reviewer, session="unrelated")
        self.assertEqual(self.inbox(unrelated)["messages"], [])
        self.assertEqual(
            self.inbox(dict(self.owner, session="other-coordinator"))["messages"], []
        )
        for wrong_actor in (
            dict(self.reviewer, session="unassigned"),
            dict(self.reviewer, agent="coord-coordinator"),
            dict(self.reviewer, origin=str(foreign_repo)),
            dict(self.reviewer, origin=str(foreign_repo), session="foreign-worker"),
        ):
            with self.assertRaises(Forbidden):
                self.inbox(wrong_actor)

    def test_size_limits_discard_on_deleted_session_and_resolve_current_binding(self):
        _, second, _ = self.setUpParticipants()
        for text in (" ", "ё" * 2049, "\ud800"):
            with self.assertRaises(Invalid):
                self.send(self.owner, second["id"], text=text)
        prior = self.send(self.owner, second["id"], text="ё" * 2048)
        self.flow.session_ended("tester", deleted=True)
        self.assertNotIn(prior["id"], {notice["id"] for notice in self.notifications()})
        self.assertEqual(
            self.inbox(self.owner)["messages"], [dict(prior, state="discarded")]
        )
        with self.assertRaises(NotFound):
            self.send(self.owner, second["id"], key="new")

        # Exercise the address contract independently of the current launcher, which keeps IDs on retry.
        with self.flow.transaction() as db:
            db.execute(
                "UPDATE coord_workflow_tasks SET session_id = NULL, status = 'creating' WHERE id = ?",
                (second["id"],),
            )
        self.flow.bound(second["id"], "new-tester")
        self.flow.dispatch(str(self.repo))
        new = self.send(self.owner, second["id"], key="new")
        self.assertEqual(
            {n["recipient"] for n in self.notifications() if n["id"] == new["id"]},
            {"new-tester"},
        )
        self.assertEqual(
            self.inbox(dict(self.tester, session="new-tester"))["messages"], [new]
        )
        self.assertEqual(
            self.send(self.owner, second["id"], text=prior["text"]),
            dict(prior, state="discarded"),
        )

    def test_recovery_does_not_transfer_private_correspondence(self):
        _, second, _ = self.setUpParticipants()
        old = self.send(self.tester, "coordinator")
        self.flow.handle(
            "workspace-create",
            dict(self.owner, key="space", name="Recovery", directory=str(self.repo)),
        )
        replacement = dict(
            self.owner, session="replacement", owner_session=self.owner["session"]
        )
        self.flow.handle("workspace-recover", replacement)
        self.assertNotIn(old["id"], {n["id"] for n in self.notifications()})
        self.assertEqual(self.inbox(replacement)["messages"], [])
        self.assertEqual(self.inbox(self.tester)["messages"], [])
        self.assertEqual(self.inbox(self.owner)["messages"], [])
        new = self.send(replacement, second["id"], key="new-owner")
        self.assertEqual(self.inbox(self.tester)["messages"], [new])
