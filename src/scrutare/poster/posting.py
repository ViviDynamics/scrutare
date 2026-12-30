"""Durable orchestration for one complete captured-head GitHub review."""

import hashlib
import math
import re
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from time import sleep, time
from typing import Any
from uuid import uuid4

from scrutare.config import (
    ConfigError,
    InlineComments,
    ReviewConfig,
    parse_config,
    parse_saved_config,
)
from scrutare.engine.github import GitHubError, PullRequestRef, assert_pr_open, resolve_pr
from scrutare.engine.paths import ExcludedFile
from scrutare.engine.review_inputs import ReviewInputError, saved_exclusions
from scrutare.engine.timing import (
    TIMING_FILE,
    footer_line,
    read_session_timings,
    validate_review_timing,
)
from scrutare.findings import Anchor, FindingError, Verdict, VerdictArtifactError, write_verdict
from scrutare.poster.client import PostedReview, ReviewClient, _receipt
from scrutare.poster.errors import (
    PostingError,
    PostingInterruptedError,
    PostingRateLimited,
    PostingRejected,
    PostingSuperseded,
    PostingUncertain,
)
from scrutare.poster.journal import atomic_write, canonical, read_json, run_lock
from scrutare.poster.payload import (
    GITHUB_BODY_LIMIT,
    ReviewPayload,
    build_review_payload,
    legacy_summary,
)
from scrutare.poster.reviewers import normalize_human_reviewers

_UNCERTAIN = "Review delivery is uncertain; reconcile the saved run before posting again."


def _now() -> float:
    return time()


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_capture(run_dir: Path, verdict: Verdict, *,
                  preview: bool = False) -> tuple[dict[str, Any], ReviewConfig, bytes]:
    """Check the recorded PR, policy and diff without resolving a delivery destination."""
    try:
        metadata = read_json(run_dir / "metadata.json")
        if not isinstance(metadata, dict) or type(metadata.get("schema_version")) is not int:
            raise ValueError
        if metadata["schema_version"] != 1 or type(metadata["pr_number"]) is not int:
            raise ValueError
        repository = metadata["repository"]
        if not isinstance(repository, str) or not repository.strip():
            raise ValueError
        nested = metadata["pull_request"]
        assert_pr_open(nested)
        if (nested["number"] != metadata["pr_number"]
                or nested["head"]["sha"] != metadata["head_sha"]
                or nested["base"]["repo"]["full_name"].lower() != repository.lower()):
            raise ValueError
        raw = (run_dir / "config.yaml").read_bytes()
        resolved = read_json(run_dir / "config.json")
        # Existing journals bind the exact event and payload. A new posting
        # attempt must always agree with the current advisory default.
        config = (parse_saved_config(raw, resolved)
                  if preview or (run_dir / "posting.json").is_file() else parse_config(raw))
        if (canonical(resolved) != canonical(config.to_dict())
                or config.verdict != verdict.config):
            raise ValueError
        return metadata, config, (run_dir / "diff.patch").read_bytes()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ConfigError, GitHubError):
        raise PostingError(
            "Captured metadata, configuration or verdict disagree; inspect the saved run."
        ) from None


def _capture(run_dir: Path, verdict: Verdict) -> tuple[PullRequestRef, str, ReviewConfig, bytes]:
    metadata, config, diff = _read_capture(run_dir, verdict)
    try:
        ref = resolve_pr(str(metadata["pr_number"]), repository=metadata["repository"])
    except (ValueError, GitHubError):
        raise PostingError("Invalid captured pull request identity.") from None
    return ref, metadata["head_sha"], config, diff


def _evidence(run_dir: Path, verdict: Verdict) -> None:
    verdict_path = run_dir / "verdict.json"
    findings_path = run_dir / "findings.json"
    try:
        if verdict_path.exists():
            if verdict_path.read_bytes() != verdict.to_bytes():
                raise PostingError("Saved verdict differs from supplied evidence.")
        else:
            write_verdict(run_dir, verdict)
        findings = [finding.to_dict() for finding in verdict.findings]
        if findings_path.exists():
            if canonical(read_json(findings_path)) != canonical(findings):
                raise PostingError("Saved findings differ from supplied evidence.")
        else:
            atomic_write(findings_path, canonical(findings))
    except (OSError, ValueError, UnicodeError, VerdictArtifactError):
        raise PostingError(
            "Cannot preserve verdict and findings artifacts; inspect the run."
        ) from None


