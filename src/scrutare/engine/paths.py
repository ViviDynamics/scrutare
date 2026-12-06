"""Pure changed-file validation and case-sensitive POSIX path selection."""

from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase

from scrutare.config import DOCS_PATTERNS, ConfigError, PathSettings
from scrutare.findings.models import FindingError, _path

_STATUSES = ("added", "removed", "modified", "renamed", "copied", "changed", "unchanged")


@dataclass(frozen=True)
class ChangedFile:
    """Minimal immutable API file identity, without patch or discussion content."""

    filename: str
    status: str
    previous_filename: str | None = None

    def __post_init__(self) -> None:
        _path(self.filename, "files.filename")
        if not isinstance(self.status, str) or self.status not in _STATUSES:
            raise FindingError("files.status: expected a known GitHub file status")
        if self.previous_filename is not None:
            _path(self.previous_filename, "files.previous_filename")


def _unique(files: tuple[ChangedFile, ...]) -> None:
    seen: set[str] = set()
    for file in files:
        if not isinstance(file, ChangedFile):
            raise FindingError("files: expected ChangedFile records")
        if file.filename in seen:
            raise FindingError("files.filename: duplicate file")
        seen.add(file.filename)


def parse_changed_files(data: object) -> tuple[ChangedFile, ...]:
    """Project a GitHub files array into validated, independent file records."""
    if not isinstance(data, list):
        raise FindingError("files: expected a list")
    files: list[ChangedFile] = []
    for record in data:
        if not isinstance(record, Mapping):
            raise FindingError("files: expected file mappings")
        filename = _path(record.get("filename"), "files.filename")
        status = record.get("status")
        if not isinstance(status, str):
            raise FindingError("files.status: expected a known GitHub file status")
        previous = record.get("previous_filename")
        if previous is not None:
            previous = _path(previous, "files.previous_filename")
        files.append(ChangedFile(filename, status, previous))
    result = tuple(files)
    _unique(result)
    return result


def _validate_settings(paths: PathSettings) -> None:
    if not isinstance(paths, PathSettings):
        raise ConfigError("github.paths: expected PathSettings")
    for field, patterns in (("include", paths.include), ("exclude", paths.exclude)):
        if not isinstance(patterns, tuple):
            raise ConfigError(f"github.paths.{field}: expected a tuple")
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ConfigError(f"github.paths.{field}: expected nonempty string patterns")
            try:
                _path(pattern, f"github.paths.{field}")
            except FindingError:
                raise ConfigError(
                    f"github.paths.{field}: expected repository-relative patterns"
                ) from None


def _matches(filename: str, pattern: str) -> bool:
    if "/" not in pattern:
        return fnmatchcase(filename.rsplit("/", 1)[-1], pattern)
    return _matches_path(filename, pattern)


def _matches_path(filename: str, pattern: str) -> bool:
    """Match the whole repository path, one pattern segment per path segment."""
    parts = filename.split("/")
    # Positions in the path reachable after consuming each pattern segment.
    # A complete ** segment may consume any number of directories, including zero.
    positions = {0}
    for segment in pattern.split("/"):
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1)) if positions else set()
        else:
            positions = {i + 1 for i in positions
                         if i < len(parts) and fnmatchcase(parts[i], segment)}
        if not positions:
            return False
    return len(parts) in positions


@dataclass(frozen=True)
class ExcludedFile:
    """A changed file no reviewer sees, why, and how many diff lines it changed.

    `reason` is `not_included` (no include pattern matched), `pattern` (the first exclude
    pattern, in configured order, that matched either identity; `pattern` names it) or
    `generated` (the head's .gitattributes marks it linguist-generated).
    """

    filename: str
    reason: str
    pattern: str | None
    changed_lines: int

    def __post_init__(self) -> None:
        _path(self.filename, "excluded.filename")
        if self.reason not in ("not_included", "pattern", "generated"):
            raise FindingError("excluded.reason: expected not_included, pattern or generated")
        if (self.reason == "pattern") != isinstance(self.pattern, str) or (
                self.pattern is not None and not self.pattern.strip()):
            raise FindingError("excluded.pattern: expected the matching pattern, only for one")
        if type(self.changed_lines) is not int or self.changed_lines < 0:
            raise FindingError("excluded.changed_lines: expected a nonnegative integer")

    def to_dict(self) -> dict[str, object]:
        return {"filename": self.filename, "reason": self.reason, "pattern": self.pattern,
                "changed_lines": self.changed_lines}


