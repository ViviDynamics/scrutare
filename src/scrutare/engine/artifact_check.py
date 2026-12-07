"""Deterministic check for committed binaries, generated output and runtime state (#195).

The check runs before the panel, reads only the captured file list and patch, and spends no
tokens. Each flagged file becomes one file-level finding with the `consistency` category,
anchored on line 1 of the head side. Its record, `artifact-check.json`, holds the patterns
and finding text it used, so replay rebuilds the same findings from the capture.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scrutare.config import ArtifactSettings, ReviewConfig
from scrutare.engine.paths import ChangedFile, _matches, parse_changed_files
from scrutare.findings import MergedFinding, parse_diff_sections
from scrutare.findings.artifacts import write_verdict
from scrutare.findings.models import Anchor, Finding
from scrutare.findings.verdict import CHECK_PERSONA, Verdict

if TYPE_CHECKING:
    from scrutare.engine.panel import PanelResult

ARTIFACT_CHECK_FILE = "artifact-check.json"

# Path patterns (the github.paths rules: a pattern without a slash matches the file name at
# any depth) for files that running the code or its tests usually writes, and what each
# looks like. The first match names the kind.
RUNTIME_PATTERNS: tuple[tuple[str, str], ...] = (
    ("*.db", "a database file"),
    ("*.db-*", "a database journal"),
    ("*.sqlite", "a database file"),
    ("*.sqlite3", "a database file"),
    ("*.sqlite-*", "a database journal"),
    ("*.sqlite3-*", "a database journal"),
    ("*.log", "a log file"),
    (".coverage", "coverage output"),
    (".coverage.*", "coverage output"),
    ("coverage.xml", "coverage output"),
    ("lcov.info", "coverage output"),
    ("**/htmlcov/**", "coverage output"),
    ("**/.nyc_output/**", "coverage output"),
    ("**/__pycache__/**", "a bytecode cache"),
    ("*.pyc", "a bytecode cache"),
    ("*.pyo", "a bytecode cache"),
    ("**/.pytest_cache/**", "a tool cache"),
    ("**/.mypy_cache/**", "a tool cache"),
    ("**/.ruff_cache/**", "a tool cache"),
    ("**/.tox/**", "a tool environment"),
    ("**/.venv/**", "a virtual environment"),
    ("**/node_modules/**", "installed dependencies"),
    ("**/build/**", "build output"),
    ("**/dist/**", "build output"),
    ("**/*.egg-info/**", "build output"),
    (".DS_Store", "operating system metadata"),
    ("Thumbs.db", "operating system metadata"),
)

# A deleted file is the cure, not the problem; every other status still commits the path.
_CHECKED = ("added", "modified", "renamed", "copied", "changed")
_BINARY = re.compile(rb"^(?:Binary files .* differ|GIT binary patch)$", re.MULTILINE)


class ArtifactCheckError(ValueError):
    """The recorded check disagrees with the capture, or cannot be read or written."""


def _encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def _binary_sections(diff: bytes) -> frozenset[str]:
    return frozenset(section.file for section in parse_diff_sections(diff)
                     if section.new_path is not None and _BINARY.search(section.data))


def _texts(binary: bool, kind: str | None, pattern: str | None) -> tuple[str, str]:
    if kind is not None:
        problem = (f"This file looks like {kind} (it matches {pattern}). Such files are "
                   "usually written by running the code or its tests and committed by accident.")
    else:
        problem = ("This change commits a binary file. No reviewer can read it, and binary "
                   "files are often build output or runtime state committed by accident.")
    reason = ("Deterministic artifact check: "
              + ("the diff shows no lines for this binary file. " if binary else "")
              + "If the file is meant to be in the repository, list its path under "
              "findings.artifacts.allow; otherwise remove it from the change and ignore it.")
    return problem, reason


def flag_files(files: tuple[ChangedFile, ...], binary: frozenset[str],
               settings: ArtifactSettings,
               patterns: tuple[tuple[str, str], ...] = RUNTIME_PATTERNS) -> list[dict[str, Any]]:
    """The changed files the check flags, sorted by path. Pure, so replay recomputes it."""
    flagged = []
    for file in sorted(files, key=lambda file: file.filename):
        if file.status not in _CHECKED or any(
                _matches(file.filename, pattern) for pattern in settings.allow):
            continue
        match = next(((pattern, kind) for pattern, kind in patterns
                      if _matches(file.filename, pattern)), None)
        is_binary = file.filename in binary
        if match is None and not is_binary:
            continue
        pattern, kind = match if match is not None else (None, None)
        problem, reason = _texts(is_binary, kind, pattern)
        flagged.append({"file": file.filename, "status": file.status, "binary": is_binary,
                        "pattern": pattern, "kind": kind, "problem": problem, "reason": reason})
    return flagged


def _read(path: Path) -> bytes:
    # A regular file only: never a leaf symlink, and never blocking on a FIFO.
    from scrutare.replay.artifacts import read_artifact
    return read_artifact(path)


def _document(run_dir: Path, settings: ArtifactSettings,
              patterns: tuple[tuple[str, str], ...] = RUNTIME_PATTERNS) -> dict[str, Any]:
    files = parse_changed_files(json.loads(_read(run_dir / "files.json")))
    binary = _binary_sections(_read(run_dir / "diff.patch"))
    return {"schema_version": 1, "settings": settings.record(),
            "patterns": [list(entry) for entry in patterns], "checked_files": len(files),
            "flagged": flag_files(files, binary, settings, patterns)}


def check_findings(document: Mapping[str, Any]) -> tuple[MergedFinding, ...]:
    """One file-level finding per flagged file, on line 1 of its head side."""
    groups = []
    for entry in document["flagged"]:
        finding = Finding(Anchor(entry["file"], 1, "RIGHT"), "consistency", entry["problem"],
                          entry["reason"], CHECK_PERSONA)
        groups.append(MergedFinding(finding.anchor, finding.problem, (finding,)))
    return tuple(groups)


def _recorded_patterns(document: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(document, dict) or not isinstance(document.get("patterns"), list):
        raise ValueError
    patterns = []
    for entry in document["patterns"]:
        if (not isinstance(entry, list) or len(entry) != 2
                or not all(isinstance(item, str) and item for item in entry)):
            raise ValueError
        patterns.append((entry[0], entry[1]))
    return tuple(patterns)


def verify_artifact_check(run_dir: Path, config: ReviewConfig) -> tuple[MergedFinding, ...]:
    """The recorded check's findings, after recomputing it from the capture it names.

    Recomputed with the patterns the record names, so a later release that changes the
    default patterns still replays an earlier run. No record means the check did not run
    (it was off, or the run predates it): no findings.
    """
    path = run_dir / ARTIFACT_CHECK_FILE
    if not path.exists() and not path.is_symlink():
        return ()
    try:
        raw = _read(path)
        document = json.loads(raw)
        expected = _document(run_dir, config.findings.artifacts, _recorded_patterns(document))
        if raw != _encoded(expected):
            raise ValueError
        return check_findings(expected)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ArtifactCheckError(
            "The recorded artifact check disagrees with the capture; inspect the run.") from None


def record_artifact_check(run_dir: Path, config: ReviewConfig) -> tuple[MergedFinding, ...]:
    """Run the check once and record it, or verify the record a run already holds."""
    if not config.findings.artifacts.enabled:
        return ()
    path = run_dir / ARTIFACT_CHECK_FILE
    if path.exists() or path.is_symlink():
        return verify_artifact_check(run_dir, config)
    try:
        document = _document(run_dir, config.findings.artifacts)
        with path.open("xb") as stream:
            stream.write(_encoded(document))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ArtifactCheckError(
            "Cannot record the artifact check; inspect the captured run.") from None
    return check_findings(document)


def with_checks(verdict: Verdict, checks: tuple[MergedFinding, ...]) -> Verdict:
    """The verdict carrying the check's findings; unchanged when there are none."""
    if not checks or verdict.checks == checks:
        return verdict
    return replace(verdict, checks=checks)


def apply_artifact_check(result: PanelResult, config: ReviewConfig) -> PanelResult:
    """Add the check's findings to a strategy's verdict and reinstall its verdict.json.

    A strategy installs its verdict from model findings alone; the check's findings join it
    here, once, for every strategy. Without a verdict, or without any flagged file, the
    result and every artifact stay exactly as the strategy left them.
    """
    if result.verdict is None:
        return result
    checks = record_artifact_check(result.run_dir, config)
    verdict = with_checks(result.verdict, checks)
    if verdict is result.verdict:
        return result
    write_verdict(result.run_dir, verdict)
    return replace(result, verdict=verdict)
