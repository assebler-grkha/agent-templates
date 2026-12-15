"""Revision-scoped evidence submitted by Coord agents."""

import json
import re
import sqlite3

import roles
from core import Conflict, Forbidden, Invalid

CHECK_KINDS = ("evidence", "test", "aislop")
MAX_CHECKS = 20
MAX_DETAILS = 4096


def required_text(value: object, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise Invalid(f"{field} must have 1–{limit} characters")
    return value.strip()


def register_policy(db: sqlite3.Connection, task_id: str, data: dict) -> None:
    fields = {
        "acceptance_checks",
        "require_independent_review",
        "max_acceptance_returns",
    }
    if fields.isdisjoint(data):
        return
    require_review = data.get("require_independent_review", False)
    if type(require_review) is not bool:
        raise Invalid("require_independent_review must be a boolean")
    limit = data.get("max_acceptance_returns", 1)
    if type(limit) is not int or not 0 <= limit <= 3:
        raise Invalid("max_acceptance_returns must be an integer from 0 to 3")
    checks = data.get("acceptance_checks", [])
    if not isinstance(checks, list) or len(checks) > MAX_CHECKS:
        raise Invalid(
            f"acceptance_checks must be a list of at most {MAX_CHECKS} criteria"
        )
    criteria = {}
    for check in checks:
        if not isinstance(check, dict) or check.keys() != {"id", "description", "kind"}:
            raise Invalid("Each acceptance check needs id, description and kind")
        key = check["id"]
        if not isinstance(key, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", key
        ):
            raise Invalid(
                "Check id must be 1–64 ASCII letters, digits, hyphens or underscores"
            )
        if key in criteria or check["kind"] not in CHECK_KINDS:
            raise Invalid(
                "Acceptance check IDs must be unique and kind must be evidence, test or aislop"
            )
        criteria[key] = {
            "id": key,
            "description": required_text(
                check["description"], "Check description", 512
            ),
            "kind": check["kind"],
        }
    if not criteria and not require_review:
        if "max_acceptance_returns" in data:
            raise Invalid("Configure acceptance_checks before setting the return limit")
        return
    db.execute(
        """INSERT INTO coord_workflow_acceptance
           (task_id, checks, require_independent_review, max_acceptance_returns)
           VALUES (?,?,?,?)""",
        (task_id, json.dumps(list(criteria.values())), require_review, limit),
    )


def attach(db: sqlite3.Connection, task: dict) -> dict:
    policy = db.execute(
        "SELECT * FROM coord_workflow_acceptance WHERE task_id = ?", (task["id"],)
    ).fetchone()
    result = db.execute(
        """SELECT outcome, review_task_id FROM coord_workflow_acceptance_results
           WHERE task_id = ? AND revision = ?""",
        (task["id"], task["revision"]),
    ).fetchone()
    if policy:
        task["acceptance_verification"] = {
            "checks": json.loads(policy["checks"]),
            "require_independent_review": bool(policy["require_independent_review"]),
            "max_acceptance_returns": policy["max_acceptance_returns"],
            "automatic_returns": policy["automatic_returns"],
        }
    if result:
        outcome = json.loads(result["outcome"])
        if result["review_task_id"]:
            outcome["review_task_id"] = result["review_task_id"]
        task["acceptance_submission"] = outcome
    return task


def verdict(item: dict) -> dict:
    if item["status"] not in ("pass", "fail"):
        raise Invalid("Check status must be pass or fail")
    return {
        "status": item["status"],
        "details": required_text(item["details"], "Verification details", MAX_DETAILS),
    }


def read_checks(criteria: list[dict], value: object) -> list[dict]:
    if not isinstance(value, list) or len(value) > MAX_CHECKS:
        raise Invalid(f"checks must be a list of at most {MAX_CHECKS} results")
    by_id = {criterion["id"]: criterion["kind"] for criterion in criteria}
    checks = {}
    for item in value:
        if not isinstance(item, dict) or item.keys() != {
            "criterion_id",
            "status",
            "details",
        }:
            raise Invalid("Each check result needs criterion_id, status and details")
        key = item["criterion_id"]
        if not isinstance(key, str) or key not in by_id or key in checks:
            raise Invalid(
                "Check result IDs must be unique and refer to configured criteria"
            )
        checks[key] = {"criterion_id": key, "kind": by_id[key], **verdict(item)}
    return [checks[key] for key in by_id if key in checks]


def read_review(db: sqlite3.Connection, task: dict, value: object) -> dict:
    if not roles.is_reviewer(db, task["role"]):
        raise Forbidden(
            "Only an assigned reviewer task can submit an independent review"
        )
    if not isinstance(value, dict) or value.keys() != {
        "task_id",
        "revision",
        "status",
        "details",
    }:
        raise Invalid("review must contain task_id, revision, status and details")
    target_id = required_text(value["task_id"], "Reviewed task ID", 128)
    revision = value["revision"]
    if type(revision) is not int or revision < 1:
        raise Invalid("Reviewed revision must be a positive integer")
    return {"task_id": target_id, "revision": revision, **verdict(value)}


def independent(target: dict | sqlite3.Row, reviewer: dict | sqlite3.Row) -> bool:
    if target["id"] == reviewer["id"] or target["session_id"] == reviewer["session_id"]:
        return False
    return (
        target["coordinator"] == reviewer["coordinator"]
        and target["git_dir"] == reviewer["git_dir"]
    )


def check_review_target(db: sqlite3.Connection, task: dict, review: dict) -> None:
    target = db.execute(
        """SELECT t.*, a.require_independent_review, r.outcome
           FROM coord_workflow_tasks t
           JOIN coord_workflow_acceptance a ON a.task_id = t.id
           LEFT JOIN coord_workflow_acceptance_results r ON r.task_id = t.id AND r.revision = t.revision
           WHERE t.id = ?""",
        (review["task_id"],),
    ).fetchone()
    if not target or not independent(target, task):
        raise Forbidden(
            "The reviewed task must be separate and belong to this coordinator and Git repository"
        )
    if (
        target["status"] != "reported"
        or target["revision"] != review["revision"]
        or not target["require_independent_review"]
        or not target["outcome"]
        or json.loads(target["outcome"])["issues"]
    ):
        raise Conflict(
            "Wait for a complete report on the current revision of the reviewed task"
        )


def submit(db: sqlite3.Connection, task: dict, data: dict, text: str) -> dict | None:
    policy = task.get("acceptance_verification")
    if data["kind"] != "result":
        if "checks" in data or "review" in data:
            raise Invalid(
                "Submit checks and an independent review with a result report"
            )
        return None
    if "checks" in data and not policy:
        raise Invalid("Configure acceptance_checks before submitting check results")
    if not policy and "review" not in data and "acceptance_submission" not in task:
        return None
    criteria = policy["checks"] if policy else []
    checks = read_checks(criteria, data.get("checks", []))
    review = read_review(db, task, data["review"]) if "review" in data else None
    previous = task.get("acceptance_submission")
    if previous:
        if (
            task["report"] != text
            or previous["checks"] != checks
            or previous["review"] != review
        ):
            raise Conflict(
                "A different verification report already exists for this revision"
            )
        return {"duplicate": True}
    if task["status"] != "running" or not text:
        raise Conflict("A running task and a report are required")
    key = data.get("key")
    if (
        key
        and db.execute(
            "SELECT 1 FROM coord_workflow_acceptance_results WHERE task_id = ? AND request_key = ?",
            (task["id"], key),
        ).fetchone()
    ):
        raise Conflict("This report request was already used on another revision")
    if review:
        check_review_target(db, task, review)
    present = {check["criterion_id"] for check in checks}
    missing = [
        criterion["id"] for criterion in criteria if criterion["id"] not in present
    ]
    failed = [check["criterion_id"] for check in checks if check["status"] == "fail"]
    issues = [
        *(f"Missing: {key}" for key in missing),
        *(f"Failed: {key}" for key in failed),
    ]
    needs_return = (
        bool(issues) and policy["automatic_returns"] < policy["max_acceptance_returns"]
    )
    outcome = {
        "source": "agent_reported",
        "checks": checks,
        "review": review,
        "issues": issues,
        "escalated": bool(issues) and not needs_return,
    }
    db.execute(
        """INSERT INTO coord_workflow_acceptance_results
           (task_id, revision, request_key, report, outcome) VALUES (?,?,?,?,?)""",
        (task["id"], task["revision"], key, text, json.dumps(outcome)),
    )
    if needs_return:
        db.execute(
            """UPDATE coord_workflow_acceptance SET automatic_returns = automatic_returns + 1
               WHERE task_id = ?""",
            (task["id"],),
        )
    return {"return": needs_return, **outcome}


def verify_decision(db: sqlite3.Connection, task: dict, data: dict) -> None:
    policy = task.get("acceptance_verification")
    review_id = data.get("review_task_id")
    if not policy or not policy["require_independent_review"]:
        if "review_task_id" in data:
            raise Invalid("This task does not require independent review")
    if not policy:
        return
    submission = task.get("acceptance_submission")
    if not submission or submission["issues"]:
        raise Conflict(
            "Resolve the missing or failed acceptance checks before accepting"
        )
    if not policy["require_independent_review"]:
        return
    if not review_id:
        raise Conflict("Pass the accepted independent review task ID as review_task_id")
    review_id = required_text(review_id, "Independent review task ID", 128)
    reviewer = db.execute(
        """SELECT t.*, r.outcome FROM coord_workflow_tasks t
           JOIN coord_workflow_acceptance_results r ON r.task_id = t.id AND r.revision = t.revision
           WHERE t.id = ? AND t.status = 'accepted'""",
        (review_id,),
    ).fetchone()
    if (
        not reviewer
        or not roles.is_reviewer(db, reviewer["role"])
        or not independent(task, reviewer)
    ):
        raise Conflict("Expected an accepted independent reviewer task")
    review = json.loads(reviewer["outcome"])["review"]
    if (
        not review
        or review["task_id"] != task["id"]
        or review["revision"] != task["revision"]
        or review["status"] != "pass"
    ):
        raise Conflict("The independent review must pass for this task and revision")
    db.execute(
        """UPDATE coord_workflow_acceptance_results SET review_task_id = ?
           WHERE task_id = ? AND revision = ?""",
        (review_id, task["id"], task["revision"]),
    )
