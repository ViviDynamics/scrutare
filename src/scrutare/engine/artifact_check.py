"""Record deterministic checks before the panel and reproduce them during replay.

The artifact check uses the captured file list and patch. Targeted mode also
checks selected added lines against the captured head sources. Both kinds
stay outside model inputs and share a single immutable check record.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scrutare.config import ArtifactSettings, ReviewConfig
from scrutare.engine.paths import ChangedFile, _matches, parse_changed_files
from scrutare.findings import MergedFinding, parse_diff_sections
from scrutare.findings.artifacts import write_verdict
from scrutare.findings.models import Anchor, Finding
from scrutare.findings.verdict import CHECK_PERSONA, CODE_CHECK_PERSONA, Verdict

if TYPE_CHECKING:
    from scrutare.engine.panel import PanelResult

ARTIFACT_CHECK_FILE = "artifact-check.json"

# Patterns for files that running the code or its tests usually writes, and what each
# looks like; the first match names the kind. A pattern without a slash matches the file
# name at any depth (the github.paths rule). A pattern ending in a slash matches a
# directory: some directory component of the path, with the file somewhere beneath it, so
# a file that is itself named `build` (a script, say) never matches `build/`.
RUNTIME_PATTERNS: tuple[tuple[str, str], ...] = (
    ("Thumbs.db", "operating system metadata"),
    (".DS_Store", "operating system metadata"),
    ("*.db", "a database file"),
    ("*.sqlite", "a database file"),
    ("*.sqlite3", "a database file"),
    ("*.db-journal", "a database journal"),
    ("*.db-wal", "a database journal"),
    ("*.db-shm", "a database journal"),
    ("*.sqlite-journal", "a database journal"),
    ("*.sqlite-wal", "a database journal"),
    ("*.sqlite-shm", "a database journal"),
    ("*.sqlite3-journal", "a database journal"),
    ("*.sqlite3-wal", "a database journal"),
    ("*.sqlite3-shm", "a database journal"),
    ("*.log", "a log file"),
    (".coverage", "coverage output"),
    (".coverage.*", "coverage output"),
    ("coverage.xml", "coverage output"),
    ("lcov.info", "coverage output"),
    ("htmlcov/", "coverage output"),
    (".nyc_output/", "coverage output"),
    ("__pycache__/", "a bytecode cache"),
    ("*.pyc", "a bytecode cache"),
    ("*.pyo", "a bytecode cache"),
    (".pytest_cache/", "a tool cache"),
    (".mypy_cache/", "a tool cache"),
    (".ruff_cache/", "a tool cache"),
    (".tox/", "a tool environment"),
    (".venv/", "a virtual environment"),
    ("node_modules/", "installed dependencies"),
    ("*.egg-info/", "build output"),
    ("build/", "build output"),
    ("dist/", "build output"),
)

# Source a `build/` or `dist/` directory can hold on purpose (build scripts, a package
# named build): such a file under one is not taken for build output.
_SOURCE_SUFFIXES = (
    ".py", ".pyi", ".go", ".rs", ".java", ".kt", ".scala", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".sh", ".bash", ".ts", ".tsx", ".jsx", ".gradle", ".mk",
)


def matches_artifact(path: str, pattern: str, kind: str) -> bool:
    """Whether a changed path matches one runtime pattern (see RUNTIME_PATTERNS)."""
    if not pattern.endswith("/"):
        return _matches(path, pattern)
    directories = path.split("/")[:-1]
    if not any(fnmatchcase(part, pattern[:-1]) for part in directories):
        return False
    return kind != "build output" or pattern == "*.egg-info/" or not path.endswith(
        _SOURCE_SUFFIXES)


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
               patterns: tuple[tuple[str, str], ...] = RUNTIME_PATTERNS,
               generated: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """The changed files the check flags, sorted by path. Pure, so replay recomputes it.

    A file the head's .gitattributes marks linguist-generated is committed generated
    output the repository declared on purpose, so it is never flagged.
    """
    flagged = []
    for file in sorted(files, key=lambda file: file.filename):
        if file.status not in _CHECKED or file.filename in generated or any(
                _matches(file.filename, pattern) for pattern in settings.allow):
            continue
        match = next(((pattern, kind) for pattern, kind in patterns
                      if matches_artifact(file.filename, pattern, kind)), None)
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


def _document(run_dir: Path, config: ReviewConfig,
              patterns: tuple[tuple[str, str], ...] = RUNTIME_PATTERNS) -> dict[str, Any]:
    files = parse_changed_files(json.loads(_read(run_dir / "files.json")))
    binary = _binary_sections(_read(run_dir / "diff.patch"))
    from scrutare.engine.attributes import generated_files
    generated = generated_files(run_dir, config, files)
    settings = config.findings.artifacts
    document: dict[str, Any] = {
        "schema_version": 1, "settings": settings.record(),
        "patterns": [list(entry) for entry in patterns], "checked_files": len(files),
        "flagged": flag_files(files, binary, settings, patterns, generated)
        if settings.enabled else []}
    if config.inspection.targeted:
        from scrutare.engine.code_checks import additions, check_code
        from scrutare.engine.repository_context import MANIFEST, context_contents
        contents = context_contents(run_dir, config)
        entries = json.loads(contents[MANIFEST])["entries"]
        heads = {e["path"]: contents[e["artifact"]].decode("utf-8") for e in entries
                 if e["side"] == "head" and e["status"] == "captured"}
        selected = {e["path"] for e in entries if e["side"] == "head" and e["eligible"]}
        changes = additions(_read(run_dir / "diff.patch"), selected)
        bases = {}
        if config.inspection.generated_shell_checks:
            bases = {e["path"]: contents[e["artifact"]].decode("utf-8") for e in entries
                     if e["side"] == "base" and e["status"] == "captured"
                     and e["eligible"] and e["path"] in changes and e["path"].endswith(".py")}
        document["code"] = {"version": 1, "flagged": check_code(changes, heads, bases=bases)}
    return document


def check_findings(document: Mapping[str, Any]) -> tuple[MergedFinding, ...]:
    """Whole-file checks precede the code checks anchored to selected additions."""
    groups = []
    for entry in document["flagged"]:
        finding = Finding(Anchor(entry["file"], 1, "RIGHT"), "consistency", entry["problem"],
                          entry["reason"], CHECK_PERSONA)
        groups.append(MergedFinding(finding.anchor, finding.problem, (finding,)))
    for entry in document.get("code", {}).get("flagged", []):
        finding = Finding(Anchor(entry["file"], entry["line"], "RIGHT"), "correctness",
                          entry["problem"], entry["reason"], CODE_CHECK_PERSONA)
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
    default patterns still replays an earlier run. Only targeted runs require a record.
    """
    path = run_dir / ARTIFACT_CHECK_FILE
    if not path.exists() and not path.is_symlink():
        if config.inspection.targeted:
            raise ArtifactCheckError("Missing targeted review checks.")
        return ()
    try:
        raw = _read(path)
        document = json.loads(raw)
        expected = _document(run_dir, config, _recorded_patterns(document))
        if raw != _encoded(expected):
            raise ValueError
        return check_findings(expected)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ArtifactCheckError(
            "The recorded artifact check disagrees with the capture; inspect the run.") from None


def record_artifact_check(run_dir: Path, config: ReviewConfig) -> tuple[MergedFinding, ...]:
    """Run the check once and record it, or verify the record a run already holds."""
    if not config.findings.artifacts.enabled and not config.inspection.targeted:
        return ()
    path = run_dir / ARTIFACT_CHECK_FILE
    if path.exists() or path.is_symlink():
        return verify_artifact_check(run_dir, config)
    try:
        document = _document(run_dir, config)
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
