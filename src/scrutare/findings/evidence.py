"""Mechanically bind references to immutable captured bytes, without semantic adjudication."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from scrutare.findings.models import Citation, Finding, FindingError, TracedEvidence

MAX_ANCHOR_LINES = 20


class CitationValidationError(FindingError):
    """A fixed mechanical refusal that may be persisted without model text."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"citation: {reason}")


def evidence_schema(*, failure_path: bool = False) -> dict[str, Any]:
    citation = {
        "side": {"type": "string", "enum": ["base", "head"]},
        "revision": {"type": "string"},
        "path": {"type": "string"},
        "start_line": {"type": "integer"},
        "end_line": {"type": "integer"},
        "sha256": {"type": "string"},
    }
    properties: dict[str, Any] = {
        name: {"type": "string"} for name in ("trigger", "expected", "observed", "impact")
    }
    properties.update(
        version={"type": "integer", "enum": [2]},
        preconditions={"type": "array", "items": {"type": "string"}},
        citations={
            "type": "array",
            "items": {
                "type": "object",
                "properties": citation,
                "required": list(citation),
                "additionalProperties": False,
            },
        },
    )
    if failure_path:
        steps = {"citation": {"type": "integer"}, "statement": {"type": "string"},
                 "effect": {"type": "string"}}
        properties["failure_path"] = {
            "type": "array",
            "items": {"type": "object", "properties": steps, "required": list(steps),
                      "additionalProperties": False},
        }
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def evidence_version(root: Path) -> int:
    """Select the contract from caller-captured configuration, never inferred output."""
    from scrutare.config import load_config

    return 2 if load_config(root.parent / "config.yaml").findings.evidence == "v2" else 1


def citation_bound_prompt(root: Path) -> str:
    """Opt-in guidance naming the manifest bound; validation itself is unchanged."""
    from scrutare.config import load_config

    if not load_config(root.parent / "config.yaml").context.line_counts:
        return ""
    return (
        " Each captured repository-context.json entry records line_count, the number of that "
        "file's last line. Lines are numbered from 1 and a final newline does not begin "
        "another line, so end_line may never exceed line_count."
    )


def citation_text(root: Path, manifest: dict[str, Any], citation: Citation) -> str:
    """Return only the captured file bound to this exact reference."""
    from scrutare.engine.repository_context import regular

    entry = next(
        (
            entry
            for entry in manifest["entries"]
            if entry["side"] == citation.side and entry["path"] == citation.path
        ),
        None,
    )
    if manifest["revisions"].get(citation.side, {}).get("sha") != citation.revision:
        raise CitationValidationError("revision_mismatch")
    if entry is None or entry["status"] != "captured":
        raise CitationValidationError("path_not_captured")
    artifact = entry["artifact"]
    if not isinstance(artifact, str) or Path(artifact).name != artifact:
        raise CitationValidationError("content_hash_mismatch")
    content = regular(root / artifact)
    if (
        entry["revision"] != citation.revision
        or entry["sha256"] != citation.sha256
        or sha256(content).hexdigest() != citation.sha256
    ):
        raise CitationValidationError("content_hash_mismatch")
    text = content.decode("utf-8")
    line_count = content.count(b"\n") + int(bool(content) and not content.endswith(b"\n"))
    if citation.end_line > line_count:
        raise CitationValidationError("line_range_outside_capture")
    return text


def validate_evidence(finding: Finding, root: Path) -> Finding:
    """Refuse unsupported references; successful identity checks do not prove the claim."""
    from scrutare.engine.repository_context import MANIFEST
    from scrutare.engine.review_inputs import _read_json

    if finding.evidence is None:
        return finding
    manifest = _read_json(root / MANIFEST)
    citations = []
    evidence = finding.evidence
    matches: dict[tuple[int, str], int | None] = {}
    for number, citation in enumerate(evidence.citations, 1):
        text = citation_text(root, manifest, citation)
        citations.append(replace(citation, validation="valid", validation_reason=None))
        if (isinstance(evidence, TracedEvidence)
                and citation.end_line - citation.start_line < MAX_ANCHOR_LINES):
            lines = text.split("\n")[citation.start_line - 1:citation.end_line]
            for line, raw in enumerate(lines, citation.start_line):
                key = number, raw.strip()
                # A repeated line in the quoted range cannot identify a unique step.
                matches[key] = None if key in matches else line
    if isinstance(evidence, TracedEvidence):
        path = tuple(replace(s, matched_line=matches.get((s.citation, s.statement.strip())))
                     for s in evidence.failure_path)
        return replace(finding, evidence=replace(evidence, citations=tuple(citations),
                                                 failure_path=path))
    return replace(finding, evidence=replace(evidence, citations=tuple(citations)))
