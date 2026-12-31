"""One independent review wave and one optional anchor correction opportunity."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Literal

from scrutare import __version__
from scrutare.config import ReviewConfig
from scrutare.engine.artifact_check import verify_artifact_check
from scrutare.engine.batches import batch_files
from scrutare.engine.deadline import RETAINED_DEADLINES
from scrutare.engine.fanout import (
    _await_wave,
    _ExecutionContext,
    _prepare_execution,
    _run_initial_wave,
)
from scrutare.engine.nare_session import EARLY_STOP, run_reanchor_session
from scrutare.engine.panel_artifacts import encode_panel, preflight_panel, publish_panel
from scrutare.engine.persona_inputs import PersonaReanchorInput
from scrutare.engine.reanchor import make_reanchor_requests
from scrutare.engine.review_inputs import (
    ReviewInputError,
    _config_snapshot,
    prepared_content_hashes,
    validate_prepared_inputs,
)
from scrutare.engine.session_artifacts import (
    SessionArtifactError,
    create_attempt_directory,
    write_owned_json,
)
from scrutare.engine.session_models import (
    FanOutResult,
    NareRuntime,
    ReanchorOutcome,
    SessionCost,
    SessionOutcome,
    TokenUsage,
)
from scrutare.findings import dedupe_findings, derive_verdict, parse_diff
from scrutare.findings.dedupe import PANEL_GROUPING
from scrutare.findings.models import artifact_data as asdict
from scrutare.findings.verdict import Degradation, MissingPersona, Verdict
from scrutare.findings.verification import (
    AnchorCheck,
    VerificationResult,
    check_anchors,
    finish_reanchor,
)


@dataclass(frozen=True)
class PanelResult:
    """Terminal panel evidence with the initial snapshot and final shared usage."""

    status: Literal["complete", "partial", "failed"]
    verdict: Verdict | None
    initial: FanOutResult
    corrections: tuple[ReanchorOutcome, ...]
    verification: VerificationResult | None
    usage: TokenUsage
    accounting_complete: bool
    run_dir: Path
    # Reported dollars for every session of the review, or unknown (never zero).
    cost: SessionCost = SessionCost()


def _validate_binding(context: _ExecutionContext, hashes: dict[str, str]) -> None:
    validate_prepared_inputs(context.inputs)
    _config_snapshot(context.run_dir, context.config)
    if any(sha256((context.inputs.root / name).read_bytes()).hexdigest() != digest
           for name, digest in hashes.items()):
        raise ReviewInputError("Cannot publish panel: original prepared inputs changed.")


def _correction_inputs(context: _ExecutionContext, check: AnchorCheck
                       ) -> tuple[PersonaReanchorInput, ...]:
    return tuple(
        PersonaReanchorInput(context.inputs, descriptor.persona, make_reanchor_requests(originals))
        for descriptor in context.descriptors
        if (originals := tuple(finding for finding in check.reanchor_requests
                               if finding.persona == descriptor.persona.name))
    )


async def _correct(context: _ExecutionContext, descriptors: tuple[PersonaReanchorInput, ...]
                   ) -> tuple[ReanchorOutcome, ...]:
    # Create every destination before reserving; then reserve synchronously before any task runs.
    attempts = tuple(create_attempt_directory(context.run_dir, d.persona.name, 2,
                                              prepared_root=context.inputs.root)
                     for d in descriptors)
    runtime = context.runtime
    expired = False
    if context.deadline is not None:
        seconds = context.deadline - asyncio.get_running_loop().time()
        expired = seconds <= 0
        if not expired:
            runtime = replace(runtime, timeout_seconds=seconds)
    leases = tuple(None if expired else context.ledger.admit(
        d.persona.name, f"{d.persona.name}/attempt-0002") for d in descriptors)
    outcomes: list[ReanchorOutcome | None] = [None] * len(descriptors)
    tasks: list[asyncio.Task[ReanchorOutcome]] = []
    admitted: list[int] = []
    try:
        for index, (descriptor, attempt, lease) in enumerate(zip(descriptors, attempts, leases)):
            if lease is None:
                outcome = ReanchorOutcome(descriptor.persona.name, "not_started",
                                          "timeout" if expired else "review_budget",
                                          (), False, TokenUsage(), True, 0, 0, None, attempt, 0)
                outcomes[index] = outcome
                write_owned_json(attempt / "result.json", {
                    "schema_version": 1, "scrutare_version": __version__,
                    "nare_version": context.capability.version,
                    "contract": context.capability.contract,
                    "purpose": "reanchor", "requests": [asdict(r) for r in descriptor.requests],
                    **outcome.to_dict(),
                }, prepared_root=context.inputs.root)
    except SessionArtifactError:
        # No correction task exists yet; release reserved zero-use grants on evidence failure.
        for lease in leases:
            if lease is not None:
                context.ledger.settle(lease, TokenUsage(), True)
        raise
    for index, (descriptor, attempt, lease) in enumerate(zip(descriptors, attempts, leases)):
        if lease is not None:
            admitted.append(index)
            tasks.append(asyncio.create_task(run_reanchor_session(
                descriptor, context.config.models.for_persona(descriptor.persona.name), lease,
                ledger=context.ledger, artifact_directory=attempt, runtime=runtime,
                capability=context.capability,
            )))
    completed = await _await_wave(tasks)
    for index, outcome in zip(admitted, completed):
        outcomes[index] = outcome
    return tuple(outcome for outcome in outcomes if outcome is not None)


def _fatal_correction(outcome: ReanchorOutcome) -> bool:
    if outcome.status == "failed" or not outcome.accounting_complete:
        return True
    if outcome.status == "not_started":
        return False
    # Only a known budget stop may lack a correction document after usable initial coverage.
    return not outcome.output_available and not (
        outcome.status == "partial" and outcome.reason == "budget")


def _document(context: _ExecutionContext, result: PanelResult, reason: str,
              inputs_hashes: dict[str, str], config_hash: str,
              descriptors: tuple[PersonaReanchorInput, ...]) -> dict[str, object]:
    verification = result.verification
    return {
        "schema_version": 1, "scrutare_version": __version__,
        "head_sha": context.inputs.head_sha, "strategy": "panel", "convergence_passes": 1,
        "status": result.status, "reason": reason,
        "inputs_sha256": inputs_hashes, "config_sha256": config_hash,
        "initial": {"purpose": "review", "result": result.initial.to_dict()},
        "corrections": [
            {"purpose": "reanchor", "requests": [asdict(r) for r in descriptor.requests],
             "result": outcome.to_dict()}
            for descriptor, outcome in zip(descriptors, result.corrections)
        ],
        "verification": None if verification is None else {
            "accepted": [asdict(finding) for finding in verification.accepted],
            "dropped": [asdict(drop) for drop in verification.dropped],
        },
        "ledger": context.ledger.snapshot(),
    }


def _usable(outcome: SessionOutcome) -> bool:
    return (outcome.status in ("complete", "partial") and outcome.output_available
            and (outcome.accounting_complete
                 or outcome.status == "partial" and outcome.reason in RETAINED_DEADLINES))


def _stopped_early(outcome: SessionOutcome) -> bool:
    # A budget overrun that still answered finished its review; only a session nare cut
    # short (a wrap-up turn, or an unknown stop with valid output) is marked.
    return _usable(outcome) and outcome.reason in (EARLY_STOP, *RETAINED_DEADLINES)


def _coverage(outcome: SessionOutcome) -> MissingPersona:
    """How a persona fell short: no answer at all, or stopped early with findings kept."""
    if not _stopped_early(outcome):
        return MissingPersona(outcome.persona, outcome.status, outcome.reason)
    # The note names nare's own stop (``budget_wrapup``, say) when it gave one.
    reason = outcome.reason if outcome.reason in RETAINED_DEADLINES else (
        outcome.stop_reason or outcome.reason)
    return MissingPersona(outcome.persona, outcome.status, reason, kept_findings=True)


def checks_without_answers(run: Path, config: ReviewConfig, initial: FanOutResult,
                            *, batched: bool = False) -> Verdict | None:
    """Keep independently verified checks when every discovery session stopped.

    Only an ingested check can stand alone. Never promote a damaged capture, a
    failed later phase or any model output from an unsuccessful attempt.
    """
    stops = {"provider", "timeout", "budget", "output_cap", "review_budget",
             "accounting_incomplete", "protocol", "batch_scope"}
    if (not (config.findings.artifacts.enabled or config.inspection.targeted)
            or not initial.outcomes or any(
            _usable(o) or o.reason not in stops for o in initial.outcomes)):
        return None
    checks = verify_artifact_check(run, config)
    if not checks:
        return None
    missing = tuple(MissingPersona(f"{o.persona}-batch-{i}" if batched else o.persona,
                                   o.status, o.reason)
                    for i, o in enumerate(initial.outcomes, start=1))
    return derive_verdict((), config.verdict, checks=checks, none_finished=True, missing=missing,
                          evidence_version=2 if config.findings.evidence == "v2" else 1)


async def run_panel(run_dir: Path, config: ReviewConfig, *, runtime: NareRuntime,
                    partial_coverage: bool = False) -> PanelResult:
    """Produce replay-compatible final evidence, withholding verdicts on incomplete coverage.

    With ``partial_coverage``, a persona that did not finish (a budget stop without an
    answer, a provider failure, an unadmitted session) no longer voids the review: the
    verdict covers the personas that finished, names the others, and never approves. A
    persona that stopped early but still answered keeps its findings and is named as
    stopped early. When no persona answered within the budget or a batch timed out,
    the verdict says no persona finished.
    Independent artifact warnings can also stand alone on model failure. The default
    keeps the all-or-nothing rule for callers that manage their own coverage.
    """
    preflight_panel(run_dir)
    context = await _prepare_execution(run_dir, config, runtime=runtime)
    hashes = prepared_content_hashes(context.inputs)
    config_hash = sha256(encode_panel(config.to_dict())).hexdigest()
    try:
        initial = await _run_initial_wave(context)
    except (ReviewInputError, SessionArtifactError):
        # Preserve a diagnostic when the owned destination is still safe. The initial
        # executor may have retained outcomes only in its session files before raising.
        publish_panel(context.run_dir, context.inputs.root, {
            "schema_version": 1, "scrutare_version": __version__,
            "head_sha": context.inputs.head_sha, "strategy": "panel", "convergence_passes": 1,
            "status": "failed", "reason": "initial_evidence",
            "inputs_sha256": hashes, "config_sha256": config_hash,
            "initial": {"purpose": "review", "result": None}, "corrections": [],
            "verification": None, "ledger": context.ledger.snapshot(),
        }, None)
        raise
    corrections: tuple[ReanchorOutcome, ...] = ()
    descriptors: tuple[PersonaReanchorInput, ...] = ()
    verification = None
    verdict = None
    degradation: Degradation | None = None
    reason = "initial"
    status: Literal["complete", "partial", "failed"] = "failed"
    # A persona that stopped early did not finish: the all-or-nothing rule withholds the
    # verdict for it as for any other unfinished persona.
    stopped = any(_stopped_early(outcome) for outcome in initial.outcomes)
    eligible = context.ledger.accounting_complete and not stopped and all(
        _usable(outcome) for outcome in initial.outcomes)
    missing: tuple[MissingPersona, ...] = ()
    # Once a missing persona left the ledger uncertain, nothing more is admitted: any
    # correction is then denied, which drops its originals instead of voiding the review.
    sealed = False
    unfinished = tuple(outcome for outcome in initial.outcomes if not _usable(outcome))
    # A timeout can seal the ledger before later batches start. Do not turn an
    # outage alone, malformed output or damaged evidence into a completed review.
    stops = {o.reason for o in unfinished}
    budget_stops = {"budget", "review_budget"}
    batch_timeout = config.inspection.batch_lines is not None and "timeout" in stops
    allowed = budget_stops | {"provider"}
    if batch_timeout:
        allowed.update(("timeout", "accounting_incomplete"))
    none_finished = (len(unfinished) == len(initial.outcomes) and stops <= allowed
                     and (batch_timeout or bool(stops & budget_stops)))
    if partial_coverage and not config.findings.assessment.enabled:
        if not eligible and unfinished and (len(unfinished) < len(initial.outcomes)
                                            or none_finished):
            eligible, sealed = True, not context.ledger.accounting_complete
        elif not eligible and stopped and all(_usable(outcome) for outcome in initial.outcomes):
            # Every persona answered, some only after stopping early: their findings
            # count, marked below.
            eligible, sealed = True, not context.ledger.accounting_complete
        if eligible:
            # A persona that stopped early but still answered (a budget wrap-up turn, or
            # an unknown stop with valid output) adds its findings, marked.
            missing = tuple(replace(_coverage(outcome),
                                    persona=f"{outcome.persona}-batch-{index}")
                            if context.batches else _coverage(outcome)
                            for index, outcome in enumerate(initial.outcomes, start=1)
                            if not _usable(outcome) or _stopped_early(outcome))
    none_finished = none_finished and bool(missing)
    if config.findings.assessment.enabled and initial.partial:
        eligible, reason, status = False, "discovery_incomplete", "partial"
    try:
        _validate_binding(context, hashes)
        if eligible:
            anchors = parse_diff((context.inputs.root / "diff.patch").read_bytes())
            check = check_anchors((finding for outcome in initial.outcomes
                                   if _usable(outcome) for finding in outcome.findings),
                                  anchors)
            descriptors = _correction_inputs(context, check)
            corrections = await _correct(context, descriptors)
            reason = "correction"
            if (context.ledger.accounting_complete or sealed) and not any(
                    _fatal_correction(outcome) for outcome in corrections):
                verification = finish_reanchor(
                    check, (c for outcome in corrections for c in outcome.corrections),
                    trace_policy=config.verdict if config.findings.match_reanchored_lines else None,
                    root=context.inputs.root)
                status = ("partial" if initial.partial or missing or any(
                    outcome.status != "complete" for outcome in corrections) else "complete")
                reason = "converged"
                accepted = verification.accepted
                unresolved: tuple[str, ...] = ()
                if config.findings.assessment.enabled and status != "complete":
                    reason = "assessment_incomplete"
                elif config.findings.assessment.enabled:
                    from scrutare.engine.assessment import assess_candidates, assessment_fallback
                    assessment = await assess_candidates(context, accepted)
                    if assessment.status != "complete":
                        # Opt-in: a measured overrun keeps the anchor-validated findings.
                        degradation = assessment_fallback(context, assessment)
                        if degradation is None:
                            status, reason = assessment.status, "assessment_incomplete"
                        else:
                            status, reason = "partial", "assessment_overrun_fallback"
                    else:
                        accepted = assessment.retained
                        unresolved = assessment.unresolved_blocking(
                            config.verdict.blocking_categories)
                        if unresolved:
                            status, reason = "partial", "semantic_uncertainty"
                if reason != "assessment_incomplete":
                    # Independent personas often raise one defect each in their own
                    # words: one comment credits them all and counts once.
                    verdict = derive_verdict(
                        dedupe_findings(accepted, grouping=PANEL_GROUPING), config.verdict,
                        evidence_version=2 if config.findings.evidence == "v2" else 1,
                        unresolved_candidates=unresolved, grouping=PANEL_GROUPING,
                        missing=missing, none_finished=none_finished,
                        dropped_blockers=verification.dropped_blockers(config.verdict))
                    if degradation is not None:
                        # Default runs keep the established call exactly.
                        verdict = replace(verdict, degradation=degradation)
        _validate_binding(context, hashes)
        if partial_coverage and verdict is None and reason in ("initial", "discovery_incomplete"):
            verdict = checks_without_answers(context.run_dir, config, initial,
                                             batched=bool(context.batches))
            if verdict is not None:
                status, missing = "partial", verdict.missing
        if missing and verdict is not None and config.inspection.batch_lines is not None:
            files = batch_files((context.inputs.root / "diff.patch").read_bytes(),
                                config.inspection.batch_lines, initial.outcomes[0].persona)
            missing = tuple(replace(item, files=files[item.persona]) for item in missing)
            verdict = replace(verdict, missing=missing)
            _validate_binding(context, hashes)
    except ReviewInputError:
        status, reason, verdict = "failed", "inputs", None
    except SessionArtifactError:
        status, reason, verdict = "failed", "artifacts", None
    result = PanelResult(status, verdict, initial, corrections, verification, context.ledger.usage,
                         context.ledger.accounting_complete, context.run_dir,
                         context.ledger.cost)
    document = _document(context, result, reason, hashes, config_hash, descriptors)
    if degradation is not None and verdict is not None:
        document["degraded"] = degradation.to_dict()
    if missing and verdict is not None:
        document["incomplete_coverage"] = verdict.to_dict()["incomplete_coverage"]
    publish_panel(context.run_dir, context.inputs.root, document, verdict)
    return result
