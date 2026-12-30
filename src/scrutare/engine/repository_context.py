"""Pinned Git object capture and deterministic bounded text evidence, without checkout access."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from hashlib import sha1, sha256
from itertools import chain
from pathlib import Path
from typing import Any, Protocol

from scrutare.config import ReviewConfig
from scrutare.engine.github import GitHubError, _repository
from scrutare.engine.paths import _matches, parse_changed_files, select_changed_files
from scrutare.findings.models import _path

MANIFEST = "repository-context.json"
_SHA = re.compile(r"[0-9a-f]{40}")
_SENSITIVE = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*",
              "id_ed25519*", "**/.git/**", "**/.ssh/**", "**/.aws/**", ".netrc", ".npmrc")
_STATUSES = {"captured", "excluded", "sensitive", "absent", "missing", "binary", "symlink",
             "submodule", "directory", "oversized", "file_limit", "total_limit", "tree_limit",
             "unavailable"}


class RepositoryObjectClient(Protocol):
    def get_commit(self, repository: str, sha: str) -> str: ...
    def get_tree(self, repository: str, sha: str) -> tuple[dict[str, Any], ...]: ...
    def get_blob(self, repository: str, sha: str, *, max_bytes: int) -> bytes: ...


def encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def regular(path: Path) -> bytes:
    if any(parent.is_symlink() for parent in (path, *path.parents)) or not path.is_file():
        raise ValueError("Repository context expects unlinked regular artifacts.")
    return path.read_bytes()


def _json(path: Path) -> Any:
    # Reuse duplicate-key rejection, rather than accepting divergent manifest interpretations.
    from scrutare.engine.review_inputs import _read_json
    return _read_json(path)


def _revision(pr: dict[str, Any], side: str) -> tuple[str | None, str]:
    value = pr[side]
    sha = value.get("sha")
    if not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
        raise ValueError("Repository context requires exact captured commit SHAs.")
    repo = value.get("repo")
    if side == "head" and repo is None:
        return None, sha
    if not isinstance(repo, dict) or not isinstance(repo.get("full_name"), str):
        raise ValueError("Repository context requires captured repository identities.")
    _repository(repo["full_name"])
    return repo["full_name"], sha


def _candidates(files_data: object, config: ReviewConfig, run: Path) -> list[dict[str, Any]]:
    from scrutare.engine.attributes import generated_files

    files = parse_changed_files(files_data)
    eligible = {file.filename for file in select_changed_files(
        files, config.github.paths, generated_files(run, config, files))}
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for file in sorted(files, key=lambda file: file.filename):
        for side in ("base", "head"):
            path = file.previous_filename if side == "base" and file.previous_filename else (
                file.filename)
            seen.add((side, path))
            result.append({"side": side, "path": path, "changed_path": file.filename,
                           "reason": "changed_file", "eligible": file.filename in eligible,
                           "absent": (side == "base" and file.status == "added"
                                      or side == "head" and file.status == "removed")})
    for path in sorted(config.context.related_paths):
        for side in ("base", "head"):
            if (side, path) not in seen:
                result.append({"side": side, "path": path, "changed_path": None,
                               "reason": "explicit_related", "eligible": False, "absent": False})
                seen.add((side, path))
    from scrutare.engine.cross_reference import recorded_paths
    for path in recorded_paths(run, config):
        # Unchanged files that list a new name's siblings, read whole at both revisions.
        for side in ("base", "head"):
            if (side, path) not in seen:
                result.append({"side": side, "path": path, "changed_path": None,
                               "reason": "cross_reference", "eligible": False,
                               "absent": False})
                seen.add((side, path))
    if config.inspection.targeted:
        from scrutare.engine.code_checks import additions, imported_paths
        for path in imported_paths(additions(regular(run / "diff.patch"), eligible)):
            if ("head", path) not in seen:
                result.append({"side": "head", "path": path, "changed_path": None,
                               "reason": "direct_import", "eligible": False, "absent": False})
    for candidate in result:
        _path(candidate["path"])
        if "\\" in candidate["path"]:
            raise ValueError("Repository context refuses ambiguous path separators.")
    return result


def _policy_status(candidate: dict[str, Any], config: ReviewConfig) -> str | None:
    path = candidate["path"]
    if any(_matches(path, pattern) for pattern in _SENSITIVE):
        return "sensitive"
    names = (path, candidate["changed_path"])
    if (config.context.include and not any(_matches(path, p) for p in config.context.include)
            or any(_matches(name, pattern) for name in names if name is not None
                   for pattern in config.context.exclude)):
        return "excluded"
    if candidate["absent"]:
        return "absent"
    return None


def captured_line_count(content: bytes) -> int:
    """Last citeable line number: LF-terminated lines plus an unterminated final line."""
    return content.count(b"\n") + int(bool(content) and not content.endswith(b"\n"))


def _artifact(side: str, path: str, ordinal: int | None = None) -> str:
    if ordinal is not None:
        return f"f{ordinal:03d}.txt"
    return f"repository-{side}-{sha256(path.encode()).hexdigest()}.txt"


def _support(candidates: list[dict[str, Any]], config: ReviewConfig,
             listing: Callable[[str], Iterable[str]]) -> Iterable[dict[str, Any]]:
    """Defer optional discovery until changed files and explicit dependencies have priority."""
    if config.context.tests_and_contracts:
        from scrutare.engine.contract_context import discover
        selected = [c["path"] for c in candidates if c["side"] == "head" and c["eligible"]
                    and _policy_status(c, config) is None]
        known = {c["path"] for c in candidates if c["side"] == "head"}
        yield from discover(selected, known, listing)


def _capture_repository_context(client: RepositoryObjectClient, run: Path, config: ReviewConfig,
                                source: dict[str, Any]) -> None:
    """Capture producer-owned objects only at metadata revisions; never execute source files."""
    if not config.context.enabled:
        return
    metadata = _json(run / "metadata.json")
    revisions = {side: _revision(metadata["pull_request"], side) for side in ("base", "head")}
    trees: dict[tuple[str, str], tuple[dict[str, Any], ...]] = {}
    from scrutare.engine.cross_reference import capture_cross_reference
    # Opt-in: search the head tree first, so the files it excerpts are captured whole. It
    # reads trees from the same budget and cache, and the manifest counts both.
    capture_cross_reference(client, run, config, revisions["head"], trees)
    candidates = _candidates(_json(run / "files.json"), config, run)
    roots: dict[str, str | None] = {}
    for side, (repository, sha) in revisions.items():
        roots[side] = client.get_commit(repository, sha) if repository is not None else None

    def listing(directory: str) -> Iterable[str]:
        repository, _ = revisions["head"]
        tree = roots["head"]
        if repository is None or tree is None:
            return
        for part in [*(directory.split("/") if directory else []), ""]:
            key = repository, tree
            if key not in trees:
                if len(trees) >= config.context.max_tree_requests:
                    return
                trees[key] = client.get_tree(repository, tree)
            if not part:
                yield from (node["path"] for node in trees[key] if node["type"] == "blob"
                            and node["mode"] in ("100644", "100755"))
                if directory == "packages":
                    yield from (node["path"] + "/" for node in trees[key]
                                if node["type"] == "tree" and node["mode"] == "040000")
                return
            child = next((n for n in trees[key] if n["path"] == part), None)
            if child is None or child["type"] != "tree" or child["mode"] != "040000":
                return
            tree = child["sha"]

    retained: dict[str, bytes] = {}
    entries = []
    used = 0
    ordered = chain(candidates, _support(candidates, config, listing))
    for number, candidate in enumerate(ordered, 1):
        side, path = candidate["side"], candidate["path"]
        repository, revision = revisions[side]
        entry = {key: value for key, value in candidate.items() if key != "absent"}
        entry.update(repository=repository, revision=revision, blob_sha=None, mode=None,
                     size_bytes=None, retained_bytes=0, sha256=None, artifact=None)
        if config.context.line_counts:
            entry["line_count"] = None
        status = _policy_status(candidate, config)
        if status is None and repository is None:
            status = "unavailable"
        tree = roots[side]
        if status is None:
            for index, part in enumerate(path.split("/")):
                assert repository is not None and tree is not None
                key = repository, tree
                if key not in trees:
                    if len(trees) >= config.context.max_tree_requests:
                        status = "tree_limit"
                        break
                    trees[key] = client.get_tree(repository, tree)
                node = next((node for node in trees[key] if node["path"] == part), None)
                if node is None:
                    status = "missing"
                    break
                entry.update(blob_sha=node["sha"], mode=node["mode"],
                             size_bytes=node.get("size"))
                if node["mode"] in ("120000", "160000"):
                    status = "symlink" if node["mode"] == "120000" else "submodule"
                    break
                if index < len(path.split("/")) - 1:
                    if node["type"] != "tree":
                        status = "missing"
                        break
                    tree = node["sha"]
                    continue
                if node["type"] != "blob":
                    status = "directory"
                elif node["size"] > config.context.max_file_bytes:
                    status = "oversized"
                elif used + node["size"] > config.context.max_total_bytes:
                    status = "total_limit"
                elif len(retained) >= config.context.max_files:
                    status = "file_limit"
                else:
                    content = client.get_blob(repository, node["sha"],
                                              max_bytes=config.context.max_file_bytes)
                    if len(content) != node["size"]:
                        raise GitHubError("Repository context blob and tree sizes disagree.")
                    try:
                        content.decode("utf-8")
                        if b"\0" in content:
                            raise ValueError
                    except (UnicodeError, ValueError):
                        status = "binary"
                    else:
                        artifact = _artifact(side, path,
                                             number if config.inspection.short_paths else None)
                        retained[artifact] = content
                        used += len(content)
                        entry.update(artifact=artifact, retained_bytes=len(content),
                                     sha256=sha256(content).hexdigest())
                        if config.context.line_counts:
                            entry["line_count"] = captured_line_count(content)
                        status = "captured"
        entry["status"] = status
        entries.append(entry)
    manifest = {"schema_version": 1, "source": source, "settings": config.context.record(),
                "revisions": {side: {"repository": repository, "sha": sha,
                                     "tree_sha": roots[side]}
                              for side, (repository, sha) in revisions.items()},
                "entries": entries, "retained_bytes": used,
                "tree_requests": len(trees), "truncated": any(
                    entry["status"] in {"oversized", "total_limit", "file_limit", "tree_limit"}
                    for entry in entries)}
    directory = run / "repository-context"
    directory.mkdir(mode=0o700)
    for name, data in retained.items():
        with (directory / name).open("xb") as stream:
            stream.write(data)
    with (directory / MANIFEST).open("xb") as stream:
        stream.write(encoded(manifest))
    context_contents(run, config)


def _context_contents(run: Path, config: ReviewConfig) -> dict[str, bytes]:
    """Validate immutable context against capture/configuration and return exact copied bytes."""
    if not config.context.enabled:
        return {}
    directory = run / "repository-context"
    manifest_bytes = regular(directory / MANIFEST)
    manifest = _json(directory / MANIFEST)
    metadata = _json(run / "metadata.json")
    candidates = _candidates(_json(run / "files.json"), config, run)
    # Iterative projections preserve the parent's complete context, separately from child anchors.
    source = run / "context-source-files.json"
    if source.exists() or source.is_symlink():
        candidates = _candidates(_json(source), config, run)
    if (config.context.tests_and_contracts and isinstance(manifest, dict)
            and isinstance(manifest.get("entries"), list)):
        # Re-run package, filename, ordering, duplicate and count checks offline.
        names: dict[str, list[str]] = {}
        for extra in manifest["entries"][len(candidates):]:
            if not isinstance(extra, dict) or not isinstance(extra.get("path"), str):
                raise ValueError("Invalid supporting file entry.")
            parent, _, name = extra["path"].rpartition("/")
            names.setdefault(parent, []).append(name)
            if extra.get("reason") == "sibling_test" and parent.startswith("packages/"):
                names.setdefault("packages", []).append(parent.split("/")[1] + "/")
        candidates += list(_support(candidates, config, lambda d: names.get(d, [])))
    if (not isinstance(manifest, dict) or set(manifest) != {
                "schema_version", "source", "settings", "revisions", "entries",
                "retained_bytes", "tree_requests", "truncated"}
            or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1
            or encoded(manifest.get("settings")) != encoded(config.context.record())
            or not isinstance(manifest.get("entries"), list)
            or len(manifest["entries"]) != len(candidates)):
        raise ValueError("Repository context manifest disagrees with capture configuration.")
    provenance = manifest.get("source")
    if (not isinstance(provenance, dict)
            or provenance.get("kind") not in ("github", "corpus_snapshot")):
        raise ValueError("Repository context source provenance is invalid.")
    if provenance["kind"] == "github" and set(provenance) != {"kind"}:
        raise ValueError("Repository context source provenance is invalid.")
    for side in ("base", "head"):
        repository, sha = _revision(metadata["pull_request"], side)
        revision = manifest["revisions"][side]
        if (revision["repository"] != repository or revision["sha"] != sha
                or repository is not None and (
                    not isinstance(revision["tree_sha"], str)
                    or _SHA.fullmatch(revision["tree_sha"]) is None)
                or repository is None and revision["tree_sha"] is not None):
            raise ValueError("Repository context revisions disagree with capture.")
    if provenance["kind"] == "corpus_snapshot":
        snapshots = provenance.get("snapshots")
        if set(provenance) != {"kind", "snapshots"} or not isinstance(snapshots, list):
            raise ValueError("Repository context corpus provenance is invalid.")
        by_identity = {}
        for snapshot in snapshots:
            if (not isinstance(snapshot, dict) or set(snapshot) != {
                    "repository", "revision", "tree_sha", "content_sha256"}
                    or not isinstance(snapshot["content_sha256"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", snapshot["content_sha256"]) is None):
                raise ValueError("Repository context corpus inventory is invalid.")
            key = snapshot["repository"], snapshot["revision"]
            if key in by_identity:
                raise ValueError("Repository context corpus inventory is duplicated.")
            by_identity[key] = snapshot["tree_sha"]
        for revision in manifest["revisions"].values():
            if revision["repository"] is not None and by_identity.get((
                    revision["repository"], revision["sha"])) != revision["tree_sha"]:
                raise ValueError("Repository context corpus identity disagrees with evidence.")
    contents = {MANIFEST: manifest_bytes}
    used = 0
    fields = {"side", "path", "changed_path", "reason", "eligible", "repository", "revision",
              "blob_sha", "mode", "size_bytes", "retained_bytes", "sha256", "artifact", "status"}
    if config.context.line_counts:
        fields.add("line_count")
    for number, (candidate, entry) in enumerate(zip(candidates, manifest["entries"]), 1):
        if not isinstance(entry, dict) or set(entry) != fields:
            raise ValueError("Repository context manifest entries are invalid.")
        if any(entry[key] != value or type(entry[key]) is not type(value)
               for key, value in candidate.items() if key != "absent"):
            raise ValueError("Repository context selection changed.")
        revision = manifest["revisions"][entry["side"]]
        if (entry["repository"] != revision["repository"] or entry["revision"] != revision["sha"]
                or entry["status"] not in _STATUSES):
            raise ValueError("Repository context entry identity changed.")
        policy = _policy_status(candidate, config)
        if (policy is not None and entry["status"] != policy
                or policy is None and entry["status"] in {"excluded", "sensitive", "absent"}):
            raise ValueError("Repository context exposure violates selection policy.")
        if (entry["blob_sha"] is not None and (
                not isinstance(entry["blob_sha"], str) or _SHA.fullmatch(entry["blob_sha"]) is None)
                or entry["size_bytes"] is not None and (
                    type(entry["size_bytes"]) is not int or entry["size_bytes"] < 0)
                or type(entry["retained_bytes"]) is not int
                or entry["mode"] not in (None, "100644", "100755", "040000", "120000", "160000")):
            raise ValueError("Repository context object metadata is invalid.")
        if entry["status"] == "captured":
            artifact = _artifact(entry["side"], entry["path"],
                                 number if config.inspection.short_paths else None)
            data = regular(directory / artifact)
            data.decode("utf-8")
            blob_sha = sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
            if (entry["artifact"] != artifact or entry["sha256"] != sha256(data).hexdigest()
                    or entry["blob_sha"] != blob_sha or entry["mode"] not in ("100644", "100755")
                    or entry["size_bytes"] != len(data) or entry["retained_bytes"] != len(data)
                    or len(data) > config.context.max_file_bytes or b"\0" in data):
                raise ValueError("Repository context content changed or exceeded limits.")
            if config.context.line_counts and (
                    type(entry["line_count"]) is not int
                    or entry["line_count"] != captured_line_count(data)):
                raise ValueError("Repository context line count disagrees with content.")
            contents[artifact] = data
            used += len(data)
        elif entry["artifact"] is not None or entry["sha256"] is not None or (
                entry["retained_bytes"] != 0) or entry.get("line_count") is not None:
            raise ValueError("Repository context omission contains exposed content.")
    if (used != manifest["retained_bytes"] or used > config.context.max_total_bytes
            or len(contents) - 1 > config.context.max_files
            or type(manifest.get("tree_requests")) is not int
            or not 0 <= manifest["tree_requests"] <= config.context.max_tree_requests
            or type(manifest.get("truncated")) is not bool
            or manifest["truncated"] != any(entry["status"] in {
                "oversized", "total_limit", "file_limit", "tree_limit"}
                for entry in manifest["entries"])
            or directory.is_symlink() or not directory.is_dir()
            or {p.name for p in directory.iterdir()} != set(contents)):
        raise ValueError("Repository context inventory or limits disagree.")
    return contents


def source_indexes(contents: dict[str, bytes], selected: frozenset[str], *,
                   short_paths: bool = False) -> dict[str, bytes]:
    """Project the validated manifest into small, line-addressable discovery indexes.

    Each source still maps to the original captured bytes for reads and citations.
    Keep related files available to every task and record omissions explicitly.
    """
    manifest = json.loads(contents[MANIFEST])
    revisions = {side: rev["sha"] for side, rev in manifest["revisions"].items()}

    from scrutare.engine.contract_context import identifiers, matching_lines, removed_phrases

    def index(paths: frozenset[str], patch: str) -> bytes:
        symbols = (identifiers(contents[patch]) if manifest["settings"].get("tests_and_contracts")
                   else set())
        phrases = None
        rows: list[dict[str, Any]] = [{"revisions": revisions}]
        for entry in manifest["entries"]:
            changed = entry["changed_path"]
            if changed is not None and changed not in paths:
                continue
            row = {key: entry[key] for key in ("path", "side", "status")}
            if entry["reason"] in ("related_test", "sibling_test", "api_contract"):
                sibling = entry["reason"] == "sibling_test"
                row["role"] = "related_test" if sibling else entry["reason"]
                if entry["status"] == "captured":
                    if sibling and phrases is None:
                        phrases = removed_phrases(contents[patch])
                    row["matches"] = matching_lines(contents[entry["artifact"]], symbols,
                                                    phrases if sibling else None)
            if changed is not None and changed != entry["path"]:
                row["changed_path"] = changed
            if entry["status"] == "captured":
                row.update(artifact=entry["artifact"], sha256=entry["sha256"])
                if "line_count" in entry:
                    row["line_count"] = entry["line_count"]
            rows.append(row)
        listing = b"".join((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                           .encode("utf-8") for row in rows)
        return listing + b"\n" + contents[patch] if short_paths else listing

    suffix = "review.txt" if short_paths else "sources.jsonl"
    indexes = {suffix: index(selected, "diff.patch")}
    for name, raw in contents.items():
        if name.startswith("batch-") and name.endswith(".json"):
            indexes[name.removesuffix(".json") + "-" + suffix] = index(
                frozenset(json.loads(raw)), name.removesuffix(".json") + ".patch")
    return indexes


def supporting_dependencies(root: Path) -> list[dict[str, Any]]:
    """Conservatively bind every finding to all exposed content and known omission identities."""
    path = root / MANIFEST
    if not path.exists():
        return []
    manifest = _json(path)
    return [{key: entry[key] for key in ("side", "path", "status", "blob_sha", "sha256", "mode")}
            for entry in manifest["entries"]]


def context_contents(run: Path, config: ReviewConfig) -> dict[str, bytes]:
    """Return the exact verified context, with safe diagnostics for malformed capture data."""
    try:
        return _context_contents(run, config)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("Repository context evidence is invalid or incomplete.") from None


def capture_repository_context(client: RepositoryObjectClient, run: Path, config: ReviewConfig,
                               *, source: dict[str, Any] | None = None) -> None:
    """Retain bounded exact-revision evidence or fail with a safe transport diagnostic."""
    try:
        _capture_repository_context(client, run, config, source or {"kind": "github"})
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise GitHubError(
            "Cannot capture immutable repository context; inspect revisions and limits.") from None
