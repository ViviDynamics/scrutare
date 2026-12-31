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
    read_config_file,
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
from scrutare.organization import resolve_organization
from scrutare.poster import PostingError
from scrutare.poster.posting import render_preview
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
        "review", help="review a PR and post or preview the captured-head verdict",
        description="Capture and review a PR. Posts to GitHub unless --no-post is set.",
    )
    review.add_argument("--pr", required=True, help="GitHub PR URL or number in the current repo")
    review.add_argument(
        "--nare-executable", type=Path, default=Path("nare"), metavar="PATH",
        help="separately installed nare executable (default: nare on PATH)",
    )
    review.add_argument("--analysis-capture", type=Path, metavar="PATH",
                        help="explicit captured Ruff evidence; requires analysis.enabled")
    delivery = review.add_mutually_exclusive_group()
    delivery.add_argument("--no-post", action="store_true",
                          help="run the configured model and return a local preview without "
                               "posting a review, requesting reviewers or replying on GitHub")
    delivery.add_argument("--replies-only", action="store_true",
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
    replay.add_argument("--preview", choices=("all", "blocking"),
                        help="include the proposed review with these inline comments after "
                             "a successful offline audit")
    regression = commands.add_parser("regression", help="propose and compare local test cases")
    steps = regression.add_subparsers(dest="step", required=True)
    propose = steps.add_parser("propose", help="ask the default model for test data only")
    propose.add_argument("run", type=Path, help="existing captured review directory")
    definition = propose.add_mutually_exclusive_group(required=True)
    definition.add_argument("--fixture", type=Path, help="ask the model for inputs and predictions")
    definition.add_argument("--contract", type=Path, help="use project rules and ask for inputs")
    propose.add_argument("--config", type=Path, required=True, help="trusted model configuration")
    propose.add_argument("--nare-executable", type=Path, default=Path("nare"))
    baseline = steps.add_parser("baseline", help="build required tests and boundary cases offline")
    baseline.add_argument("run", type=Path, help="existing captured review directory")
    baseline.add_argument("--contract", type=Path, required=True, help="trusted project rules")
    examples = steps.add_parser("examples", help="export blind inputs from a checked review")
    examples.add_argument("run", type=Path)
    verify = steps.add_parser("verify-examples", help="check example results on both revisions")
    verify.add_argument("run", type=Path)
    verify.add_argument("--base", type=Path, required=True)
    verify.add_argument("--head", type=Path, required=True)
    inputs = steps.add_parser("inputs", help="export test inputs without predicted answers")
    inputs.add_argument("plan", type=Path)
    inputs.add_argument("--contract", type=Path, help="trusted project rules for a contract plan")
    compare = steps.add_parser("compare", help="compare fixture observations offline")
    compare.add_argument("plan", type=Path)
    compare.add_argument("--base", type=Path, required=True)
    compare.add_argument("--head", type=Path, required=True)
    compare.add_argument("--contract", type=Path, help="trusted project rules for a contract plan")
    compare.add_argument("--review", type=Path,
                         help="include the audited verdict and show failing inputs on approval")
    compare.add_argument("--fail-on-change", action="store_true",
                         help="exit 1 on any measured change, even if the model predicted it")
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
    for command in (review, show):
        command.add_argument("--config", type=Path, help="YAML settings (default: scrutare.yaml "
                             "without --org-config, no project file with --org-config)")
        command.add_argument("--org-config", type=Path, help="trusted organization YAML catalog")
    show.add_argument("--repository", metavar="OWNER/REPO",
                      help="repository to inspect with --org-config")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    if args.command == "setup":
        return setup_review(args.pr, args.config, args.model, args.provider, args.base_url)

    if args.command == "regression":
        return _regression(args)

    if args.command == "replay":
        try:
            replay_result = replay_run(args.dir)
            report = replay_result.to_dict()
            if (args.preview is not None and replay_result.exit_code == 0
                    and replay_result.verdict is not None):
                report["preview"] = render_preview(
                    args.dir, replay_result.verdict, inline_comments=args.preview).to_dict()
        except (ReplayError, PostingError) as exc:
            print(f"scrutare: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report))
        return replay_result.exit_code

    ref: PullRequestRef | None = None
    try:
        strategy = getattr(args, "operator_default_strategy", None)
        if args.org_config is not None:
            if args.command == "config":
                if not args.repository:
                    raise ConfigError("--org-config requires --repository OWNER/REPO")
                repository = args.repository
            else:
                ref = resolve_pr(args.pr)
                repository = f"{ref.owner}/{ref.repo}"
            inherited = resolve_organization(
                args.org_config, repository, read_config_file(args.config) if args.config else None,
                strategy=strategy, posting=args.command == "review" and not args.no_post)
            if args.command == "config":
                print(json.dumps(inherited.explain(), indent=2, allow_nan=False))
                return 0
            config_bytes, review_config = inherited.data, inherited.config
        else:
            if args.command == "config" and args.repository is not None:
                raise ConfigError("--repository requires --org-config")
            config_bytes = apply_operator_defaults(
                read_config_file(args.config or Path("scrutare.yaml")), strategy)
            if args.command == "config":
                print(json.dumps(explain_config(config_bytes), indent=2, allow_nan=False))
                return 0
            review_config = parse_config(config_bytes)
    except (ConfigError, GitHubError) as exc:
        print(f"scrutare: {exc}", file=sys.stderr)
        return 1

    try:
        # Every session runs under the configured bound, or the 600 seconds it always had.
        runtime = NareRuntime(args.nare_executable,
                              timeout_seconds=review_config.models.session_seconds)
        preflight_replies_only(review_config, args.replies_only)
        preflight_review(review_config, runtime)
        if not review_config.github.review_drafts and not args.replies_only:
            # Opt-in (#111). Before the route preflight and any capture: a draft spends
            # nothing, claims no run directory and posts nothing.
            if ref is None:
                ref = resolve_pr(args.pr)
            held = _held_draft(ref)
            if held is not None:
                print("scrutare: pull request is a draft and github.review_drafts is "
                      "false; no review was started.", file=sys.stderr)
                sys.stdout.write(json.dumps(held, sort_keys=True, indent=2,
                                            allow_nan=False) + "\n")
                return 5
        if not args.skip_preflight:
            # Opt-in. Before capture, so a route that cannot answer
            # claims no run directory, charges no budget and posts nothing.
            asyncio.run(run_preflight(review_config, runtime))
        if ref is None:
            ref = resolve_pr(args.pr)
        result = asyncio.run(review_pr(
            ref, review_config, config_bytes=config_bytes,
            runs_root=Path(".scrutare/runs"), runtime=runtime,
            analysis_capture=args.analysis_capture, replies_only=args.replies_only,
            no_post=args.no_post,
            whole_review_retry=args.whole_review_retry, expected_head=args.expected_head,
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


def _regression(args: argparse.Namespace) -> int:
    from scrutare.engine import regression

    code = 0
    try:
        if args.step == "propose":
            config = parse_config(args.config.read_bytes())
            runtime = NareRuntime(args.nare_executable,
                                  timeout_seconds=config.models.session_seconds)
            result = asyncio.run(regression.propose(
                args.run, args.contract or args.fixture, config, runtime,
                contract=args.contract is not None))
        elif args.step == "baseline":
            result = regression.baseline(args.run, args.contract)
        elif args.step == "examples":
            result = regression.examples(args.run)
        elif args.step == "verify-examples":
            result, code = regression.verify_examples(args.run, args.base, args.head)
        else:
            plan = regression.read_plan(args.plan, args.contract)
            if args.step == "inputs":
                result = regression.blind_inputs(plan)
            else:
                result, code = regression.compare(
                    plan, args.base, args.head, fail_on_change=args.fail_on_change,
                    review=args.review)
    except regression.ProposalError as exc:
        step = "proposal" if args.step == "propose" else args.step
        print(f"scrutare: regression {step} failed, {exc}", file=sys.stderr)
        return 2
    except PreflightError as exc:
        print(f"scrutare: regression preflight failed ({exc.reason})", file=sys.stderr)
        return 2
    except asyncio.TimeoutError:
        print("scrutare: regression proposal timed out", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        hint = "model configuration" if args.step == "propose" else "inputs and project rules"
        print(f"scrutare: regression {args.step} failed, check {hint}", file=sys.stderr)
        return 2
    print(json.dumps(result, allow_nan=False))
    return code


def _held_draft(ref: PullRequestRef) -> dict[str, object] | None:
    """The held document for a draft pull request, or None when it is ready for review."""
    metadata = GitHubClient().get_pr(ref)
    if metadata.get("draft") is not True:
        return None
    return {"schema_version": 1, "scrutare_version": __version__, "status": "held",
            "reason": "draft", "head_sha": metadata["head"]["sha"]}
