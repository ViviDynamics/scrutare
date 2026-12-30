"""Capture, execute and deliver one fresh review with durable terminal evidence."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from scrutare import __version__
from scrutare.config import ReviewConfig
from scrutare.engine.artifact_check import ArtifactCheckError, record_artifact_check
from scrutare.engine.github import GitHubClient, GitHubError, PullRequestRef
from scrutare.engine.ingestion import ingest_pr
from scrutare.engine.nare_session import SessionRuntimeError
from scrutare.engine.panel import PanelResult
from scrutare.engine.recovery import (
    capture_bytes,
    restore_capture,
    retryable_sessions,
    sum_usage,
    verify_capture,
    whole_review_history,
)
from scrutare.engine.review_inputs import ReviewInputError, saved_exclusions
from scrutare.engine.session_artifacts import SessionArtifactError, write_owned_bytes
from scrutare.engine.session_models import NareRuntime, SessionCost, TokenUsage
from scrutare.engine.stopping import stop_requested
from scrutare.engine.strategy import StrategyNotImplementedError, run_review
from scrutare.engine.timing import TimingError, write_review_timing
from scrutare.findings import Verdict, derive_verdict
from scrutare.poster import (
    PostedReply,
    PostedReview,
    PostingError,
    ReviewClient,
    ReviewerRequestReceipt,
    ReviewPayload,
    post_escalation,
    post_replies,
    post_review,
)
from scrutare.poster.errors import PostingInterruptedError, PostingSuperseded
from scrutare.poster.posting import prepare_preview
from scrutare.provenance import ProvenanceError, write_artifact_manifest

NOOP_FILE = "noop.json"


class ReviewRunError(Exception):
    """Safe failure with retained run identity and explicit delivery confirmation."""

    def __init__(self, message: str, *, run_dir: Path | None = None,
                 confirmed_posting: bool = False) -> None:
        if confirmed_posting:
            message = f"Review delivery was confirmed; {message}"
        super().__init__(message)
        self.run_dir = run_dir
        self.confirmed_posting = confirmed_posting


class ReviewSupersededError(ReviewRunError):
    """The PR head moved; no answer from these attempts may be posted."""


class ReviewInterruptedError(ReviewRunError):
    """Execution was interrupted after the engine finished child cleanup."""


@dataclass(frozen=True)
class ReviewRunResult:
    """Completed delivery or preview with its exact JSON and provenance installed."""

    run_dir: Path
    head_sha: str
    verdict: str
    rule: str
    panel_status: str
    usage: TokenUsage
    accounting_complete: bool
    review: PostedReview | None
    reviewer_request: ReviewerRequestReceipt | None = None
    # None unless replies are enabled. A replies-only run that found nothing to
    # reassess posts no review and reports `unchanged`.
    replies: tuple[PostedReply, ...] | None = None
    # Present only for an opt-in phase overrun fallback, so callers need not read verdict.json.
    degraded: dict[str, Any] | None = None
    recovery: dict[str, Any] | None = None
    # Dollars the backends reported for this review's sessions, or unknown (never zero).
    cost: SessionCost = SessionCost()
    # The run's timing.json: review wall clock, session totals and waits, per rail.
    timing: dict[str, Any] | None = None
    # Present only when path filters left no file to review, so no session ran (noop.json).
    noop: dict[str, Any] | None = None
    # Present only when a persona did not finish: the review covers the others.
    incomplete_coverage: dict[str, Any] | None = None
    # A local preview has no GitHub receipt and no resumable delivery journal.
    preview: ReviewPayload | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": 1, "scrutare_version": __version__,
            "status": "posted" if self.review is not None else "unchanged",
            "run_dir": str(self.run_dir), "head_sha": self.head_sha,
            "verdict": self.verdict, "rule": self.rule, "panel_status": self.panel_status,
            "usage": self.usage.to_dict(), "accounting_complete": self.accounting_complete,
            "cost": self.cost.to_dict(),
        }
        if self.recovery is not None:
            data["recovery"] = self.recovery
        if self.timing is not None:
            data["timing"] = self.timing
        if self.review is not None:
            data["review"] = asdict(self.review)
        if self.preview is not None:
            data["status"] = "preview"
            data["preview"] = self.preview.to_dict()
        if self.replies is not None:
            data["replies"] = [
                {"thread": reply.thread, "comment_id": reply.comment_id,
                 "disposition": reply.disposition, "status": reply.status,
                 "html_url": reply.html_url} for reply in self.replies]
        if self.degraded is not None:
            data["degraded"] = dict(self.degraded)
        if self.noop is not None:
            data["noop"] = dict(self.noop)
        if self.incomplete_coverage is not None:
            data["incomplete_coverage"] = dict(self.incomplete_coverage)
        if self.reviewer_request is not None:
            data["reviewer_request"] = {
                "reviewers": list(self.reviewer_request.reviewers),
                "provenance": self.reviewer_request.provenance,
            }
        return data

    def to_bytes(self) -> bytes:
        return (json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True,
                           indent=2, allow_nan=False) + "\n").encode("utf-8")


def preflight_replies_only(config: ReviewConfig, replies_only: bool) -> None:
    """Refuse a replies-only run the configuration has not opted into."""
    if replies_only and not config.replies.enabled:
        raise ReviewRunError("--replies-only requires replies.enabled in the configuration.")


def preflight_review(config: ReviewConfig, runtime: NareRuntime) -> None:
    """Reject unsupported strategies or absent executables before any GitHub access."""
    if config.strategy not in ("panel", "iterative", "debate"):
        raise ReviewRunError(f"Strategy {config.strategy!r} is not yet implemented.")
    if not isinstance(runtime, NareRuntime) or shutil.which(str(runtime.executable)) is None:
        raise ReviewRunError("executable: cannot locate an executable nare runtime")
    # Version and protocol inspection remain authoritative in the engine.


def _unchanged_head(run_dir: Path) -> str | None:
    """The captured head when the engine found nothing that needs a new review."""
    try:
        document = json.loads((run_dir / "replies.json").read_bytes())
        if document["review_required"] is False and isinstance(document["head_sha"], str):
            return str(document["head_sha"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _noop(run_dir: Path) -> dict[str, Any] | None:
    """Record why no session runs when path filters left no changed file to review.

    A review of nothing would spend a session per persona reading an empty diff. Recorded
    in noop.json before anything is posted, so a resumed run sees the same decision.
    """
    saved = saved_exclusions(run_dir)
    if saved is None or saved[0] or not saved[1]:
        return None
    excluded = saved[1]
    record = {"schema_version": 1, "reason": "no_reviewable_files",
              "head_sha": json.loads((run_dir / "metadata.json").read_bytes())["head_sha"],
              "excluded_files": len(excluded),
              "excluded_changed_lines": sum(file.changed_lines for file in excluded)}
    write_owned_bytes(run_dir / NOOP_FILE, (json.dumps(record, sort_keys=True, indent=2)
                                            + "\n").encode("utf-8"),
                      prepared_root=run_dir / "review-inputs")
    return record


def _delivered(run_dir: Path, verdict: Verdict) -> bool:
    """Whether an earlier local run posted, or may have posted, this verdict for this head.

    Only Scrutare's own posting journals count, never review text on the pull request,
    which anyone able to review can write.
    """
    from hashlib import sha256
    metadata = json.loads((run_dir / "metadata.json").read_bytes())
    digest = sha256(verdict.to_bytes()).hexdigest()
    for sibling in sorted(run_dir.parent.iterdir()):
        path = sibling / "posting.json"
        if sibling == run_dir or sibling.is_symlink() or path.is_symlink():
            continue
        try:
            journal = json.loads(path.read_bytes())
            if (journal["pr_number"] == metadata["pr_number"]
                    and journal["repository"].lower() == metadata["repository"].lower()
                    and journal["status"] not in ("prepared", "rejected")
                    and journal["head_sha"] == metadata["head_sha"]
                    and journal["verdict_sha256"] == digest):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def _covers_some(panel: PanelResult) -> bool:
    """A verdict that names the personas that did not finish, covering the rest.

    Such a verdict stands even with uncertain accounting: a failed session may not have
    reported its usage, but posting the others' findings spends nothing more.
    """
    return (panel.status == "partial" and isinstance(panel.verdict, Verdict)
            and bool(panel.verdict.missing))


def _safe_error(error: Exception) -> str:
    if isinstance(error, (ReviewRunError, GitHubError, ReviewInputError, SessionRuntimeError,
                          SessionArtifactError, ProvenanceError, StrategyNotImplementedError,
                          ArtifactCheckError)):
        return str(error)
    if isinstance(error, OSError):
        return "filesystem operation failed; check run directory access and free disk space."
    return "review execution failed; inspect the saved run."


async def review_pr(
    ref: PullRequestRef, config: ReviewConfig, *, config_bytes: bytes,
    runs_root: Path, runtime: NareRuntime, capture_client: GitHubClient | None = None,
    review_client: ReviewClient | None = None,
    analysis_capture: Path | None = None, replies_only: bool = False,
    whole_review_retry: bool = False, expected_head: str | None = None,
    no_post: bool = False,
) -> ReviewRunResult:
    """Run once, never reusing captured evidence or inventing a missing verdict.

    With `replies_only`, a run that finds no new head and no trusted contest posts no
    review. Pending threaded responses are still delivered.
    With `no_post`, capture and model execution still run, but no GitHub writes occur.
    """
    if no_post and replies_only:
        raise ReviewRunError("--no-post cannot be combined with --replies-only.")
    preflight_replies_only(config, replies_only)
    preflight_review(config, runtime)
    if no_post and config.strategy == "iterative":
        # Iterative reserves a round in its run's parent before starting a session.
        # Each preview starts fresh and cannot consume or contest live history.
        runs_root = runs_root / f"preview-{uuid4().hex}"
    started = time.monotonic()
    run_dir: Path | None = None
    confirmed = False
    manifest_attempted = False
    recovery = None
    timing: dict[str, Any] | None = None

    def timed(directory: Path) -> dict[str, Any]:
        # Measured from the start of the review to its verdict, before anything is posted,
        # so the posted summary can carry it and a repost renders the same bytes.
        return write_review_timing(directory, time.monotonic() - started)

    try:
        run_dir = ingest_pr(capture_client if capture_client is not None else GitHubClient(),
                            ref, runs_root, config_bytes=config_bytes,
                            config_data=config.to_dict(), review_config=config,
                            analysis_capture=analysis_capture).absolute()
        # The requested revision also applies to previews and to a no-op COMMENT.
        # Check it before either can produce a result for a different head.
        if expected_head is not None or whole_review_retry:
            captured = json.loads((run_dir / "metadata.json").read_bytes())["head_sha"]
            if expected_head is not None and captured != expected_head:
                raise ReviewSupersededError("PR head moved; job superseded.", run_dir=run_dir)
        noop = _noop(run_dir)
        if noop is not None:
            # Nothing to review: no session, no tokens, and a COMMENT that says so. A
            # replies-only run (a reply, or a head already reviewed) posts it no second time.
            verdict = derive_verdict((), config.verdict, evidence_version=2 if (
                config.findings.evidence == "v2") else 1,
                checks=record_artifact_check(run_dir, config))
            # A replies-only run posts no second comment for a head already reviewed, but
            # a blocking artifact verdict no earlier run delivered for this head is posted.
            preview = prepare_preview(run_dir, verdict) if no_post else None
            posted = None
            if not no_post and (not replies_only or (
                    verdict.verdict == "changes_requested" and not _delivered(run_dir, verdict))):
                posted = post_review(run_dir, verdict, client=review_client)
            confirmed = posted is not None
            delivered = (post_replies(run_dir, config, client=review_client)
                         if not no_post and config.replies.enabled else None)
            await asyncio.sleep(0)
            result = ReviewRunResult(
                run_dir, posted.commit_id if posted is not None else noop["head_sha"],
                verdict.verdict, verdict.rule, "complete", TokenUsage(), True, posted, None,
                delivered, preview=preview, noop={key: noop[key] for key in (
                    "reason", "excluded_files", "excluded_changed_lines")})
            write_owned_bytes(run_dir / "result.json", result.to_bytes(),
                              prepared_root=run_dir / "review-inputs")
            await asyncio.sleep(0)
            manifest_attempted = True
            write_artifact_manifest(run_dir)
            await asyncio.sleep(0)
            return result
        if whole_review_retry:
            frozen = capture_bytes(run_dir)
            attempts = []
            with whole_review_history():
                for number in (1, 2):
                    panel = await run_review(run_dir, config, runtime=runtime)
                    timing = timed(run_dir)
                    verify_capture(run_dir, frozen)
                    usable = (panel.status == "complete" and panel.accounting_complete
                              and isinstance(panel.verdict, Verdict))
                    attempts.append({'attempt': number, 'run_dir': str(run_dir),
                                     'status': panel.status, 'usage': panel.usage.to_dict(),
                                     'accounting_complete': panel.accounting_complete})
                    # No POST, even a journal whose state is uncertain, can be retried.
                    final = not usable and (
                        number == 2 or not panel.accounting_complete
                        or any(run_dir.glob("**/*posting.json"))
                        or not retryable_sessions(run_dir))
                    # With no retry left, a review covering the personas that finished is
                    # posted, and recorded as the selected attempt.
                    selected = usable or (final and _covers_some(panel))
                    recovery = {'max_retries': 1, 'attempts': attempts,
                                'selected_attempt': number if selected else None,
                                'cumulative_usage': sum_usage(attempts)}
                    write_owned_bytes(run_dir / "review-recovery.json",
                                      (json.dumps(recovery, sort_keys=True, indent=2)
                                       + "\n").encode(),
                                      prepared_root=run_dir / "review-inputs")
                    if selected:
                        break
                    if final:
                        raise ReviewRunError(
                            "Review failed with no answer; inspect retained attempts.")
                    api = capture_client if capture_client is not None else GitHubClient()
                    if api.get_pr(ref)['head']['sha'] != captured:
                        raise ReviewSupersededError(
                            "PR head moved; job superseded.", run_dir=run_dir)
                    write_artifact_manifest(run_dir)
                    retry_dir = run_dir.with_name(run_dir.name + "-retry")
                    restore_capture(retry_dir, frozen)
                    run_dir, timing = retry_dir, None
            api = capture_client if capture_client is not None else GitHubClient()
            if api.get_pr(ref)['head']['sha'] != captured:
                raise ReviewSupersededError("PR head moved; job superseded.", run_dir=run_dir)
        else:
            panel = await run_review(run_dir, config, runtime=runtime)
            timing = timed(run_dir)
        if (panel.status not in ("complete", "partial")
                or not isinstance(panel.verdict, Verdict)
                or not (panel.accounting_complete or _covers_some(panel))):
            raise ReviewRunError("Panel failed to produce a usable verdict; inspect the saved run.")
        verdict = panel.verdict
        request = None
        receipt: PostedReview | None = None
        head = _unchanged_head(run_dir) if replies_only else None
        preview = None
        if no_post:
            preview = prepare_preview(run_dir, verdict)
            head = preview.head_sha
        elif head is not None:
            pass  # Same head, no trusted contest: the posted review still stands.
        elif verdict.verdict == "escalated":
            delivery = post_escalation(run_dir, verdict, client=review_client)
            receipt, request = delivery.review, delivery.reviewer_request
        else:
            receipt = post_review(run_dir, verdict, client=review_client)
        confirmed = receipt is not None
        replies = (post_replies(run_dir, config, client=review_client)
                   if not no_post and config.replies.enabled else None)
        # Deliver pending native SIGINT cancellation while this run and receipt are owned.
        await asyncio.sleep(0)
        result = ReviewRunResult(run_dir, receipt.commit_id if receipt is not None else str(head),
                                 verdict.verdict, verdict.rule,
                                 panel.status, panel.usage, panel.accounting_complete,
                                 receipt, request, replies,
                                 verdict.degradation.to_dict()
                                 if verdict.degradation is not None else None, recovery,
                                 panel.cost, timing, preview=preview,
                                 incomplete_coverage=verdict.to_dict().get("incomplete_coverage"))
        write_owned_bytes(run_dir / "result.json", result.to_bytes(),
                          prepared_root=run_dir / "review-inputs")
        await asyncio.sleep(0)
        manifest_attempted = True
        write_artifact_manifest(run_dir)
        await asyncio.sleep(0)
        return result
    except PostingSuperseded:
        raise ReviewSupersededError("PR head moved; job superseded.", run_dir=run_dir) from None
    except ReviewSupersededError:
        raise
    except (asyncio.CancelledError, KeyboardInterrupt) as error:
        confirmed = confirmed or isinstance(error, PostingInterruptedError)
        posting = run_dir is not None and any(
            (run_dir / name).exists() or (run_dir / name).is_symlink()
            for name in ("posting.json", "reply-posting.json"))
        if not confirmed and not posting and stop_requested():
            # The caller stopped this review for a newer push before anything was posted.
            raise ReviewSupersededError(
                "a newer push superseded this review; it was stopped before posting.",
                run_dir=run_dir) from error
        failure: ReviewRunError = ReviewInterruptedError(
            "review interrupted.", run_dir=run_dir, confirmed_posting=confirmed)
        raise failure from error
    except Exception as error:
        confirmed = confirmed or (isinstance(error, PostingError) and error.confirmed_posting)
        # A synchronous failure may coincide with SIGINT, including a rejected second stage.
        try:
            await asyncio.sleep(0)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise ReviewInterruptedError(
                "review interrupted.", run_dir=run_dir, confirmed_posting=confirmed) from None
        raise ReviewRunError(_safe_error(error), run_dir=run_dir,
                             confirmed_posting=confirmed) from None
    finally:
        if run_dir is not None and not manifest_attempted:
            # Awaited engine failure/cancellation guarantees child cleanup has quiesced.
            # Posting is synchronous and has released its lock before reaching here.
            try:
                if timing is None and (run_dir / "sessions").is_dir():
                    try:
                        timed(run_dir)  # A failed review's latency is evidence too.
                    except (OSError, SessionArtifactError, TimingError):
                        pass  # Secondary: must not hide the primary diagnostic.
                try:
                    write_artifact_manifest(run_dir)
                except (OSError, ProvenanceError):
                    pass  # A secondary snapshot failure must not hide the primary diagnostic.
                await asyncio.sleep(0)
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise ReviewInterruptedError(
                    "review interrupted.", run_dir=run_dir, confirmed_posting=confirmed) from None
