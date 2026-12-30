"""Capture coherent PR inputs for later review stages without posting anything."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from scrutare import __version__
from scrutare.config import ReviewConfig
from scrutare.engine.artifact_check import record_artifact_check
from scrutare.engine.attributes import capture_attributes
from scrutare.engine.github import GitHubClient, GitHubError, PullRequestRef, assert_pr_open
from scrutare.engine.replies import capture_reply_permissions
from scrutare.engine.repository_context import capture_repository_context
from scrutare.engine.review_inputs import prepare_review_inputs
from scrutare.engine.static_analysis import capture_static_analysis


def check_pr_open(client: GitHubClient, ref: PullRequestRef) -> None:
    """Recheck lifecycle before later stages, allowing a push after capture."""
    assert_pr_open(client.get_pr(ref))


def ingest_pr(
    client: GitHubClient,
    ref: PullRequestRef,
    runs_root: Path,
    config_path: Path | None = None,
    *,
    config_bytes: bytes | None = None,
    config_data: dict[str, Any] | None = None,
    review_config: ReviewConfig | None = None,
    analysis_capture: Path | None = None,
) -> Path:
    """Persist inputs only when surrounding metadata reads agree on head and base."""
    if analysis_capture is not None and (
            review_config is None or not review_config.analysis.enabled):
        raise ValueError("Explicit analysis capture requires analysis.enabled.")
    if config_path is not None and config_bytes is not None:
        raise ValueError("config_path and config_bytes cannot both be supplied")
    for _ in range(3):
        before = client.get_pr(ref)
        assert_pr_open(before)
        diff = client.get_diff(ref)
        inputs: dict[str, Any] = {
            "files.json": client.get_files(ref),
            "reviews.json": client.get_reviews(ref),
            "comments.json": client.get_comments(ref),
            "review_comments.json": client.get_review_comments(ref),
        }
        captured = client.get_pr(ref)
        assert_pr_open(captured)
        if (
            before["head"]["sha"] == captured["head"]["sha"]
            and before["head"].get("repo") == captured["head"].get("repo")
            and before["base"]["ref"] == captured["base"]["ref"]
            and before["base"]["sha"] == captured["base"]["sha"]
            and before["base"]["repo"]["full_name"] == captured["base"]["repo"]["full_name"]
        ):
            break
    else:
        raise GitHubError(
            "Pull request head or base changed during all three capture attempts; retry."
        )

    if len(inputs["files.json"]) != captured["changed_files"]:
        raise GitHubError(
            "Incomplete file capture: file count differs from PR metadata; "
            "GitHub limits the files API to 3000 files. Retry or review a smaller pull request."
        )

    metadata = {
        "schema_version": 1,
        "scrutare_version": __version__,
        "head_sha": captured["head"]["sha"],
        "repository": f"{ref.owner}/{ref.repo}",
        "pr_number": ref.number,
        "pull_request": captured,
        "status": "ingested",
    }
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=runs_root))
    try:
        (run_dir / "diff.patch").write_bytes(diff.encode("utf-8"))
        for filename, data in inputs.items():
            (run_dir / filename).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if config_path is not None:
            (run_dir / "config.yaml").write_bytes(config_path.read_bytes())
        elif config_bytes is not None:
            (run_dir / "config.yaml").write_bytes(config_bytes)
        if config_data is not None:
            (run_dir / "config.json").write_text(
                json.dumps(config_data, indent=2) + "\n", encoding="utf-8"
            )
        (run_dir / "metadata.json").write_text(
            json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
        )
        if review_config is not None:
            capture_reply_permissions(client, ref, run_dir, review_config,
                                      inputs["review_comments.json"])
            capture_attributes(client, run_dir, review_config)
            capture_repository_context(client, run_dir, review_config)
            capture_static_analysis(run_dir, review_config, analysis_capture)
            prepare_review_inputs(run_dir, review_config)
            # All deterministic checks run on the immutable capture before the panel.
            record_artifact_check(run_dir, review_config)
    except Exception:
        shutil.rmtree(run_dir)
        raise
    return run_dir