def _exclusion(file: ChangedFile, paths: PathSettings, generated: frozenset[str],
               with_code: bool = False) -> tuple[str, str | None] | None:
    """Why a file is left out, or None. `with_code` says the change has code to review."""
    if paths.include and not any(_matches(file.filename, p) for p in paths.include):
        return "not_included", None
    names = tuple(name for name in (file.filename, file.previous_filename) if name is not None)
    matched = tuple(pattern for pattern in paths.exclude
                    if any(_matches(name, pattern) for name in names))
    if matched and not (with_code and paths.review_docs_with_code
                        and all(pattern in DOCS_PATTERNS for pattern in matched)):
        return "pattern", matched[0]
    if any(name in generated for name in names):
        return "generated", None
    return None


def _with_code(files: tuple[ChangedFile, ...], paths: PathSettings,
               generated: frozenset[str]) -> bool:
    """Whether any changed file is reviewed on the exclude list alone (#169).

    Decided from the captured file list and settings only, so a replay reaches the same
    selection. Documentation a change describes is then reviewed with it.
    """
    return paths.review_docs_with_code and any(
        _exclusion(file, paths, generated) is None for file in files)


def _checked(files: tuple[ChangedFile, ...], paths: PathSettings,
             generated: frozenset[str]) -> None:
    _validate_settings(paths)
    if not isinstance(files, tuple):
        raise FindingError("files: expected a tuple")
    if not isinstance(generated, frozenset) or any(
            not isinstance(name, str) for name in generated):
        raise FindingError("generated: expected a frozenset of paths")
    _unique(files)


def select_changed_files(
    files: tuple[ChangedFile, ...], paths: PathSettings,
    generated: frozenset[str] = frozenset(),
) -> tuple[ChangedFile, ...]:
    """Keep canonical include matches unless either identity is excluded.

    An identity is excluded when an exclude pattern matches it, or when it is in
    `generated`, the paths the head marks linguist-generated. With
    `review_docs_with_code`, a file only documentation patterns match is kept when another
    file is kept on the exclude list alone.
    """
    _checked(files, paths, generated)
    with_code = _with_code(files, paths, generated)
    return tuple(file for file in files
                 if _exclusion(file, paths, generated, with_code) is None)


def excluded_changed_files(
    files: tuple[ChangedFile, ...], paths: PathSettings,
    generated: frozenset[str] = frozenset(), changed_lines: dict[str, int] | None = None,
) -> tuple[ExcludedFile, ...]:
    """Every changed file selection leaves out, in canonical order, with its reason."""
    _checked(files, paths, generated)
    counts = changed_lines or {}
    with_code = _with_code(files, paths, generated)
    result = []
    for file in files:
        exclusion = _exclusion(file, paths, generated, with_code)
        if exclusion is not None:
            result.append(ExcludedFile(file.filename, exclusion[0], exclusion[1],
                                       counts.get(file.filename, 0)))
    return tuple(result)


def count_changed_lines(section: bytes) -> int:
    """Added plus removed lines of one file's diff section; 0 for a binary or mode change."""
    count = 0
    in_hunk = False
    for line in section.split(b"\n"):
        if line.startswith(b"@@"):
            in_hunk = True
        elif in_hunk and line[:1] in (b"+", b"-"):
            count += 1
    return count


_GENERATED_ON = ("linguist-generated", "linguist-generated=true")
_GENERATED_OFF = ("-linguist-generated", "linguist-generated=false", "!linguist-generated")


def generated_rules(text: str) -> tuple[tuple[str, bool], ...]:
    """The linguist-generated rules of one root .gitattributes, in file order.

    Each rule is a pattern and whether it sets (True) or unsets (False) the attribute.
    Comments, macro definitions and quoted patterns are skipped, as are patterns ending in
    `/`, which git matches only against directories and so never against a file.
    """
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "[attr]", '"')):
            continue
        pattern, *attributes = line.split()
        value = None
        for attribute in attributes:
            if attribute in _GENERATED_ON:
                value = True
            elif attribute in _GENERATED_OFF:
                value = False
        if value is None or pattern.endswith("/") or not pattern.strip("/"):
            continue
        rules.append((pattern, value))
    return tuple(rules)


def _attribute_matches(filename: str, pattern: str) -> bool:
    # A leading slash anchors a pattern to the root, as any inner slash does.
    if pattern.startswith("/"):
        return _matches_path(filename, pattern[1:])
    return _matches(filename, pattern)


def is_generated(filename: str, rules: tuple[tuple[str, bool], ...]) -> bool:
    """Whether the last rule that matches the path sets linguist-generated."""
    state = False
    for pattern, value in rules:
        if _attribute_matches(filename, pattern):
            state = value
    return state
