"""Cross-reference context: unchanged files that enumerate a new name's siblings (#195).

A change that adds an environment variable, a configuration key, a packaged file or a
command-line flag is often incomplete in a file it did not touch: an allowlist of
environment names, a release script's staging glob, a schema list, a documentation table.
The diff alone cannot show that file. This module finds such files deterministically:

1. Names. From added lines of the diff reviewers see (path filters applied), by fixed
   rules (see `extract_names`). A name is new when it appears on no removed or context
   line of that diff. Its siblings are the names of the same kind nearest to it in the
   hunk that adds it, at most `MAX_SIBLINGS`.
2. Search. The head tree is listed through the tree reads repository context uses, out
   of the same `max_tree_requests` budget, and unchanged text files are read in a fixed
   order, within count and byte caps. A file qualifies for a name when it mentions enough
   of the name's siblings (two, or one for a packaged file, or every sibling when there
   are fewer) and never the name itself.
3. Record. `cross-reference.json` keeps the names, the search's bounds and counts, and
   for at most `max_files` files a bounded excerpt of the lines that mention siblings,
   within `MAX_RECORD_BYTES`. The excerpted files also join repository context as
   `cross_reference` candidates, so reviewers may read and cite them whole.

Preparation validates the whole record: it recomputes the names from the reviewed diff
and every excerpted file's entry from the captured head content, so replay sees exactly
what the reviewers saw.
"""

from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path
from typing import Any

from scrutare.config import ReviewConfig
from scrutare.engine.paths import _matches, parse_changed_files
from scrutare.findings import parse_diff_sections

CROSS_REFERENCE_FILE = "cross-reference.json"
# A quoted line longer than this is cut.
LINE_CHARACTERS = 200
# Lines of context either side of a line that mentions a sibling.
WINDOW = 2
# The siblings searched for one name: the nearest ones in its hunk.
MAX_SIBLINGS = 8
# The names part of the record never exceeds this; later names are counted instead.
MAX_NAMES_BYTES = 49152
# Directory listings stop at this many candidate files.
MAX_LISTED = 50000
# The record reviewers read never exceeds this; the last-ranked files are dropped first.
MAX_RECORD_BYTES = 98304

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
# Mapping keys too common to name anything: workflow, compose, package and schema words.
_GENERIC_KEYS = frozenset((
    "name", "names", "jobs", "steps", "step", "uses", "with", "run", "runs", "on", "env",
    "path", "paths", "version", "type", "kind", "id", "description", "image", "ports",
    "volumes", "services", "build", "needs", "permissions", "default", "defaults",
    "value", "values", "key", "keys", "items", "item", "enabled", "include", "exclude",
    "args", "command", "commands", "script", "scripts", "url", "title", "main", "data",
    "dependencies", "properties", "required", "options", "config", "settings", "metadata",
    "labels", "spec", "status", "true", "false", "branches", "tags", "matrix", "strategy",
    "inputs", "outputs", "secrets", "environment", "language", "files", "file", "source",
    "target", "mode", "level", "format", "author", "license", "readme", "homepage",
))

_ENV = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])")
_ENV_CONTEXT = re.compile(r"environ|getenv|\benv\b|\bENV\b|\bexport\s|\$\{?[A-Z_]|[\"'][A-Z]"
                          r"|^\s*-?\s*[A-Z][A-Z0-9_]*\s*[=:]")
_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?![\w-])")
_KEY = re.compile(r"^\s*-?\s*[\"']?([A-Za-z_][A-Za-z0-9_.-]*)[\"']?\s*[:=]")
_FILE = re.compile(r"(?<![\w./*-])[\w.-]+(?:/[\w.-]+)*\.[A-Za-z][A-Za-z0-9]*(?![\w./*-])")
# A key that is really a file name (a force-include entry, say) ends in a file extension;
# a dotted key such as `http.timeout` does not.
_FILE_LIKE = re.compile(r"(?:/|\.(?:ya?ml|json|toml|ini|cfg|conf|txt|md|rst|py|sh|js|ts|lock"
                        r"|xml|html|css|env|example|sample|j2|tmpl|in|csv)$)")
_KINDS = ("environment_variable", "configuration_key", "packaged_file", "command_line_flag")
_SCAN_STATUSES = ("complete", "truncated", "no_names", "unavailable")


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


