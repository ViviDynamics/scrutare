"""Strict readers for captured evidence, without ambient review execution."""

import json
import math
import os
import stat
from pathlib import Path
from typing import Any, cast

from scrutare.config import CATEGORIES, Category, ConfigError, Strategy, VerdictSettings
from scrutare.findings.dedupe import GROUPINGS, Grouping, MergedFinding
from scrutare.findings.models import Anchor, FindingError, Side, parse_finding
from scrutare.findings.verdict import CHECK_PERSONAS, Degradation, Exhaustion, MissingPersona
from scrutare.replay.models import AuditIssue, CapturedPolicy, ReplayError, SavedVerdict

_GROUP_FIELDS = ("file", "line", "side", "problem", "categories", "personas", "reasons", "sources")
_SOURCE_FIELDS = ("file", "line", "side", "category", "problem", "reason", "persona")
_ARTIFACT_NAMES = (
    "findings.json", "config.json", "verdict.json", "posting.json", "escalation.json",
    "reviewer-request.json", "metadata.json",
)


def _artifact_name(name: str) -> str:
    return name if name in _ARTIFACT_NAMES else "artifact"


def read_artifact(path: Path) -> bytes:
    """Read a regular file without following a leaf symlink or blocking on a FIFO."""
    artifact = _artifact_name(path.name)
    try:
        inspected = path.lstat()
        if not stat.S_ISREG(inspected.st_mode):
            raise ValueError
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or (opened.st_dev, opened.st_ino) != (inspected.st_dev, inspected.st_ino)):
                raise ValueError
            return stream.read()
    except (OSError, ValueError):
        raise ReplayError(f"{artifact}: cannot read regular artifact file") from None


def _check_nesting(text: str) -> None:
    """Bound JSON container depth to 128 before version-dependent decoding."""
    depth = 0
    quoted = False
    escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > 128:
                raise ValueError
        elif char in "]}":
            depth -= 1


def decode_artifact(data: bytes, *, artifact: str) -> object:
    """Decode strict UTF-8 JSON, rejecting ambiguous objects and invalid text."""
    artifact = _artifact_name(artifact)

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def constant(value: str) -> object:
        raise ValueError

    try:
        text = data.decode("utf-8")
        _check_nesting(text)
        document: object = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
        pending = [document]
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                item.encode("utf-8")
            elif isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, float) and not math.isfinite(item):
                raise ValueError
        return document
    except (ValueError, RecursionError):
        raise ReplayError(f"{artifact}: invalid or unsupported UTF-8 JSON") from None


def _mapping(data: object, path: str, fields: tuple[str, ...] | None = None) -> dict[str, object]:
    if not isinstance(data, dict):
        raise ReplayError(f"{path}: expected an object")
    if any(not isinstance(key, str) for key in data):
        raise ReplayError(f"{path}: expected string field names")
    if fields is not None:
        if any(key not in fields for key in data):
            raise ReplayError(f"{path}: unknown field")
        for field in fields:
            if field not in data:
                raise ReplayError(f"{path}.{field}: required field")
    return cast(dict[str, object], data)


def _array(data: object, path: str) -> list[object]:
    if not isinstance(data, list):
        raise ReplayError(f"{path}: expected an array")
    return cast(list[object], data)


def _strings(data: object, path: str, *, categories: bool = False) -> list[str]:
    items = _array(data, path)
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item.strip():
            raise ReplayError(f"{path}[{index}]: expected a nonempty string")
        if categories and item not in CATEGORIES:
            raise ReplayError(f"{path}[{index}]: expected a known category")
    return cast(list[str], items)


