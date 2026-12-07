"""Cross-reference context: unchanged files that enumerate a new name's siblings (#195).

A change that adds an environment variable, a configuration key, a packaged file or a
command-line flag is often incomplete in a file it did not touch: an allowlist of
environment names, a release script's staging glob, a schema list, a documentation table.
The diff alone cannot show that file. This module finds such files deterministically:

1. Names. From added diff lines, by fixed rules (see `extract_names`). A name is new when
   it appears on no removed or context line of the diff. Its siblings are the names of
   the same kind on the other lines of the hunk that adds it.
2. Search. The head tree is listed through the bounded tree reads repository context
   already uses, and unchanged text files are read in a fixed order, within count and
   byte caps. A file qualifies for a name when it mentions enough of the name's siblings
   (two, or one for a packaged file, or every sibling when there are fewer) and never
   the name itself.
3. Record. `cross-reference.json` keeps the names, the search's bounds and counts, and
   for at most `max_files` files a bounded excerpt of the lines that mention siblings.
   The excerpted files also join repository context as `cross_reference` candidates,
   so reviewers may read and cite them whole.

Preparation recomputes the names from the captured diff and checks every excerpt against
the captured head content, so replay sees exactly what the reviewers saw.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path
from typing import Any

from scrutare.config import ReviewConfig
from scrutare.engine.paths import _matches, parse_changed_files
from scrutare.findings import parse_diff_sections

CROSS_REFERENCE_FILE = "cross-reference.json"
# A quoted line longer than this is cut, and marked cut.
LINE_CHARACTERS = 300
# Lines of context either side of a line that mentions a sibling.
WINDOW = 2

# Directories never searched: dependencies, build output, caches and version control.
_SKIPPED_DIRECTORIES = frozenset((
    ".git", "node_modules", "vendor", "dist", "build", "__pycache__", ".venv", "venv",
    ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "htmlcov", "coverage",
))
_TEXT_SUFFIXES = frozenset((
    ".py", ".pyi", ".sh", ".bash", ".zsh", ".yaml", ".yml", ".toml", ".json", ".ini",
    ".cfg", ".conf", ".env", ".md", ".rst", ".txt", ".js", ".mjs", ".cjs", ".ts", ".tsx",
    ".jsx", ".go", ".rs", ".rb", ".java", ".kt", ".cs", ".php", ".swift", ".tf", ".hcl",
    ".mk", ".example", ".sample", ".tmpl", ".j2", ".service", ".properties", ".xml",
))
_TEXT_NAMES = frozenset((
    "Dockerfile", "Makefile", "Justfile", "Procfile", "Containerfile", ".dockerignore",
    ".gitignore", ".env.example", "MANIFEST.in", "Gemfile", "Rakefile",
))
_CONFIG_SUFFIXES = (".yaml", ".yml", ".toml", ".json", ".ini", ".cfg")
_PACKAGING_NAMES = frozenset(("pyproject.toml", "setup.cfg", "setup.py", "MANIFEST.in"))

_ENV = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])")
_ENV_CONTEXT = re.compile(r"environ|getenv|\benv\b|\bENV\b|\bexport\s|\$\{?[A-Z_]|[\"'][A-Z]"
                          r"|^\s*-?\s*[A-Z][A-Z0-9_]*\s*[=:]")
_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?![\w-])")
_KEY = re.compile(r"^\s*-?\s*[\"']?([A-Za-z_][A-Za-z0-9_.-]*)[\"']?\s*[:=]")
_FILE = re.compile(r"(?<![\w./*-])[\w.-]+(?:/[\w.-]+)*\.[A-Za-z][A-Za-z0-9]*(?![\w./*-])")
_FILE_LIKE = re.compile(r"(?:/|\.(?:[A-Za-z][A-Za-z0-9]*)$)")
_KINDS = ("environment_variable", "configuration_key", "packaged_file", "command_line_flag")


def _encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def _text_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (name in _TEXT_NAMES or name.startswith("Dockerfile")
            or any(name.endswith(suffix) for suffix in _TEXT_SUFFIXES))


def _hunks(data: bytes) -> list[list[str]]:
    """The lines of each hunk, prefix kept, decoded leniently (names are ASCII)."""
    hunks: list[list[str]] = []
    for raw in data.decode("utf-8", "replace").splitlines():
        if raw.startswith("@@ "):
            hunks.append([])
        elif hunks and raw[:1] in ("+", "-", " "):
            hunks[-1].append(raw)
    return hunks


def _stem(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name.lstrip(".") else name


def _tokens(kind: str, line: str, path: str) -> list[str]:
    if kind == "environment_variable":
        return [token for token in _ENV.findall(line) if len(token) >= 5]
    if kind == "command_line_flag":
        return [token for token in _FLAG.findall(line) if len(token) >= 4]
    if kind == "configuration_key":
        if not path.endswith(_CONFIG_SUFFIXES) or line.lstrip().startswith("["):
            return []
        match = _KEY.match(line)
        return ([match.group(1)] if match and len(match.group(1)) >= 3
                and _FILE_LIKE.search(match.group(1)) is None else [])
    if path.rsplit("/", 1)[-1] not in _PACKAGING_NAMES:
        return []
    return [token for token in _FILE.findall(line) if not token.replace(".", "").isdigit()]


def _terms(kind: str, names: Iterable[str]) -> list[str]:
    """What a file must mention: a packaged file by its base name without the extension."""
    if kind != "packaged_file":
        return sorted(set(names))
    return sorted({_stem(name) for name in names if len(_stem(name)) >= 3})


def extract_names(diff: bytes, *, limit: int) -> tuple[list[dict[str, Any]], int]:
    """The new names the diff adds, in diff order, and how many more the limit left out."""
    sections = [section for section in parse_diff_sections(diff)
                if section.new_path is not None]
    existing: dict[str, set[str]] = {kind: set() for kind in _KINDS}
    for section in sections:
        for hunk in _hunks(section.data):
            for line in hunk:
                if line[0] != "+":
                    for kind in _KINDS:
                        existing[kind].update(_tokens(kind, line[1:], section.file))
    names: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for section in sections:
        for hunk in _hunks(section.data):
            for kind in _KINDS:
                found = {token: [token] for line in hunk for token in _tokens(
                    kind, line[1:], section.file)}
                for line in hunk:
                    if line[0] != "+" or (kind == "environment_variable"
                                          and _ENV_CONTEXT.search(line[1:]) is None):
                        continue
                    for token in _tokens(kind, line[1:], section.file):
                        terms = _terms(kind, [token])
                        # A packaged file and its target path share one base name.
                        key = (kind, " ".join(terms) if kind == "packaged_file" else token)
                        if token in existing[kind] or key in seen:
                            continue
                        siblings = [term for term in _terms(kind, (
                            other for other in found if other != token))
                            if term not in terms]
                        if not terms or not siblings:
                            continue
                        seen.add(key)
                        names.append({"kind": kind, "name": token, "file": section.file,
                                      "terms": terms, "siblings": siblings})
    return names[:limit], max(0, len(names) - limit)


def _pattern(kind: str, term: str) -> re.Pattern[str]:
    if kind == "command_line_flag":
        return re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])")
    if kind == "packaged_file":
        return re.compile(rf"(?<![\w-]){re.escape(term)}")
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(term)}(?![A-Za-z0-9_])")


def _needed(name: dict[str, Any]) -> int:
    return min(1 if name["kind"] == "packaged_file" else 2, len(name["siblings"]))


def _lines(data: bytes) -> list[str]:
    """Citeable lines: LF separated, and a final newline starts no further line."""
    text = data.decode("utf-8")
    return text[:-1].split("\n") if text.endswith("\n") else text.split("\n") if text else []


def _excerpt(lines: list[str], terms: list[re.Pattern[str]], limit: int
             ) -> tuple[list[dict[str, Any]], bool]:
    """Windows around every line that mentions a sibling, merged, within `limit` lines."""
    marked = [index for index, line in enumerate(lines) if any(t.search(line) for t in terms)]
    ranges: list[list[int]] = []
    for index in marked:
        start, end = max(0, index - WINDOW), min(len(lines), index + WINDOW + 1)
        if ranges and start <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([start, end])
    blocks, used, truncated = [], 0, False
    for start, end in ranges:
        if used == limit:
            truncated = True
            break
        stop = min(end, start + limit - used)
        truncated = truncated or stop < end
        blocks.append({"start_line": start + 1,
                       "lines": [line[:LINE_CHARACTERS] for line in lines[start:stop]]})
        used += stop - start
    return blocks, truncated


def search_files(names: list[dict[str, Any]], contents: Iterable[tuple[str, str, bytes]],
                 limit_files: int, limit_lines: int) -> list[dict[str, Any]]:
    """The excerpted files, ranked by siblings found, then path. Pure, given contents."""
    patterns = [([_pattern(name["kind"], term) for term in name["terms"]],
                 [(_pattern(name["kind"], term), term) for term in name["siblings"]])
                for name in names]
    candidates = []
    for path, blob_sha, data in contents:
        text = data.decode("utf-8")
        matched: list[str] = []
        hit: set[str] = set()
        for name, (own, siblings) in zip(names, patterns):
            hits = [term for pattern, term in siblings if pattern.search(text)]
            if len(hits) >= _needed(name) and not any(p.search(text) for p in own):
                matched.append(name["name"])
                hit.update(hits)
        if matched:
            candidates.append((path, blob_sha, data, matched, sorted(hit)))
    candidates.sort(key=lambda item: (-len(item[4]), item[0]))
    files = []
    for path, blob_sha, data, matched, found in candidates[:limit_files]:
        terms = [pattern for name, (_, siblings) in zip(names, patterns)
                 if name["name"] in matched for pattern, term in siblings if term in found]
        blocks, truncated = _excerpt(_lines(data), terms, limit_lines)
        files.append({"path": path, "blob_sha": blob_sha,
                      "sha256": sha256(data).hexdigest(), "names": matched,
                      "siblings_found": found, "excerpt": blocks,
                      "excerpt_truncated": truncated})
    return files


def _rank(path: str, directories: set[str]) -> tuple[int, int, str]:
    parts = path.split("/")[:-1]
    return (-len(set(parts) & directories), len(parts), path)


def capture_cross_reference(client: Any, run: Path, config: ReviewConfig,
                            head: tuple[str | None, str]) -> tuple[str, ...]:
    """Search the head tree within the configured caps and record what was found.

    Returns the excerpted paths, which repository context then captures whole.
    """
    settings = config.context.cross_reference
    if not settings.enabled:
        return ()
    from scrutare.engine.repository_context import _SENSITIVE
    files = parse_changed_files(json.loads((run / "files.json").read_bytes()))
    changed = {name for file in files for name in (file.filename, file.previous_filename)
               if name is not None}
    names, omitted = extract_names((run / "diff.patch").read_bytes(), limit=settings.max_names)
    repository, revision = head
    scan: dict[str, Any] = {"status": "no_names", "tree_requests": 0, "listed_files": 0,
                            "scanned_files": 0, "scanned_bytes": 0, "truncated": False}
    found: list[dict[str, Any]] = []
    if names and repository is None:
        scan["status"] = "unavailable"
    elif names:
        assert repository is not None
        blobs: list[tuple[str, str, int]] = []
        queue = [("", client.get_commit(repository, revision))]
        while queue:
            prefix, tree = queue.pop(0)
            if scan["tree_requests"] >= config.context.max_tree_requests:
                scan["truncated"] = True
                break
            scan["tree_requests"] += 1
            for node in sorted(client.get_tree(repository, tree), key=lambda n: n["path"]):
                path = prefix + node["path"]
                if any(_matches(path, pattern) for pattern in _SENSITIVE) or any(
                        _matches(path, pattern) for pattern in config.context.exclude):
                    continue
                if node["type"] == "tree" and node["path"] not in _SKIPPED_DIRECTORIES:
                    queue.append((path + "/", node["sha"]))
                elif (node["type"] == "blob" and node["mode"] in ("100644", "100755")
                      and path not in changed and _text_path(path)
                      and node["size"] <= config.context.max_file_bytes
                      and (not config.context.include or any(
                          _matches(path, pattern) for pattern in config.context.include))):
                    blobs.append((path, node["sha"], node["size"]))
        scan["listed_files"] = len(blobs)
        directories = {part for name in changed for part in name.split("/")[:-1]}
        contents = []
        for path, blob_sha, size in sorted(blobs, key=lambda b: _rank(b[0], directories)):
            if (scan["scanned_files"] >= settings.max_scan_files
                    or scan["scanned_bytes"] + size > settings.max_scan_bytes):
                scan["truncated"] = True
                break
            data = client.get_blob(repository, blob_sha, max_bytes=config.context.max_file_bytes)
            scan["scanned_files"] += 1
            scan["scanned_bytes"] += len(data)
            try:
                data.decode("utf-8")
            except UnicodeError:
                continue
            if b"\0" not in data:
                contents.append((path, blob_sha, data))
        found = search_files(names, contents, settings.max_files, settings.max_excerpt_lines)
        scan["status"] = "truncated" if scan["truncated"] else "complete"
    record = {"schema_version": 1, "settings": config.context.record()["cross_reference"],
              "repository": repository, "revision": revision, "names": names,
              "names_omitted": omitted, "scan": scan, "files": found}
    with (run / CROSS_REFERENCE_FILE).open("xb") as stream:
        stream.write(_encoded(record))
    return tuple(sorted(entry["path"] for entry in found))


def recorded_paths(run: Path, config: ReviewConfig) -> tuple[str, ...]:
    """The excerpted paths a run recorded, for repository context's candidates."""
    if not config.context.cross_reference.enabled:
        return ()
    document = json.loads((run / CROSS_REFERENCE_FILE).read_bytes())
    paths = [entry["path"] for entry in document["files"]]
    if (not all(isinstance(path, str) for path in paths) or len(set(paths)) != len(paths)
            or len(paths) > config.context.cross_reference.max_files):
        raise ValueError("Cross-reference record lists invalid paths.")
    return tuple(sorted(paths))


