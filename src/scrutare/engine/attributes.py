"""Capture the head's root .gitattributes once, and read linguist-generated paths from it."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Protocol

from scrutare.config import ReviewConfig
from scrutare.engine.github import GitHubError
from scrutare.engine.paths import ChangedFile, generated_rules, is_generated

ATTRIBUTES_FILE = "attributes.json"
# A root .gitattributes is a few lines; this bound only refuses an absurd one.
MAX_ATTRIBUTES_BYTES = 1 << 20
_SHA = re.compile(r"[0-9a-f]{40}")


class AttributesClient(Protocol):
    def get_commit(self, repository: str, sha: str) -> str: ...
    def get_tree(self, repository: str, sha: str) -> tuple[dict[str, Any], ...]: ...
    def get_blob(self, repository: str, sha: str, *, max_bytes: int) -> bytes: ...


def _encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                       allow_nan=False) + "\n").encode("utf-8")


def capture_attributes(client: AttributesClient, run: Path, config: ReviewConfig) -> None:
    """Retain the head's root .gitattributes, or that it has none, at the captured head.

    The head commit is read from the base repository, which holds every pull request's
    head, so a fork that was deleted after opening its pull request is still readable.
    """
    if not config.github.paths.exclude_generated:
        return
    try:
        metadata = json.loads((run / "metadata.json").read_bytes())
        pr = metadata["pull_request"]
        head = metadata["head_sha"]
        repository = pr["base"]["repo"]["full_name"]
        if (not isinstance(head, str) or pr["head"]["sha"] != head
                or not isinstance(repository, str)):
            raise ValueError
        entry = next((entry for entry in client.get_tree(repository,
                                                         client.get_commit(repository, head))
                      if entry["path"] == ".gitattributes" and entry["type"] == "blob"
                      and entry["mode"] in ("100644", "100755")), None)
        blob = None if entry is None else str(entry["sha"])
        text = None if blob is None else client.get_blob(
            repository, blob, max_bytes=MAX_ATTRIBUTES_BYTES).decode("utf-8", "replace")
        with (run / ATTRIBUTES_FILE).open("xb") as stream:
            stream.write(_encoded({"schema_version": 1, "head_sha": head,
                                   "path": ".gitattributes", "blob_sha": blob, "text": text}))
    except GitHubError:
        raise GitHubError("Cannot read the head's .gitattributes; retry the review.") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise GitHubError("Cannot capture the head's .gitattributes; inspect the run.") from None


def generated_files(run: Path, config: ReviewConfig,
                    files: tuple[ChangedFile, ...]) -> frozenset[str]:
    """Changed-file identities the captured .gitattributes marks linguist-generated.

    A run with no attributes record (an evaluation case, a capture made with the setting
    off) marks nothing generated. A record that is present must be well formed and belong
    to the captured head.
    """
    if not config.github.paths.exclude_generated:
        return frozenset()
    path = run / ATTRIBUTES_FILE
    if not path.exists() and not path.is_symlink():
        return frozenset()
    from scrutare.engine.review_inputs import _read_file, _read_json

    document = _read_json(path)
    metadata = _read_json(run / "metadata.json")
    if (not isinstance(document, dict)
            or set(document) != {"schema_version", "head_sha", "path", "blob_sha", "text"}
            or document["schema_version"] != 1 or document["path"] != ".gitattributes"
            or not isinstance(metadata, dict) or document["head_sha"] != metadata.get("head_sha")
            or (document["blob_sha"] is None) != (document["text"] is None)
            or document["text"] is not None and not isinstance(document["text"], str)
            or document["blob_sha"] is not None and (
                not isinstance(document["blob_sha"], str)
                or _SHA.fullmatch(document["blob_sha"]) is None)
            or _read_file(path) != _encoded(document)):
        raise ValueError("The captured .gitattributes record is invalid.")
    if document["text"] is None:
        return frozenset()
    rules = generated_rules(document["text"])
    return frozenset(name for file in files
                     for name in (file.filename, file.previous_filename)
                     if name is not None and is_generated(name, rules))
