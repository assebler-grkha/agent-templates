"""Assemble a bounded, repository-scoped brief for a Coord task."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from core import Conflict, Forbidden, Invalid
from decisions import active_decisions

DEFAULT_BYTES = 6_000
MAX_BYTES = 16_000
RULE_READ_BYTES = 64_000
DECISION_READ_CHARS = 8_000
MAX_EVIDENCE = 12
EXTERNAL_KINDS = ("arch_tree", "codebase_memory")


@dataclass(frozen=True)
class Source:
    kind: str
    reference: str
    text: str
    truncated: bool = False


def path_key(value: object) -> str | None:
    if isinstance(value, str) and "\x00" not in value and Path(value).is_absolute():
        return os.path.normcase(os.path.normpath(value))
    return None


def file_rules(root: Path, directory: Path) -> list[Source]:
    sources = []
    for folder in chain(reversed(directory.parents), (directory,)):
        if not folder.is_relative_to(root):
            continue
        path = folder / "AGENTS.md"
        reference = path.relative_to(root).as_posix()
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise Conflict(f"Cannot inspect {reference}") from error
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or path.resolve() != path
        ):
            raise Forbidden(f"{reference} must be a regular file inside the checkout")
        try:
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise Conflict(f"{reference} changed while opening")
                data = stream.read(RULE_READ_BYTES + 1)
        except OSError as error:
            raise Conflict(f"Cannot read {reference}") from error
        text = data[:RULE_READ_BYTES].decode("utf-8-sig", errors="replace").strip()
        if text:
            sources.append(
                Source("rules", reference, text, len(data) > RULE_READ_BYTES)
            )
    return sources


def evidence_sources(value: object, project_root: str) -> list[Source]:
    if not isinstance(value, list) or len(value) > MAX_EVIDENCE:
        raise Invalid(f"Provide at most {MAX_EVIDENCE} evidence items")
    sources = []
    for item in value:
        if not isinstance(item, dict):
            raise Invalid("Evidence items must be objects")
        kind = item.get("kind")
        if kind not in EXTERNAL_KINDS:
            raise Invalid("Evidence kind must be arch_tree or codebase_memory")
        if path_key(item.get("project_root")) != project_root:
            raise Forbidden("Evidence must belong to the selected checkout")
        reference = item.get("reference")
        content = item.get("text", "")
        if (
            not isinstance(reference, str)
            or not reference.strip()
            or len(reference) > 280
            or not isinstance(content, str)
            or len(content) > DECISION_READ_CHARS
        ):
            raise Invalid("Evidence requires a short reference and bounded text")
        try:
            reference.encode("utf-8")
            content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise Invalid("Evidence must be valid UTF-8") from error
        sources.append(Source(kind, " ".join(reference.split()), content.strip()))
    return sources


def decision_sources(
    db: sqlite3.Connection, project_roots: set[str], terms: set[str]
) -> list[Source]:
    def score(value: str) -> int:
        return len(terms.intersection(re.findall(r"[^\W_]{3,}", value.casefold())))

    db.create_function(
        "coord_context_project", 1, lambda path: path_key(path) in project_roots
    )
    db.create_function("coord_context_score", 1, score)
    rows = db.execute(
        """SELECT substr(id, 1, 280) AS reference, substr(content, 1, :limit) AS snippet,
                  length(content) > :limit AS truncated,
                  coord_context_score(substr(id, 1, 280) || ' ' || substr(content, 1, :limit)) AS score
           FROM documents
           WHERE typeof(id) = 'text' AND typeof(content) = 'text' AND
                 domain IS NOT 'coord-experience' AND id NOT LIKE 'coord-experience:%' AND
                 (CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.kind') END)
                     IS NOT 'coord-experience' AND
                 coord_context_project(CASE WHEN json_valid(metadata) THEN
                     coalesce(json_extract(metadata, '$.project_root'),
                              json_extract(metadata, '$.path')) END)
                 AND score > 0
           ORDER BY score DESC, created_at DESC, id
           LIMIT :maximum""",
        {"limit": DECISION_READ_CHARS, "maximum": MAX_EVIDENCE},
    )
    return [
        Source(
            "agentdb",
            " ".join(row["reference"].split()),
            row["snippet"].strip(),
            bool(row["truncated"]),
        )
        for row in rows
    ]


def assemble(
    db: sqlite3.Connection,
    root: str,
    directory: str,
    git_dir: str,
    data: dict,
    project_directory: str,
) -> dict:
    goal = data.get("goal")
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 2_000:
        raise Invalid("Provide a goal of up to 2000 characters")
    max_bytes = data.get("max_bytes", DEFAULT_BYTES)
    if type(max_bytes) is not int or not 256 <= max_bytes <= MAX_BYTES:
        raise Invalid(f"max_bytes must be an integer from 256 to {MAX_BYTES}")
    terms = set(re.findall(r"[^\W_]{3,}", goal.casefold()))
    external = evidence_sources(data.get("evidence", []), root)
    project_roots = {root}
    common = Path(git_dir)
    if common.name == ".git":
        project_roots.add(str(common.parent))
    # Only explicitly assigned lessons belong in a worker's prompt. Project
    # decisions apply across this coordinator's worktrees, including child tasks.
    decisions = [
        Source(
            "coord_decision",
            str(entry["id"]),
            json.dumps(
                {
                    key: entry[key]
                    for key in ("decision_key", "decision", "reason", "components")
                },
                ensure_ascii=False,
            ),
        )
        for entry in active_decisions(
            db, project_directory, terms=terms, limit=MAX_EVIDENCE
        )
    ]
    if terms:
        decisions.extend(decision_sources(db, project_roots, terms))
    rules = file_rules(Path(root), Path(directory))
    return pack_context(rules, decisions + external, max_bytes)


def pack_context(rules: list[Source], evidence: list[Source], max_bytes: int) -> dict:
    """Reserve room for project rules and the first result of each source type."""
    front: dict[str, Source] = {}
    remaining = []
    for source in evidence:
        if source.kind in front:
            remaining.append(source)
        else:
            front[source.kind] = source
    supplementary = list(front.values()) + remaining

    blocks = []
    sources = []
    total = 0
    omitted = 0
    rules_budget = max_bytes * 3 // 5 if supplementary else max_bytes
    for index, source in enumerate(rules + supplementary):
        label = source.kind
        if label in EXTERNAL_KINDS:
            label += " (caller supplied)"
        header = f"[{label} · {source.reference}]"
        separator_bytes = 2 if blocks else 0
        available = max_bytes - total - separator_bytes
        if index < len(rules):
            available = min(
                available,
                (rules_budget - total) // (len(rules) - index) - separator_bytes,
            )
        elif index < len(rules) + len(front):
            available //= len(rules) + len(front) - index
        prefix = header + "\n" if source.text else header
        prefix_bytes = len(prefix.encode("utf-8"))
        if available < prefix_bytes + bool(source.text):
            omitted += 1
            continue
        raw = source.text.encode("utf-8")
        snippet = raw[: available - prefix_bytes].decode("utf-8", errors="ignore")
        if source.kind == "coord_decision" and len(snippet) < len(source.text):
            # Never present a partially sliced condition as an agreed decision.
            omitted += 1
            continue
        if source.text and not snippet:
            omitted += 1
            continue
        block = prefix + snippet
        size = len(block.encode("utf-8"))
        blocks.append(block)
        total += separator_bytes + size
        sources.append(
            {
                "kind": source.kind,
                "reference": source.reference,
                "bytes": size,
                "truncated": source.truncated or len(snippet) < len(source.text),
            }
        )
    return {
        "context": "\n\n".join(blocks),
        "bytes": total,
        "max_bytes": max_bytes,
        "sources": sources,
        "omitted": omitted,
    }