def _specific_key(key: str) -> bool:
    """A key that can name one setting: not a common word, and compound or long."""
    return (len(key) >= 4 and key.lower() not in _GENERIC_KEYS
            and (any(char in key for char in "_-.") or any(c.isupper() for c in key[1:])
                 or len(key) >= 10))


def _tokens(kind: str, line: str, path: str) -> list[str]:
    if kind == "environment_variable":
        return [token for token in _ENV.findall(line) if len(token) >= 5]
    if kind == "command_line_flag":
        return [token for token in _FLAG.findall(line) if len(token) >= 4]
    if kind == "configuration_key":
        if not path.endswith(_CONFIG_SUFFIXES) or line.lstrip().startswith("["):
            return []
        match = _KEY.match(line)
        return ([match.group(1)] if match and _specific_key(match.group(1))
                and _FILE_LIKE.search(match.group(1)) is None else [])
    if path.rsplit("/", 1)[-1] not in _PACKAGING_NAMES:
        return []
    return [token for token in _FILE.findall(line) if not token.replace(".", "").isdigit()]


def _terms(kind: str, token: str) -> str | None:
    """What a file must mention: a packaged file by its base name without the extension."""
    if kind != "packaged_file":
        return token
    stem = _stem(token)
    return stem if len(stem) >= 3 else None


def reviewed_diff(run: Path, config: ReviewConfig) -> tuple[bytes, frozenset[str]]:
    """The diff reviewers read (the path-filtered selection) and its added files."""
    from scrutare.engine.attributes import generated_files
    from scrutare.engine.paths import select_changed_files
    files = parse_changed_files(json.loads((run / "files.json").read_bytes()))
    selected = select_changed_files(files, config.github.paths,
                                    generated_files(run, config, files))
    names = frozenset(file.filename for file in selected)
    sections = parse_diff_sections((run / "diff.patch").read_bytes())
    return (b"".join(section.data for section in sections if section.file in names),
            frozenset(file.filename for file in selected if file.status == "added"))


def extract_names(diff: bytes, *, limit: int, added: frozenset[str] = frozenset()
                  ) -> tuple[list[dict[str, Any]], int]:
    """The new names the diff adds, in diff order, and how many more the limit left out.

    A configuration key in an added file names nothing: every key of a new file is new,
    and a new file's keys are its own schema rather than an addition to another's.
    """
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
    omitted = 0
    seen: set[tuple[str, str]] = set()
    for section in sections:
        for hunk in _hunks(section.data):
            for kind in _KINDS:
                if kind == "configuration_key" and section.file in added:
                    continue
                found = [(index, term) for index, line in enumerate(hunk)
                         for token in _tokens(kind, line[1:], section.file)
                         if (term := _terms(kind, token)) is not None]
                distinct = {term for _, term in found}
                for index, line in enumerate(hunk):
                    if line[0] != "+" or (kind == "environment_variable"
                                          and _ENV_CONTEXT.search(line[1:]) is None):
                        continue
                    for token in _tokens(kind, line[1:], section.file):
                        term = _terms(kind, token)
                        # A packaged file and its target path share one base name.
                        key = (kind, term if kind == "packaged_file" and term else token)
                        if (term is None or token in existing[kind] or key in seen
                                or len(distinct) <= (term in distinct)):
                            continue
                        seen.add(key)
                        if len(names) == limit:
                            # Counted only: no sibling list is built past the limit.
                            omitted += 1
                            continue
                        nearest: list[str] = []
                        for _, other in sorted(found, key=lambda item: (
                                abs(item[0] - index), item[0], item[1])):
                            if other != term and other not in nearest:
                                nearest.append(other)
                            if len(nearest) == MAX_SIBLINGS:
                                break
                        names.append({"kind": kind, "name": token, "file": section.file,
                                      "terms": [term], "siblings": sorted(nearest)})
    # Long names or a large max_names cannot make the record unusable: the last names
    # are counted instead, in capture and in validation alike.
    if len(_encoded(names)) > MAX_NAMES_BYTES:
        low, high = 0, len(names)  # The longest prefix that fits, by bisection.
        while low < high:
            middle = (low + high + 1) // 2
            if len(_encoded(names[:middle])) <= MAX_NAMES_BYTES:
                low = middle
            else:
                high = middle - 1
        omitted += len(names) - low
        names = names[:low]
    return names, omitted