def parse_findings(
    data: object, *, evidence_version: int = 1, grouping: Grouping = "exact",
) -> tuple[tuple[MergedFinding, ...], tuple[AuditIssue, ...]]:
    """Reconstruct ordered groups from sources, checking redundant summaries."""
    groups = []
    issues = []
    for index, item in enumerate(_array(data, "findings")):
        path = f"findings[{index}]"
        group = _mapping(item, path, _GROUP_FIELDS)
        sources = []
        for source_index, source_data in enumerate(_array(group["sources"], f"{path}.sources")):
            source_path = f"{path}.sources[{source_index}]"
            source = _mapping(source_data, source_path,
                              _SOURCE_FIELDS + (("evidence", "candidate_id")
                              if evidence_version == 2 else ()))
            try:
                sources.append(parse_finding(
                    {key: value for key, value in source.items() if key != "persona"},
                    persona=cast(str, source["persona"]),
                    evidence_version=evidence_version, artifact=True,
                ))
            except FindingError as error:
                raise ReplayError(f"{source_path}.{error}") from None
        try:
            merged = MergedFinding(
                Anchor(cast(str, group["file"]), cast(int, group["line"]),
                       cast(Side, group["side"])),
                cast(str, group["problem"]), tuple(sources), grouping,
            )
        except FindingError as error:
            raise ReplayError(f"{path}.{error}") from None
        for field in ("categories", "personas", "reasons"):
            summary = _strings(group[field], f"{path}.{field}", categories=field == "categories")
            if summary != list(getattr(merged, field)):
                issues.append(AuditIssue("findings_summary_disagrees", f"{path}.{field}",
                                         "difference"))
        groups.append(merged)
    return tuple(groups), tuple(issues)


def _settings(data: object, path: str) -> VerdictSettings:
    document = _mapping(data, path)
    blocking = _strings(document.get("blocking_categories"), f"{path}.blocking_categories",
                        categories=True)
    advisory = _strings(document.get("advisory_categories"), f"{path}.advisory_categories",
                        categories=True)
    try:
        return VerdictSettings(cast(tuple[Category, ...], tuple(blocking)),
                               cast(tuple[Category, ...], tuple(advisory)),
                               cast(bool, document.get("require_anchor_evidence", False)),
                               cast(bool, document.get("require_failure_path", False)),
                               cast(bool, document.get("require_statement_quotes", False)),
                               cast(bool, document.get("escalate_dropped_blockers", False)),
                               cast(bool, document.get("require_verified_examples", False)))
    except ConfigError:
        raise ReplayError(
            f"{path}: expected a complete category partition without duplicates"
        ) from None


def _strategy(data: object, path: str) -> Strategy:
    if not isinstance(data, str) or data not in ("panel", "iterative", "debate"):
        raise ReplayError(f"{path}: expected a known strategy")
    return cast(Strategy, data)


def _positive(data: object, path: str) -> int:
    if type(data) is not int or data <= 0:
        raise ReplayError(f"{path}: expected a positive integer")
    return data


def parse_policy(data: object) -> CapturedPolicy:
    """Project deciding fields while retaining unrelated captured configuration."""
    document = _mapping(data, "config")
    settings = _settings(document.get("verdict"), "config.verdict")
    strategy = (
        _strategy(document["strategy"], "config.strategy") if "strategy" in document else None
    )
    round_limit = None
    if "rounds" in document:
        rounds = _mapping(document["rounds"], "config.rounds")
        if "max" in rounds:
            round_limit = _positive(rounds["max"], "config.rounds.max")
    default = None
    if "operator_defaults" in document:
        # Recorded only when the App operator's default filled the strategy (#110).
        recorded = document["operator_defaults"]
        if (not isinstance(recorded, dict) or set(recorded) != {"strategy"}
                or strategy is None or recorded["strategy"] != strategy):
            raise ReplayError("config.operator_defaults: expected the strategy the run applied")
        default = strategy
    return CapturedPolicy(settings, strategy, round_limit, document, default)


def _exhaustion(data: object) -> Exhaustion:
    path = "verdict.exhaustion"
    document = _mapping(data, path, ("strategy", "rounds_completed", "round_limit", "converged"))
    try:
        return Exhaustion(
            _strategy(document["strategy"], f"{path}.strategy"),
            cast(int, document["rounds_completed"]), cast(int, document["round_limit"]),
            cast(bool, document["converged"]),
        )
    except FindingError as error:
        raise ReplayError(f"verdict.{error}") from None


