"""Review a pull request, audit stored verdict artifacts, or inspect a configuration."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from scrutare import __version__
from scrutare.config import (
    STRATEGIES,
    ConfigError,
    apply_operator_defaults,
    explain_config,
    parse_config,
)
from scrutare.engine.github import GitHubClient, GitHubError, PullRequestRef, resolve_pr
from scrutare.engine.preflight import PreflightError, not_started, run_preflight
from scrutare.engine.review import (
    ReviewInterruptedError,
    ReviewRunError,
    ReviewSupersededError,
    preflight_replies_only,
    preflight_review,
    review_pr,
)
from scrutare.engine.session_models import NareRuntime
from scrutare.interfaces.setup import setup_review
from scrutare.replay import ReplayError, replay_run


def main(argv: Sequence[str] | None = None) -> int:
    """Emit completed review or replay JSON and return the command's process exit code."""
    parser = argparse.ArgumentParser(prog="scrutare", description=__doc__)
    parser.add_argument("--version", action="version", version=f"scrutare {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="prepare a configuration and print a review command")
    setup.add_argument("--pr", required=True, help="full GitHub pull request URL")
    setup.add_argument("--config", type=Path, default=Path("scrutare.yaml"))
    setup.add_argument("--model", help="model for a new configuration")
    setup.add_argument("--provider", choices=("openai", "anthropic"), default="anthropic",
                       help="provider for a new configuration (default: anthropic)")
    setup.add_argument("--base-url", help="compatible endpoint for a new configuration")
    review = commands.add_parser(
        "review", help="review a PR and post the captured-head verdict",
        description="Capture, review and post a verdict with durable local artifacts.",
    )
    review.add_argument("--pr", required=True, help="GitHub PR URL or number in the current repo")
    review.add_argument(
        "--config",
        type=Path,
        default=Path("scrutare.yaml"),
        help="validate YAML settings (default: scrutare.yaml); models.default.model is required",
    )
    review.add_argument(
        "--nare-executable", type=Path, default=Path("nare"), metavar="PATH",
        help="separately installed nare executable (default: nare on PATH)",
    )
    review.add_argument("--analysis-capture", type=Path, metavar="PATH",
                        help="explicit captured Ruff evidence; requires analysis.enabled")
    review.add_argument("--replies-only", action="store_true",
                        help="post a review only for a new head or a trusted reply that "
                             "contests a finding; requires replies.enabled")
    review.add_argument("--whole-review-retry", action="store_true",
                        help="retry one failed whole review before posting, on captured inputs")
    review.add_argument("--expected-head", help="supersede if capture differs from this head")
    review.add_argument("--skip-preflight", action="store_true",
                        help="the caller already ran the configured models.preflight "
                             "checks (the App worker does)")
    review.add_argument("--operator-default-strategy", choices=STRATEGIES,
                        help="the strategy for a configuration that names none, recorded as "
                             "operator_defaults (the App worker passes its operator's default)")
    replay = commands.add_parser(
        "replay", help="audit a stored verdict offline; no model or network",
        description="Recompute a stored verdict and compare saved and recorded posted identity.",
    )
    replay.add_argument("dir", type=Path, help="directory containing captured review artifacts")
    settings = commands.add_parser(
        "config", help="inspect a configuration offline; no model, GitHub or network",
        description="Read-only configuration commands. Nothing is written or sent.",
    )
    actions = settings.add_subparsers(dest="action", required=True)
    show = actions.add_parser(
        "show", help="print the resolved configuration and each profile option's source",
        description="Print the canonical configuration as a review would record it, and "
                    "for each option a profile covers, its value and whether it came from "
                    "the profile or the file.",
    )
    show.add_argument("--config", type=Path, default=Path("scrutare.yaml"),
                      help="YAML settings to resolve (default: scrutare.yaml)")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    if args.command == "setup":
        return setup_review(args.pr, args.config, args.model, args.provider, args.base_url)

    if args.command == "replay":
        try:
            replay_result = replay_run(args.dir)
        except ReplayError as exc:
            print(f"scrutare: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(replay_result.to_dict()))
        return replay_result.exit_code

    config_bytes = _read_config(args.config)
    if config_bytes is None:
        return 1
    try:
        # A repository's file may not claim an operator default; only the caller adds one.
        config_bytes = apply_operator_defaults(
            config_bytes, getattr(args, "operator_default_strategy", None))
    except ConfigError as exc:
        print(f"scrutare: {exc}", file=sys.stderr)
        return 1
    if args.command == "config":
        try:
            explained = explain_config(config_bytes)
        except ConfigError as exc:
            print(f"scrutare: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(explained, indent=2, allow_nan=False))
        return 0
    try:
        review_config = parse_config(config_bytes)
    except ConfigError as exc:
        print(f"scrutare: {exc}", file=sys.stderr)
        return 1

    try:
        # Every session runs under the configured bound, or the 600 seconds it always had.
        runtime = NareRuntime(args.nare_executable,
                              timeout_seconds=review_config.models.session_seconds)
        preflight_replies_only(review_config, args.replies_only)
        preflight_review(review_config, runtime)
        ref: PullRequestRef | None = None
        if not review_config.github.review_drafts and not args.replies_only:
            # Opt-in (#111). Before the route preflight and any capture: a draft spends
            # nothing, claims no run directory and posts nothing.
            ref = resolve_pr(args.pr)
            held = _held_draft(ref)
            if held is not None:
                print("scrutare: pull request is a draft and github.review_drafts is "
                      "false; no review was started.", file=sys.stderr)
                sys.stdout.write(json.dumps(held, sort_keys=True, indent=2,
                                            allow_nan=False) + "\n")
                return 5
        if not args.skip_preflight:
            # Opt-in. Before any GitHub access or capture, so a route that cannot answer
            # claims no run directory, charges no budget and posts nothing.
            asyncio.run(run_preflight(review_config, runtime))
        if ref is None:
            ref = resolve_pr(args.pr)
        result = asyncio.run(review_pr(
            ref, review_config, config_bytes=config_bytes,
            runs_root=Path(".scrutare/runs"), runtime=runtime,
            analysis_capture=args.analysis_capture, replies_only=args.replies_only,
            **({"whole_review_retry": True, "expected_head": args.expected_head}
               if args.whole_review_retry else {}),
        ))
    except PreflightError as exc:
        print(f"scrutare: {exc}", file=sys.stderr)
        sys.stdout.write(json.dumps(not_started(exc.report, __version__), sort_keys=True,
                                    indent=2, allow_nan=False) + "\n")
        return 4
    except ReviewSupersededError as exc:
        location = f" Run: {exc.run_dir}" if exc.run_dir is not None else ""
        print(f"scrutare: {exc}{location}", file=sys.stderr)
        return 3
    except ReviewRunError as exc:
        location = f" Run: {exc.run_dir}" if exc.run_dir is not None else ""
        print(f"scrutare: {exc}{location}", file=sys.stderr)
        return 130 if isinstance(exc, ReviewInterruptedError) else 1
    except GitHubError as exc:
        print(f"scrutare: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("scrutare: review interrupted.", file=sys.stderr)
        return 130

    # This exact document was installed before the manifest and before any success output.
    sys.stdout.buffer.write(result.to_bytes())
    return 0


def _held_draft(ref: PullRequestRef) -> dict[str, object] | None:
    """The held document for a draft pull request, or None when it is ready for review."""
    metadata = GitHubClient().get_pr(ref)
    if metadata.get("draft") is not True:
        return None
    return {"schema_version": 1, "scrutare_version": __version__, "status": "held",
            "reason": "draft", "head_sha": metadata["head"]["sha"]}


def _read_config(config: Path) -> bytes | None:
    """The configuration file's exact bytes, or None after a concise diagnostic."""
    try:
        if not config.is_file():
            raise OSError("not a regular file")
        return config.read_bytes()
    except OSError:
        print(
            "scrutare: cannot read config file; provide an accessible regular file.",
            file=sys.stderr,
        )
        return None