def _identity(name: dict[str, Any]) -> str:
    """A name with its kind: one spelling can be both an environment name and a key."""
    return f"{name['kind']}:{name['name']}"


def _alternation(kind: str, terms: list[str]) -> re.Pattern[str]:
    """One pattern for every term of a name, capturing which term matched."""
    body = "|".join(re.escape(term) for term in sorted(terms, key=lambda t: (-len(t), t)))
    if kind == "command_line_flag":
        return re.compile(rf"(?<![\w-])({body})(?![\w-])")
    if kind == "packaged_file":
        return re.compile(rf"(?<![\w-])({body})")
    return re.compile(rf"(?<![A-Za-z0-9_])({body})(?![A-Za-z0-9_])")


def _needed(name: dict[str, Any]) -> int:
    return min(1 if name["kind"] == "packaged_file" else 2, len(name["siblings"]))


def _lines(data: bytes) -> list[str]:
    """Citeable lines: LF separated, and a final newline starts no further line."""
    text = data.decode("utf-8")
    return text[:-1].split("\n") if text.endswith("\n") else text.split("\n") if text else []


def _excerpt(lines: list[str], patterns: list[re.Pattern[str]], found: set[str], limit: int
             ) -> tuple[list[dict[str, Any]], bool]:
    """Windows around every line that mentions a found sibling, merged, within `limit`."""
    marked = [index for index, line in enumerate(lines)
              if any(set(pattern.findall(line)) & found for pattern in patterns)]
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


def _compiled(names: list[dict[str, Any]]
              ) -> list[tuple[re.Pattern[str], re.Pattern[str]]]:
    return [(_alternation(name["kind"], name["terms"]),
             _alternation(name["kind"], name["siblings"])) for name in names]


def file_entry(names: list[dict[str, Any]], path: str, blob_sha: str, data: bytes,
               limit_lines: int, compiled: list[tuple[re.Pattern[str], re.Pattern[str]]]
               | None = None) -> dict[str, Any] | None:
    """One file's entry, or None when it qualifies for no name. Pure, given its bytes."""
    compiled = compiled if compiled is not None else _compiled(names)
    text = data.decode("utf-8")
    matched: list[str] = []
    found: set[str] = set()
    patterns = []
    for name, (own, siblings) in zip(names, compiled):
        hits = set(siblings.findall(text))
        if len(hits) >= _needed(name) and own.search(text) is None:
            matched.append(_identity(name))
            found.update(hits)
            patterns.append(siblings)
    if not matched:
        return None
    blocks, truncated = _excerpt(_lines(data), patterns, found, limit_lines)
    return {"path": path, "blob_sha": blob_sha, "sha256": sha256(data).hexdigest(),
            "names": matched, "siblings_found": sorted(found), "excerpt": blocks,
            "excerpt_truncated": truncated}


def _order(entry: dict[str, Any]) -> tuple[int, str]:
    return (-len(entry["siblings_found"]), entry["path"])


def search_files(names: list[dict[str, Any]], contents: list[tuple[str, str, bytes]],
                 limit_files: int, limit_lines: int) -> list[dict[str, Any]]:
    """The excerpted files, ranked by siblings found, then path. Pure, given contents."""
    compiled = _compiled(names)
    entries = [entry for path, blob_sha, data in contents if (entry := file_entry(
        names, path, blob_sha, data, limit_lines, compiled)) is not None]
    return sorted(entries, key=_order)[:limit_files]


def _rank(path: str, directories: set[str]) -> tuple[int, int, str]:
    parts = path.split("/")[:-1]
    return (-len(set(parts) & directories), len(parts), path)