def parse_saved_verdict(data: bytes, *, evidence_version: int = 1) -> SavedVerdict:
    """Validate the established baseline shape, preserving recorded output fields."""
    raw_document = decode_artifact(data, artifact="verdict.json")
    document = _mapping(raw_document, "verdict")
    fields: tuple[str, ...] = ("schema_version", "verdict", "rule", "config", "findings")
    if "exhaustion" in document:
        fields += ("exhaustion",)
    if "assessment_uncertainty" in document:
        fields += ("assessment_uncertainty",)
    if "degraded" in document:
        fields += ("degraded",)
    if "grouping" in document:
        fields += ("grouping",)
        if document["grouping"] not in GROUPINGS[1:]:
            raise ReplayError("verdict.grouping: expected a concurring rule when recorded")
    if "incomplete_coverage" in document:
        fields += ("incomplete_coverage",)
    if "dropped_blockers" in document:
        fields += ("dropped_blockers",)
    _mapping(document, "verdict", fields)
    if type(document["schema_version"]) is not int or document["schema_version"] not in (1, 2):
        raise ReplayError("verdict.schema_version: expected supported integer version 1")
    if not isinstance(document["verdict"], str) or document["verdict"] not in (
        "approve", "changes_requested", "escalated"
    ):
        raise ReplayError("verdict.verdict: expected a known verdict")
    if not isinstance(document["rule"], str) or document["rule"] not in (
        "any_blocking_finding", "no_blocking_findings", "rounds_exhausted_without_convergence",
        "unresolved_semantic_assessment", "phase_overrun_fallback", "incomplete_coverage",
        "insufficient_evidence"
    ):
        raise ReplayError("verdict.rule: expected a known rule")
    config = _mapping(document["config"], "verdict.config")
    settings = _settings(config, "verdict.config")
    _mapping(config, "verdict.config", tuple(settings.record()))
    if "dropped_blockers" in document:
        _positive(document["dropped_blockers"], "verdict.dropped_blockers")
        if (not settings.escalate_dropped_blockers or evidence_version != 2
                or document["verdict"] == "approve"):
            raise ReplayError("verdict.dropped_blockers: invalid policy or approval")
    insufficient = document["rule"] == "insufficient_evidence"
    if insufficient and (not settings.require_anchor_evidence or evidence_version != 2
                         or document["verdict"] != "escalated"):
        raise ReplayError("verdict.rule: insufficient_evidence requires v2 evidence policy")
    groups: list[dict[str, object]] = []
    checks: list[dict[str, object]] = []
    for index, item in enumerate(_array(document["findings"], "verdict.findings")):
        path = f"verdict.findings[{index}]"
        group = _mapping(item, path, _GROUP_FIELDS + ("blocking", "blocking_categories"))
        if type(group["blocking"]) is not bool:
            raise ReplayError(f"{path}.blocking: expected a boolean")
        _strings(group["blocking_categories"], f"{path}.blocking_categories", categories=True)
        # The artifact check's findings lead the list and carry no evidence contract.
        is_check = any(group["personas"] == [name] for name in CHECK_PERSONAS)
        if is_check and groups:
            raise ReplayError(f"{path}: check findings precede model findings")
        (checks if is_check else groups).append({key: group[key] for key in _GROUP_FIELDS})
    try:
        if document["schema_version"] != evidence_version:
            raise ReplayError("verdict: evidence version disagrees with schema")
        parse_findings(groups, evidence_version=evidence_version,
                       grouping=cast(Grouping, document.get("grouping", "exact")))
        parse_findings(checks)
    except ReplayError as error:
        raise ReplayError(f"verdict.{error}") from None
    exhaustion = _exhaustion(document["exhaustion"]) if "exhaustion" in document else None
    uncertainty = document.get("assessment_uncertainty")
    if uncertainty is not None:
        assertion = _mapping(uncertainty, "verdict.assessment_uncertainty",
                             ("candidate_ids", "attempts_completed", "attempt_limit"))
        identifiers = _strings(assertion["candidate_ids"], "assessment.candidate_ids")
        if (evidence_version != 2 or not identifiers or len(set(identifiers)) != len(identifiers)
                or type(assertion["attempts_completed"]) is not int
                or assertion["attempts_completed"] != 1
                or type(assertion["attempt_limit"]) is not int
                or assertion["attempt_limit"] != 1):
            raise ReplayError("assessment: invalid uncertainty bound")
    degradation = _degradation(document["degraded"]) if "degraded" in document else None
    if degradation is not None and (evidence_version != 2 or document["verdict"] == "approve"):
        raise ReplayError("verdict.degraded: a degraded fallback is never an approval")
    if (document["rule"] == "phase_overrun_fallback") != (
            degradation is not None and document["verdict"] == "escalated"
            and exhaustion is None and uncertainty is None):
        raise ReplayError("verdict.degraded: the fallback rule requires its degraded record")
    missing, none_finished = (_missing(document["incomplete_coverage"])
                              if "incomplete_coverage" in document else ((), False))
    if missing and document["verdict"] == "approve":
        raise ReplayError("verdict.incomplete_coverage: a review missing a persona never approves")
    if (document["rule"] == "incomplete_coverage") != (
            bool(missing) and document["verdict"] == "escalated" and exhaustion is None
            and uncertainty is None and degradation is None):
        raise ReplayError("verdict.incomplete_coverage: the rule requires its coverage record")
    if exhaustion is None and (
        (document["verdict"] == "escalated" and uncertainty is None and degradation is None
         and not missing and not insufficient)
        or document["rule"] == "rounds_exhausted_without_convergence"
    ):
        raise ReplayError("verdict.exhaustion: explicit recorded exhaustion is required")
    if none_finished and (groups or any(
            entry.kept_findings for entry in missing)):
        raise ReplayError("verdict.incomplete_coverage: none finished, yet findings remain")
    return SavedVerdict(data, document, exhaustion, degradation, missing, none_finished)