def cross_reference_contents(run: Path, config: ReviewConfig,
                             context: dict[str, bytes]) -> dict[str, bytes]:
    """The validated record for the read root, checked against the capture.

    The names are recomputed from the captured diff (except in an iterative round's
    projection, whose diff is narrowed while its context stays the parent's), and every
    excerpt must quote the captured head content of its file exactly.
    """
    settings = config.context.cross_reference
    if not settings.enabled:
        return {}
    from scrutare.engine.repository_context import MANIFEST
    raw = (run / CROSS_REFERENCE_FILE).read_bytes()
    document = json.loads(raw)
    if (not isinstance(document, dict) or raw != _encoded(document)
            or set(document) != {"schema_version", "settings", "repository", "revision",
                                 "names", "names_omitted", "scan", "files"}
            or document["schema_version"] != 1
            or document["settings"] != config.context.record()["cross_reference"]
            or not isinstance(document["files"], list)
            or len(document["files"]) > settings.max_files
            or not isinstance(document["names"], list)
            or len(document["names"]) > settings.max_names):
        raise ValueError("Cross-reference record disagrees with configuration.")
    if not (run / "context-source-files.json").exists():
        names, omitted = extract_names((run / "diff.patch").read_bytes(),
                                       limit=settings.max_names)
        if names != document["names"] or omitted != document["names_omitted"]:
            raise ValueError("Cross-reference names disagree with the captured diff.")
    manifest = json.loads(context[MANIFEST])
    # The head entry under any reason: a file may also be an explicit related path.
    entries = {entry["path"]: entry for entry in manifest["entries"] if entry["side"] == "head"}
    shown = []
    for item in document["files"]:
        entry = entries.get(item["path"])
        if entry is None or entry["changed_path"] is not None:
            raise ValueError("Cross-reference file is not in repository context.")
        used = sum(len(block["lines"]) for block in item["excerpt"])
        if used > settings.max_excerpt_lines:
            raise ValueError("Cross-reference excerpt exceeds its limit.")
        if entry["status"] != "captured":
            # Context limits left the file out, so its excerpt cannot be checked against
            # captured content: reviewers see that it was withheld, never unchecked text.
            shown.append(item | {"excerpt": [], "excerpt_withheld": entry["status"]})
            continue
        data = context[entry["artifact"]]
        if entry["blob_sha"] != item["blob_sha"] or sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("Cross-reference excerpt source changed.")
        lines = _lines(data)
        for block in item["excerpt"]:
            begin = block["start_line"] - 1
            if (begin < 0 or begin + len(block["lines"]) > len(lines)
                    or [line[:LINE_CHARACTERS] for line in
                        lines[begin:begin + len(block["lines"])]] != block["lines"]):
                raise ValueError("Cross-reference excerpt disagrees with captured content.")
        shown.append(item)
    return {CROSS_REFERENCE_FILE: raw if shown == document["files"]
            else _encoded(document | {"files": shown})}