def capture_cross_reference(client: Any, run: Path, config: ReviewConfig,
                            head: tuple[str | None, str],
                            trees: dict[tuple[str, str], tuple[dict[str, Any], ...]]
                            ) -> tuple[str, ...]:
    """Search the head tree within the configured caps and record what was found.

    `trees` is repository context's tree cache: the search reads trees out of the same
    `max_tree_requests` budget, and the capture reuses what it read. Returns the
    excerpted paths, which repository context then captures whole.
    """
    settings = config.context.cross_reference
    if not settings.enabled:
        return ()
    from scrutare.engine.repository_context import _SENSITIVE
    files = parse_changed_files(json.loads((run / "files.json").read_bytes()))
    changed = {name for file in files for name in (file.filename, file.previous_filename)
               if name is not None}
    diff, added = reviewed_diff(run, config)
    names, omitted = extract_names(diff, limit=settings.max_names, added=added)
    repository, revision = head
    scan: dict[str, Any] = {"status": "no_names", "tree_requests": 0, "listed_files": 0,
                            "scanned_files": 0, "scanned_bytes": 0, "truncated": False,
                            "trimmed_files": 0}
    found: list[dict[str, Any]] = []
    if names and repository is None:
        scan["status"] = "unavailable"
    elif names:
        assert repository is not None
        blobs: list[tuple[str, str, int]] = []
        queue = [("", client.get_commit(repository, revision))]
        expansions = 0
        while queue:
            prefix, tree = queue.pop(0)
            key = repository, tree
            # Directories may share one subtree, so expansions are bounded as well as reads.
            expansions += 1
            if expansions > config.context.max_tree_requests or len(blobs) >= MAX_LISTED:
                scan["truncated"] = True
                break
            if key not in trees:
                if len(trees) >= config.context.max_tree_requests:
                    scan["truncated"] = True
                    break
                trees[key] = client.get_tree(repository, tree)
                scan["tree_requests"] += 1
            for node in sorted(trees[key], key=lambda n: n["path"]):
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
    while found and len(_encoded(record)) > MAX_RECORD_BYTES:
        found.pop()
        scan["trimmed_files"] += 1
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


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _counted(value: object, bound: int | None = None) -> bool:
    return type(value) is int and value >= 0 and (bound is None or value <= bound)


def _check_names(names: object, max_names: int) -> list[dict[str, Any]]:
    if not isinstance(names, list) or len(names) > max_names:
        raise ValueError("Cross-reference names are invalid.")
    for name in names:
        if (not isinstance(name, dict)
                or set(name) != {"kind", "name", "file", "terms", "siblings"}
                or name["kind"] not in _KINDS or not isinstance(name["name"], str)
                or not isinstance(name["file"], str) or not _strings(name["terms"])
                or len(name["terms"]) != 1 or not _strings(name["siblings"])
                or not 1 <= len(name["siblings"]) <= MAX_SIBLINGS):
            raise ValueError("Cross-reference names are invalid.")
    return names


def _check_scan(document: dict[str, Any], config: ReviewConfig) -> None:
    settings, scan = config.context.cross_reference, document["scan"]
    if (not isinstance(scan, dict) or set(scan) != {
            "status", "tree_requests", "listed_files", "scanned_files", "scanned_bytes",
            "truncated", "trimmed_files"}
            or scan["status"] not in _SCAN_STATUSES or type(scan["truncated"]) is not bool
            or not _counted(scan["tree_requests"], config.context.max_tree_requests)
            or not _counted(scan["listed_files"])
            or not _counted(scan["scanned_files"], min(settings.max_scan_files,
                                                       scan["listed_files"]))
            or not _counted(scan["scanned_bytes"], settings.max_scan_bytes)
            or not _counted(scan["trimmed_files"], settings.max_files)):
        raise ValueError("Cross-reference scan record is invalid.")
    searched = scan["status"] in ("complete", "truncated")
    idle = (scan["tree_requests"], scan["listed_files"], scan["scanned_files"],
            scan["scanned_bytes"], scan["truncated"], scan["trimmed_files"]) == (
                0, 0, 0, 0, False, 0)
    if ((scan["status"] == "no_names") != (not document["names"])
            or (scan["status"] == "unavailable") != (
                bool(document["names"]) and document["repository"] is None)
            or (not searched and (not idle or document["files"]))
            or (searched and scan["truncated"] != (scan["status"] == "truncated"))):
        raise ValueError("Cross-reference scan status disagrees with its counts.")


def _check_file(item: object, names: list[dict[str, Any]], limit_lines: int) -> None:
    if (not isinstance(item, dict) or set(item) != {
            "path", "blob_sha", "sha256", "names", "siblings_found", "excerpt",
            "excerpt_truncated"}
            or not isinstance(item["path"], str) or not isinstance(item["blob_sha"], str)
            or not isinstance(item["sha256"], str) or not _strings(item["names"])
            or not _strings(item["siblings_found"]) or not item["names"]
            or type(item["excerpt_truncated"]) is not bool
            or not isinstance(item["excerpt"], list)):
        raise ValueError("Cross-reference file entry is invalid.")
    listed = [name for name in names if _identity(name) in item["names"]]
    if (len(listed) != len(item["names"]) or not set(item["siblings_found"]) <= {
            term for name in listed for term in name["siblings"]}):
        raise ValueError("Cross-reference file entry names no recorded name.")
    used = 0
    for block in item["excerpt"]:
        if (not isinstance(block, dict) or set(block) != {"start_line", "lines"}
                or type(block["start_line"]) is not int or block["start_line"] < 1
                or not _strings(block["lines"])
                or any(len(line) > LINE_CHARACTERS for line in block["lines"])):
            raise ValueError("Cross-reference excerpt is invalid.")
        used += len(block["lines"])
    if used > limit_lines:
        raise ValueError("Cross-reference excerpt exceeds its limit.")


