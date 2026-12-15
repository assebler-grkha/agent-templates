"""Project-scoped architectural decisions and deterministic conflict review."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Mapping

from conflicts import bounded_text
from core import Conflict, Invalid, iso_now, new_id
from worktrees import canonical

MAX_COMPONENTS = 20
MAX_REVIEWED = 100
LIST_PAGE_SIZE = 20
ARRAY_FIELDS = ("components", "replaces", "reviewed_conflicts")


def label(value: object, field: str) -> str:
    if isinstance(value, str):
        value = unicodedata.normalize("NFC", value.strip().casefold())
    return bounded_text(value, 128, field)


def prose(value: object, maximum: int, field: str) -> str:
    if isinstance(value, str):
        value = value.strip()
        try:
            if (
                value
                and len(value.encode("utf-8")) <= maximum
                and all(char in "\n\r\t" or 32 <= ord(char) != 127 for char in value)
            ):
                return value
        except UnicodeEncodeError as error:
            raise Invalid(f"{field} must be valid UTF-8") from error
    raise Invalid(f"{field} must contain 1–{maximum} UTF-8 bytes of text")


def labels(
    value: object, maximum: int, field: str, *, components: bool = False
) -> list[str]:
    if not isinstance(value, list) or not int(components) <= len(value) <= maximum:
        raise Invalid(f"{field} must contain {int(components)}–{maximum} entries")
    if components:
        items = [label(item, "Component") for item in value]
    else:
        items = [bounded_text(item, 128, "Decision ID") for item in value]
    if len(set(items)) != len(items):
        raise Invalid(f"{field} must contain distinct entries")
    return sorted(items)


def public(row: sqlite3.Row) -> dict[str, object]:
    result = dict(row)
    result.pop("request_key", None)
    result.pop("project_directory", None)
    for field in ARRAY_FIELDS:
        result[field] = json.loads(result[field])
    return result


def active_decisions(
    db: sqlite3.Connection,
    project_directory: str,
    *,
    terms: set[str] | None = None,
    limit: int = 10,
) -> list[dict[str, object]]:
    query_terms = sorted(
        {term.casefold() for term in (terms or set()) if 3 <= len(term) <= 128}
    )[:64]
    rows = db.execute(
        """SELECT d.* FROM coord_decisions d
           WHERE project_directory = ? AND superseded_by IS NULL
           ORDER BY (
               SELECT count(*) FROM json_each(?) term
               WHERE instr(d.decision_key, term.value) > 0 OR EXISTS (
                   SELECT 1 FROM json_each(d.components) component
                   WHERE instr(component.value, term.value) > 0
               )
           ) DESC, d.rowid DESC
           LIMIT ?""",
        (canonical(project_directory), json.dumps(query_terms), min(max(0, limit), 50)),
    )
    return [public(row) for row in rows]


def list_decisions(
    db: sqlite3.Connection, project_directory: str, data: Mapping[str, object]
) -> dict[str, object]:
    history = data.get("history", False)
    offset = data.get("offset", 0)
    if not isinstance(history, bool):
        raise Invalid("history must be a boolean")
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or not 0 <= offset <= 1_000_000
    ):
        raise Invalid("offset must be an integer from 0 to 1000000")
    decision_key = (
        label(data["decision_key"], "Decision key") if "decision_key" in data else None
    )
    rows = db.execute(
        """SELECT * FROM coord_decisions
           WHERE project_directory = ? AND (? OR superseded_by IS NULL)
             AND (? IS NULL OR decision_key = ?)
           ORDER BY rowid DESC LIMIT ? OFFSET ?""",
        (
            project_directory,
            history,
            decision_key,
            decision_key,
            LIST_PAGE_SIZE + 1,
            offset,
        ),
    ).fetchall()
    return {
        "decisions": [public(row) for row in rows[:LIST_PAGE_SIZE]],
        "next_offset": offset + LIST_PAGE_SIZE if len(rows) > LIST_PAGE_SIZE else None,
    }


def candidates(
    db: sqlite3.Connection, project_directory: str, draft: Mapping[str, str | None]
) -> list[dict[str, object]]:
    rows = db.execute(
        """SELECT id, decision_key, components FROM coord_decisions d
           WHERE project_directory = ? AND superseded_by IS NULL AND (
               decision_key = ? OR id IN (SELECT value FROM json_each(?))
               OR EXISTS (
                   SELECT 1 FROM json_each(d.components) current
                   JOIN json_each(?) proposed ON current.value = proposed.value
               )
           )
           ORDER BY id LIMIT ?""",
        (
            project_directory,
            draft["decision_key"],
            draft["replaces"],
            draft["components"],
            MAX_REVIEWED + 1,
        ),
    ).fetchall()
    if len(rows) > MAX_REVIEWED:
        raise Conflict(
            f"Decision affects more than {MAX_REVIEWED} active decisions. Narrow its component scope."
        )
    components = set(json.loads(draft["components"] or "[]"))
    return [
        {
            "id": row["id"],
            "decision_key": row["decision_key"],
            "same_key": row["decision_key"] == draft["decision_key"],
            "shared_components": sorted(
                components.intersection(json.loads(row["components"]))
            ),
        }
        for row in rows
    ]


def record(
    db: sqlite3.Connection,
    project_directory: str,
    coordinator: str,
    data: Mapping[str, object],
) -> dict[str, object]:
    request_key = bounded_text(data.get("key"), 512, "Request key")
    replaces = labels(data.get("replaces", []), MAX_REVIEWED, "replaces")
    reviewed = labels(
        data.get("reviewed_conflicts", []), MAX_REVIEWED, "reviewed_conflicts"
    )
    draft = {
        "decision_key": label(data.get("decision_key"), "Decision key"),
        "decision": prose(data.get("decision"), 2048, "Decision"),
        "reason": prose(data.get("reason"), 2048, "Reason"),
        "components": json.dumps(
            labels(
                data.get("components"), MAX_COMPONENTS, "components", components=True
            )
        ),
        "replaces": json.dumps(replaces),
        "reviewed_conflicts": json.dumps(reviewed),
        "review_note": prose(data["review_note"], 2048, "Review note")
        if "review_note" in data
        else None,
    }
    if bool(reviewed) != bool(draft["review_note"]):
        raise Invalid("Provide reviewed_conflicts and review_note together")

    previous = db.execute(
        "SELECT * FROM coord_decisions WHERE project_directory = ? AND request_key = ?",
        (project_directory, request_key),
    ).fetchone()
    if previous:
        if previous["coordinator"] != coordinator or any(
            previous[field] != value for field, value in draft.items()
        ):
            raise Conflict(
                "Request key already belongs to a different decision recording"
            )
        return {"status": "unchanged", "decision": public(previous)}

    current = db.execute(
        """SELECT * FROM coord_decisions
           WHERE project_directory = ? AND decision_key = ? AND superseded_by IS NULL""",
        (project_directory, draft["decision_key"]),
    ).fetchone()
    if current and all(current[field] == value for field, value in draft.items()):
        return {"status": "unchanged", "decision": public(current)}

    conflicts = candidates(db, project_directory, draft)
    candidate_ids = {item["id"] for item in conflicts}
    if set(replaces) - candidate_ids:
        raise Conflict("Every replacement must be an active decision in this project")
    if set(reviewed) != candidate_ids or any(
        item["same_key"] and item["id"] not in replaces for item in conflicts
    ):
        return {"status": "review_required", "candidates": conflicts}

    decision_id = new_id("decision")
    db.execute(
        """UPDATE coord_decisions SET superseded_by = ?
           WHERE project_directory = ? AND id IN (SELECT value FROM json_each(?))""",
        (decision_id, project_directory, draft["replaces"]),
    )
    db.execute(
        """INSERT INTO coord_decisions
               (id, project_directory, decision_key, decision, reason, components,
                replaces, reviewed_conflicts, review_note, coordinator, request_key, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            decision_id,
            project_directory,
            draft["decision_key"],
            draft["decision"],
            draft["reason"],
            draft["components"],
            draft["replaces"],
            draft["reviewed_conflicts"],
            draft["review_note"],
            coordinator,
            request_key,
            iso_now(),
        ),
    )
    row = db.execute(
        "SELECT * FROM coord_decisions WHERE id = ?", (decision_id,)
    ).fetchone()
    return {"status": "recorded", "decision": public(row)}