def _timing_footer(run_dir: Path, config: ReviewConfig) -> str | None:
    """The summary's review time line, read from the run's own timing record.

    The record is installed before the first post and never changes, so a resumed post
    renders the same bytes. A run without one (older runs, a direct poster call) and a
    configuration that turns the line off render no footer.
    """
    path = run_dir / TIMING_FILE
    if not config.github.timing_footer or not path.exists():
        return None
    try:
        return footer_line(validate_review_timing(read_json(path),
                                                  read_session_timings(run_dir)))
    except (OSError, ValueError, KeyError, TypeError):
        raise PostingError("Timing evidence is invalid; inspect the saved run.") from None


def _selection(run_dir: Path) -> tuple[tuple[str, ...], tuple[ExcludedFile, ...]]:
    """The reviewed and excluded files the run recorded; none for an earlier run's record."""
    try:
        saved = saved_exclusions(run_dir)
    except ReviewInputError:
        raise PostingError("File selection evidence is invalid; inspect the saved run.") from None
    return saved if saved is not None else ((), ())


def _existing_threads(run_dir: Path, config: ReviewConfig,
                      head: str) -> frozenset[tuple[Anchor, str]]:
    """Inline threads the engine found already posted at this head, when replies are on."""
    path = run_dir / "replies.json"
    if not config.replies.enabled or not path.exists():
        return frozenset()
    try:
        document = read_json(path)
        if document["head_sha"] != head:
            return frozenset()
        threads = set()
        for thread in document["existing_threads"]:
            digest = thread["body_sha256"]
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise ValueError
            threads.add((Anchor(thread["path"], thread["line"], thread["side"]), digest))
        return frozenset(threads)
    except (KeyError, TypeError, ValueError, FindingError):
        raise PostingError("Reply evidence is invalid; inspect the saved run.") from None


def _relocates(run_dir: Path, config: ReviewConfig, verdict: Verdict) -> bool:
    """Whether blank anchors move to a nearby cited line for this run's comments.

    Never with replies on, since reply handling ties a thread to its finding by the
    finding's anchor. A journal saved before relocation existed placed every comment on
    its finding's anchor, so a resumed run keeps doing that and renders the bytes it bound.
    The blocking-only setting was added after relocation, so those journals always relocate.
    Otherwise without replies, comments are saved one per finding in finding order,
    and the run already relocated exactly when some comment is
    off its own finding's anchor. Comparing in order keeps a comment that moved onto
    another finding's anchor from looking unrelocated.
    """
    if config.replies.enabled:
        return False
    if config.github.inline_comments == "blocking":
        return True
    path = run_dir / "review-payload.json"
    if not (run_dir / "posting.json").exists() or not path.exists():
        return True
    try:
        saved = [Anchor(comment["path"], comment["line"], comment["side"])
                 for comment in read_json(path)["comments"]]
    except (KeyError, TypeError, ValueError, FindingError, PostingError):
        return True  # Payload validation reports the damaged artifact.
    return saved != [finding.anchor for finding in verdict.findings]


def _saved_receipt(value: Any, ref: PullRequestRef, payload: ReviewPayload) -> PostedReview:
    if not isinstance(value, dict) or set(value) != set(PostedReview.__dataclass_fields__):
        raise PostingError("Saved review receipt is invalid; inspect the posting journal.")
    try:
        return _receipt({"id": value["review_id"], "html_url": value["html_url"],
                         "commit_id": value["commit_id"], "body": value["body"],
                         "state": value["state"], "user": {"login": value["login"]}}, ref, payload)
    except PostingError:
        raise PostingError(
            "Saved review receipt is invalid; inspect the posting journal."
        ) from None