def _validated(run: Path, config: ReviewConfig, context: dict[str, bytes]) -> dict[str, bytes]:
    from scrutare.engine.repository_context import MANIFEST, _revision
    settings = config.context.cross_reference
    raw = (run / CROSS_REFERENCE_FILE).read_bytes()
    document = json.loads(raw)
    if (not isinstance(document, dict) or raw != _encoded(document)
            or set(document) != {"schema_version", "settings", "repository", "revision",
                                 "names", "names_omitted", "scan", "files"}
            or document["schema_version"] != 1
            or document["settings"] != config.context.record()["cross_reference"]
            or not _counted(document["names_omitted"])
            or not isinstance(document["files"], list)
            or len(document["files"]) > settings.max_files
            or len(raw) > MAX_RECORD_BYTES):
        raise ValueError("Cross-reference record disagrees with configuration.")
    metadata = json.loads((run / "metadata.json").read_bytes())
    if (document["repository"], document["revision"]) != _revision(
            metadata["pull_request"], "head"):
        raise ValueError("Cross-reference revision disagrees with the capture.")
    names = _check_names(document["names"], settings.max_names)
    if not (run / "context-source-files.json").exists():
        # The diff reviewers read, as preparation projects it. An iterative round's
        # projection narrows its diff while keeping the parent's context, so not there.
        added = frozenset(entry["filename"] for entry in json.loads(context["files.json"])
                          if entry["status"] == "added")
        expected = extract_names(context["diff.patch"], limit=settings.max_names, added=added)
        if (names, document["names_omitted"]) != expected:
            raise ValueError("Cross-reference names disagree with the reviewed diff.")
    _check_scan(document, config)
    manifest = json.loads(context[MANIFEST])
    # The head entry under any reason: a file may also be an explicit related path.
    entries = {entry["path"]: entry for entry in manifest["entries"] if entry["side"] == "head"}
    shown = []
    for item in document["files"]:
        _check_file(item, names, settings.max_excerpt_lines)
        entry = entries.get(item["path"])
        if entry is None or entry["changed_path"] is not None:
            raise ValueError("Cross-reference file is not in repository context.")
        if entry["status"] != "captured":
            # Context limits left the file out, so its entry cannot be recomputed from
            # captured content: reviewers see that the excerpt was withheld, never
            # unchecked text.
            shown.append(item | {"excerpt": [], "excerpt_withheld": entry["status"]})
            continue
        data = context[entry["artifact"]]
        if entry["blob_sha"] != item["blob_sha"] or file_entry(
                names, item["path"], entry["blob_sha"], data,
                settings.max_excerpt_lines) != item:
            raise ValueError("Cross-reference entry disagrees with captured content.")
        shown.append(item)
    if [_order(item) for item in document["files"]] != sorted(
            _order(item) for item in document["files"]):
        raise ValueError("Cross-reference files are out of order.")
    return {CROSS_REFERENCE_FILE: raw if shown == document["files"]
            else _encoded(document | {"files": shown})}


def cross_reference_contents(run: Path, config: ReviewConfig,
                             context: dict[str, bytes]) -> dict[str, bytes]:
    """The validated record for the read root, checked field by field against the capture.

    Unknown keys are refused. The names are recomputed from the reviewed diff (except in
    an iterative round), the scan counts must be consistent with the configured caps, and
    every excerpted file's entry (names, siblings found, excerpt) is recomputed from the
    captured head content. What the search did not keep cannot be recomputed offline.
    """
    if not config.context.cross_reference.enabled:
        return {}
    try:
        return _validated(run, config, context)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            RecursionError):
        raise ValueError("Cross-reference record is invalid or disagrees with the "
                         "capture.") from None