def _missing(value: object) -> tuple[tuple[MissingPersona, ...], bool]:
    # Optional keys are recorded only when true, so their absence keeps earlier bytes.
    record = _mapping(value, "verdict.incomplete_coverage",
                      ("personas", "none_finished") if isinstance(value, dict)
                      and "none_finished" in value else ("personas",))
    none_finished = record.get("none_finished", False)
    if "none_finished" in record and none_finished is not True:
        raise ReplayError("verdict.incomplete_coverage.none_finished: expected true when recorded")
    entries = []
    for index, item in enumerate(_array(record["personas"], "verdict.incomplete_coverage")):
        fields: tuple[str, ...] = ("persona", "status", "reason")
        if isinstance(item, dict) and "kept_findings" in item:
            fields += ("kept_findings",)
            if item["kept_findings"] is not True:
                raise ReplayError(
                    f"verdict.incomplete_coverage[{index}].kept_findings: expected true")
        if isinstance(item, dict) and "files" in item:
            fields += ("files",)
            files = _array(item["files"], f"verdict.incomplete_coverage[{index}].files")
            if not files:
                raise ReplayError("verdict.incomplete_coverage.files: expected nonempty paths")
            item = {**item, "files": tuple(files)}
        entry = _mapping(item, f"verdict.incomplete_coverage[{index}]", fields)
        try:
            entries.append(MissingPersona(**cast(dict[str, Any], entry)))
        except FindingError as error:
            raise ReplayError(f"verdict.{error}") from None
    if not entries or len({entry.persona for entry in entries}) != len(entries):
        raise ReplayError("verdict.incomplete_coverage: expected distinct personas")
    return tuple(entries), none_finished is True


def _degradation(value: object) -> Degradation:
    record = _mapping(value, "verdict.degraded", (
        "phase", "round", "allowance_tokens", "grant_tokens", "usage_tokens", "overrun_tokens",
        "fallback_stage"))
    try:
        return Degradation(**cast(dict[str, Any], record))
    except FindingError as error:
        raise ReplayError(f"verdict.{error}") from None


def validate_exhaustion(saved: SavedVerdict, policy: CapturedPolicy) -> Exhaustion | None:
    """Check an explicit recorded bound assertion against the captured policy."""
    exhaustion = saved.exhaustion
    if exhaustion is None:
        return None
    if policy.strategy != exhaustion.strategy:
        raise ReplayError("config.strategy: must match recorded exhaustion strategy")
    if policy.round_limit != exhaustion.round_limit:
        raise ReplayError("config.rounds.max: must match recorded exhaustion bound")
    return exhaustion