def _deadline_valid(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _validate_state(state: dict[str, Any], intent: dict[str, Any]) -> None:
    fields = {"status", "attempts", "receipt", "failure", "retry_at", "http_status"}
    status = state.get("status")
    attempts = state.get("attempts")
    failure = state.get("failure")
    deadline = state.get("retry_at")
    http_status = state.get("http_status")
    valid = (
        set(state) == set(intent) | fields
        and type(state.get("schema_version")) is int
        and type(state.get("pr_number")) is int
        and all(state.get(key) == value for key, value in intent.items())
        and status in ("prepared", "sending", "unknown", "rejected", "posted")
        and isinstance(attempts, int) and not isinstance(attempts, bool) and 0 <= attempts <= 3
    )
    if status == "rejected":
        valid = (valid and isinstance(attempts, int) and attempts >= 1
                 and state.get("receipt") is None)
        if failure == "throttle":
            valid = (valid and type(http_status) is int and http_status in (403, 429)
                     and _deadline_valid(deadline))
        elif failure == "unsent":
            valid = valid and http_status is None and deadline is None
        elif failure == "permanent":
            valid = (valid and deadline is None and (http_status is None
                     or (type(http_status) is int and 400 <= http_status < 500)))
        else:
            valid = False
    else:
        valid = valid and failure is None and deadline is None and http_status is None
        if status == "prepared":
            valid = valid and attempts == 0 and state.get("receipt") is None
        else:
            valid = valid and type(attempts) is int and attempts >= 1
            if status != "posted":
                valid = valid and state.get("receipt") is None
    if not valid:
        raise PostingError("Posting journal is invalid or differs from evidence; inspect the run.")


def _confirm(
    path: Path, state: dict[str, Any], receipt: PostedReview,
    ref: PullRequestRef, payload: ReviewPayload,
) -> PostedReview:
    validated = _saved_receipt(asdict(receipt), ref, payload)
    updated = state | {"status": "posted", "receipt": asdict(validated), "failure": None,
                       "retry_at": None, "http_status": None}
    try:
        atomic_write(path, canonical(updated))
    except KeyboardInterrupt:
        raise PostingInterruptedError(validated) from None
    except (OSError, PostingError):
        raise PostingError(
            "Review delivery was confirmed but its receipt could not be persisted.",
            confirmed_review=validated,
        ) from None
    return validated


def _reconcile(
    transport: ReviewClient, ref: PullRequestRef, payload: ReviewPayload,
    path: Path, state: dict[str, Any],
) -> PostedReview:
    state.update(status="unknown", receipt=None, failure=None, retry_at=None, http_status=None)
    atomic_write(path, canonical(state))
    try:
        reviews = transport.get_reviews(ref)
        login = transport.get_login()
        marker = f"<!-- scrutare-run:{state['run_id']} -->"
        if not isinstance(reviews, list) or not isinstance(login, str):
            raise PostingUncertain(_UNCERTAIN)
        matches = []
        for review in reviews:
            if not isinstance(review, dict):
                raise PostingUncertain(_UNCERTAIN)
            body = review.get("body")
            if isinstance(body, str) and marker in body:
                # Every marker candidate must be valid. Never select a good candidate
                # from an ambiguous group that also contains a malformed one.
                receipt = _receipt(review, ref, payload)
                if receipt.login.lower() != login.lower():
                    raise PostingUncertain(_UNCERTAIN)
                matches.append(receipt)
        if len(matches) != 1:
            raise PostingUncertain(_UNCERTAIN)
    except Exception:
        raise PostingUncertain(_UNCERTAIN) from None
    return _confirm(path, state, matches[0], ref, payload)


def _wait_retry(state: dict[str, Any], sleeper: Callable[[float], None]) -> None:
    if state["status"] != "rejected":
        return
    if state["failure"] == "permanent":
        raise PostingRejected("Review was rejected; inspect the saved run.",
                              status=state["http_status"])
    if state["attempts"] >= 3:
        raise PostingRejected("Review attempt budget is exhausted; inspect the saved run.")
    if state["failure"] == "throttle":
        remaining = max(0.0, state["retry_at"] - _now())
        if remaining > 60:
            raise PostingRateLimited(status=state["http_status"], retry_after=remaining)
        if remaining:
            sleeper(remaining)
        remaining = max(0.0, state["retry_at"] - _now())
        if remaining:
            raise PostingRateLimited(status=state["http_status"], retry_after=remaining)


def _begin_attempt(
    path: Path, state: dict[str, Any], write: Callable[[Path, bytes], None],
) -> None:
    """Persist sending before either stage performs its external write."""
    state.update(status="sending", attempts=state["attempts"] + 1,
                 failure=None, retry_at=None, http_status=None)
    write(path, canonical(state))


def _record_rejection(
    path: Path, state: dict[str, Any], error: PostingRejected,
    write: Callable[[Path, bytes], None],
) -> bool:
    """Persist a known rejection, or require reconciliation for an invalid deadline."""
    if isinstance(error, PostingRateLimited):
        deadline = _now() + error.retry_after
        if not math.isfinite(deadline):
            return False
        state.update(status="rejected", failure="throttle", retry_at=deadline,
                     http_status=error.status)
    else:
        state.update(status="rejected", failure="unsent" if error.unsent else "permanent",
                     http_status=error.status)
    write(path, canonical(state))
    return True


def _render(
    run_dir: Path, verdict: Verdict, head: str, config: ReviewConfig, diff: bytes, run_id: str,
    *, legacy_unbounded: bool = False,
) -> ReviewPayload:
    """Render the same captured evidence for a private preview and a delivery."""
    if verdict.exhaustion is not None:
        if (verdict.exhaustion.strategy != config.strategy
                or verdict.exhaustion.round_limit != config.rounds.max):
            raise PostingError("Exhaustion differs from the captured strategy or round bound.")
    reviewed, excluded = _selection(run_dir)
    return build_review_payload(
        verdict, diff, head_sha=head, strategy=config.strategy,
        post_mode=config.github.post_mode, run_id=run_id,
        inline_comments=config.github.inline_comments,
        human_reviewers=config.github.human_reviewers if verdict.verdict == "escalated" else (),
        existing_threads=_existing_threads(run_dir, config, head),
        relocate_blank=_relocates(run_dir, config, verdict),
        footer=_timing_footer(run_dir, config), excluded=excluded,
        reviewed_nothing=bool(excluded) and not reviewed,
        targeted=config.inspection.targeted,
        diff_only=not config.context.enabled, _legacy_unbounded=legacy_unbounded)


def render_preview(run_dir: Path, verdict: Verdict, *,
                   inline_comments: InlineComments | None = None) -> ReviewPayload:
    """Render a hypothetical review without writing artifacts or claiming a delivery ID."""
    metadata, config, diff = _read_capture(run_dir, verdict, preview=True)
    if inline_comments is not None:
        config = replace(config, github=replace(config.github, inline_comments=inline_comments))
    return _render(run_dir, verdict, metadata["head_sha"], config, diff, "0" * 32)


def prepare_preview(run_dir: Path, verdict: Verdict) -> ReviewPayload:
    """Keep replay evidence even for a filtered change, without creating posting intent."""
    payload = render_preview(run_dir, verdict)
    _evidence(run_dir, verdict)
    return payload


def post_review(
    run_dir: Path, verdict: Verdict, *, client: ReviewClient | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> PostedReview:
    """Post or recover only the review stage, including an escalated COMMENT."""
    with run_lock(run_dir):
        return _post_review_locked(run_dir, verdict, client=client, sleeper=sleeper)


def _post_review_locked(
    run_dir: Path, verdict: Verdict, *, client: ReviewClient | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> PostedReview:
    """Internal review operation; caller must hold the run lock throughout."""
    if not isinstance(verdict, Verdict):
        raise PostingError("verdict: expected a code-derived Verdict")
    try:
        verdict_bytes = verdict.to_bytes()
    except (TypeError, ValueError):
        raise PostingError("Verdict evidence must be encodable as UTF-8 JSON.") from None
    ref, head, config, diff = _capture(run_dir, verdict)
    reviewers: tuple[str, ...] = ()
    if verdict.verdict == "escalated":
        reviewers = normalize_human_reviewers(config.github.human_reviewers)
    path = run_dir / "posting.json"
    existing = path.exists()
    saved = read_json(path) if existing else {}
    if not isinstance(saved, dict):
        raise PostingError("Invalid posting journal; inspect the saved run.")
    state: dict[str, Any] = saved
    run_id = state.get("run_id") if existing else uuid4().hex
    if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise PostingError("Invalid posting run identity; inspect the saved run.")
    payload = _render(run_dir, verdict, head, config, diff, run_id)
    if existing:
        try:
            saved_payload = (run_dir / "review-payload.json").read_bytes()
        except OSError:
            saved_payload = b""
        if saved_payload != payload.to_bytes():
            if saved_payload == legacy_summary(payload).to_bytes():
                payload = legacy_summary(payload)
            elif len(saved_payload) > GITHUB_BODY_LIMIT and state.get("status") in (
                    "posted", "sending", "unknown"):
                # Old receipts and uncertain deliveries bind the original unabridged
                # bytes. Reconstruct them only to verify or reconcile, never for a POST.
                original = _render(run_dir, verdict, head, config, diff, run_id,
                                   legacy_unbounded=True)
                if saved_payload == original.to_bytes():
                    payload = original
                elif saved_payload == legacy_summary(original).to_bytes():
                    payload = legacy_summary(original)
    intent = {"schema_version": 1, "repository": f"{ref.owner}/{ref.repo}",
              "pr_number": ref.number, "head_sha": head, "event": payload.event,
              "run_id": run_id, "payload_sha256": _hash(payload.to_bytes()),
              "verdict_sha256": _hash(verdict_bytes), "diff_sha256": _hash(diff),
              "config_sha256": _hash(canonical(config.to_dict()))}
    if existing:
        _validate_state(state, intent)
        try:
            if (run_dir / "review-payload.json").read_bytes() != payload.to_bytes():
                raise PostingError("Saved review payload differs from captured evidence.")
        except OSError:
            raise PostingError("Saved review payload is missing; inspect the run.") from None
    # Both public entrypoints must validate the other stage before any network.
    from scrutare.poster.escalation import _validate_existing

    confirmed = _saved_receipt(state["receipt"], ref, payload) if state.get(
        "status") == "posted" else None
    _validate_existing(run_dir, intent, confirmed, reviewers,
                       escalated=verdict.verdict == "escalated")
    _evidence(run_dir, verdict)
    if not existing:
        if (run_dir / "review-payload.json").exists():
            raise PostingError("Review payload has no journal; inspect the run before posting.")
        state = intent | {"status": "prepared", "attempts": 0, "receipt": None,
                          "failure": None, "retry_at": None, "http_status": None}
        atomic_write(path, canonical(state))
        atomic_write(run_dir / "review-payload.json", payload.to_bytes())
    if state["status"] == "posted":
        return _saved_receipt(state["receipt"], ref, payload)
    transport = client if client is not None else ReviewClient(sleeper=sleeper)
    if state["status"] in ("sending", "unknown"):
        return _reconcile(transport, ref, payload, path, state)
    wait = sleeper if sleeper is not None else sleep
    while True:
        _wait_retry(state, wait)
        current = transport.get_pr(ref)
        assert_pr_open(current)
        if (run_dir / "review-recovery.json").exists() and current["head"]["sha"] != head:
            raise PostingSuperseded("PR head moved; recovery review superseded.")
        _begin_attempt(path, state, atomic_write)
        try:
            receipt = transport.create_review(ref, payload)
            if not isinstance(receipt, PostedReview):
                raise PostingUncertain(_UNCERTAIN)
            _saved_receipt(asdict(receipt), ref, payload)
        except PostingRateLimited as error:
            if not _record_rejection(path, state, error, atomic_write):
                return _reconcile(transport, ref, payload, path, state)
            continue
        except PostingRejected as error:
            _record_rejection(path, state, error, atomic_write)
            raise
        except Exception:
            return _reconcile(transport, ref, payload, path, state)
        return _confirm(path, state, receipt, ref, payload)
