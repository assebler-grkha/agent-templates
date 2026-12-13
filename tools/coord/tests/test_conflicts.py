from pathlib import Path

from test_workflow import WorkflowFixture

from core import Forbidden, Invalid, NotFound


class ConflictsTest(WorkflowFixture):
    def compare(self, *tasks, **fields):
        request = {
            "task_ids": [task["id"] for task in tasks],
            "session": "coordinator",
            "agent": "coord-coordinator",
            "origin": str(self.repo),
            **fields,
        }
        return self.flow.handle("conflicts", request)

    def write(self, directory, name, content="new\n"):
        path = Path(directory) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_planned_overlap_and_distinct_file_contract_versions(self):
        first = self.create(
            "first",
            worktree=True,
            work_areas=["src/api/", "server.ts"],
            contracts=[
                {
                    "name": "users",
                    "role": "producer",
                    "version": "2",
                    "path": "server.ts",
                }
            ],
        )
        second = self.create(
            "second",
            worktree=True,
            work_areas=["src/api/users.ts", "client.ts"],
            contracts=[
                {
                    "name": "users",
                    "role": "consumer",
                    "version": "1",
                    "path": "client.ts",
                }
            ],
        )
        result = self.compare(first, second)
        self.assertEqual(
            [task["git"]["reason"] for task in result["tasks"]],
            ["checkout_missing"] * 2,
        )
        versions, paths = result["conflicts"]
        self.assertEqual(versions["kind"], "contract_version")
        self.assertEqual(
            versions["producer"],
            {"task_id": first["id"], "version": "2", "path": "server.ts"},
        )
        self.assertEqual(
            versions["consumer"],
            {"task_id": second["id"], "version": "1", "path": "client.ts"},
        )
        self.assertEqual(paths["paths"], ["src/api/", "src/api/users.ts"])
        self.assertEqual(paths["sources"], ["declared", "declared"])

    def test_git_finds_committed_staged_unstaged_and_untracked_paths(self):
        first = self.create("first", worktree=True, work_areas=["src/"])
        second = self.create("second", worktree=True, work_areas=["данные теста.txt"])
        self.start(first, "one")
        self.start(second, "two")
        root = first["directory"]
        self.write(root, "src/committed.ts")
        self.git(root, "add", "src/committed.ts")
        self.git(root, "commit", "-m", "committed")
        self.write(root, "src/staged.ts")
        self.git(root, "add", "src/staged.ts")
        self.write(root, "tracked")
        self.write(root, "данные теста.txt")
        self.write(second["directory"], "tracked")
        self.write(second["directory"], "src/committed.ts/child")
        snapshots = [
            self.git(task["directory"], "status", "--porcelain")
            for task in (first, second)
        ]
        result = self.compare(first, second)
        first_git = result["tasks"][0]["git"]
        self.assertEqual(first_git["status"], "observed")
        self.assertEqual(
            first_git["paths"],
            ["src/committed.ts", "src/staged.ts", "tracked", "данные теста.txt"],
        )
        self.assertEqual(
            first_git["outside_work_areas"], ["tracked", "данные теста.txt"]
        )
        self.assertEqual(
            {
                (tuple(finding["paths"]), tuple(finding["sources"]))
                for finding in result["conflicts"]
            },
            {
                (("tracked", "tracked"), ("git", "git")),
                (("src/committed.ts", "src/committed.ts/child"), ("git", "git")),
                (("src/", "src/committed.ts/child"), ("declared", "git")),
                (("данные теста.txt", "данные теста.txt"), ("git", "declared")),
            },
        )
        self.assertEqual(
            [
                self.git(task["directory"], "status", "--porcelain")
                for task in (first, second)
            ],
            snapshots,
        )

    def test_rename_keeps_old_and_new_paths_and_allocation_base_is_stable(self):
        first = self.create("first", worktree=True)
        second = self.create("second", worktree=True)
        self.start(first, "one")
        self.git(first["directory"], "mv", "tracked", "renamed")
        self.git(first["directory"], "commit", "-m", "rename")
        self.write(self.repo, "base-only")
        self.git(self.repo, "add", "base-only")
        self.git(self.repo, "commit", "-m", "advance base branch")
        self.assertEqual(
            self.compare(first, second)["tasks"][0]["git"]["paths"],
            ["renamed", "tracked"],
        )

    def test_named_workspace_reports_partial_coverage_and_external_checkout_is_unavailable(
        self,
    ):
        workspace = self.flow.handle(
            "workspace-create",
            {
                "key": "space",
                "session": "coordinator",
                "agent": "coord-coordinator",
                "name": "Reusable",
                "directory": str(self.repo),
                "origin": str(self.repo),
            },
        )
        self.write(workspace["directory"], "previous-work")
        first = self.create("first", workspace_id=workspace["id"])
        second = self.create("second")
        result = self.compare(first, second)
        reusable, external = [item["git"] for item in result["tasks"]]
        self.assertEqual(reusable["status"], "partial")
        self.assertEqual(reusable["reason"], "shared_workspace_checkout")
        self.assertEqual(reusable["paths"], ["previous-work"])
        self.assertEqual(external["reason"], "unmanaged_checkout")

    def test_changed_branch_prevents_reading_checkout(self):
        first = self.create("first", worktree=True)
        second = self.create("second", worktree=True)
        self.start(first, "one")
        self.git(first["directory"], "switch", "-c", "different")
        self.write(first["directory"], "outside-allocation")
        git = self.compare(first, second)["tasks"][0]["git"]
        self.assertEqual(git["status"], "unavailable")
        self.assertEqual(git["reason"], "checkout_changed")
        self.assertEqual(git["paths"], [])

    def test_requires_coordinator_ownership_and_same_repository(self):
        first = self.create("first", worktree=True)
        other_owner = self.create("other-owner", session="other", worktree=True)
        other_repo = self.repo.parent / "other-repo"
        other_repo.mkdir()
        self.git(other_repo, "init", "-b", "main")
        other_repository = self.create(
            "other-repo", role="coord-reviewer", directory=str(other_repo)
        )
        with self.assertRaises(NotFound):
            self.compare(first, other_owner)
        with self.assertRaises(NotFound):
            self.compare(first, other_repository)
        self.start(first, "one")
        with self.assertRaises(Forbidden):
            self.compare(first, other_owner, session="one", agent=first["role"])
        with self.assertRaises(Invalid):
            self.compare(first, first)

    def test_validates_declarations_and_uses_literal_path_and_version_matching(self):
        for area in (
            "../tracked",
            "/absolute",
            "C:\\repo\\tracked",
            "src//",
            ".git/config",
        ):
            with self.subTest(area=area), self.assertRaises(Invalid):
                self.create("bad-path", worktree=True, work_areas=[area])
        contract = {
            "name": "users",
            "role": "producer",
            "version": "1",
            "path": "api.ts",
        }
        with self.assertRaises(Invalid):
            self.create("duplicate", worktree=True, contracts=[contract, contract])
        first = self.create(
            "first", worktree=True, work_areas=["src/api/"], contracts=[contract]
        )
        second = self.create(
            "second",
            worktree=True,
            work_areas=["src/apitest/file.ts"],
            contracts=[dict(contract, role="consumer", path="client.ts")],
        )
        self.assertEqual(self.compare(first, second)["conflicts"], [])

    def test_limits_report_size_and_compares_paths_outside_the_sample(self):
        first = self.create("first", worktree=True, work_areas=["src/"])
        second = self.create("second", worktree=True)
        self.start(first, "one")
        self.start(second, "two")
        for index in range(75):
            name = f"src/file-{index:02}.txt"
            self.write(first["directory"], name)
            self.write(second["directory"], name)
        result = self.compare(first, second)
        self.assertTrue(result["conflicts_truncated"])
        self.assertEqual(result["tasks"][0]["git"]["path_count"], 75)
        self.assertTrue(result["tasks"][0]["git"]["paths_truncated"])
        self.assertIn("src/file-49.txt", result["conflicts"][-1]["paths"])
