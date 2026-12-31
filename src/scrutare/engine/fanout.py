"""One concurrent, budget-admitted wave producing candidate session records."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

from scrutare import __version__
from scrutare.config import ReviewConfig
from scrutare.engine.budgets import BudgetLease, ReviewBudgetLedger
from scrutare.engine.deadline import RETAINED_DEADLINES
from scrutare.engine.nare_session import (
    inspect_nare_runtime,
    require_findings_options,
    require_rail_options,
    run_persona_session,
)
from scrutare.engine.persona_inputs import PersonaReviewInput, prepare_persona_inputs
from scrutare.engine.review_inputs import (
    PreparedReviewInputs,
    prepare_review_inputs,
    prepared_content_hashes,
    validate_prepared_inputs,
)
from scrutare.engine.routing import plan_routing
from scrutare.engine.session_artifacts import (
    SessionArtifactError,
    _directory,
    create_attempt_directory,
    write_owned_json,
)
from scrutare.engine.session_models import (
    FanOutResult,
    NareCapability,
    NareRuntime,
    SessionOutcome,
    TokenUsage,
)
from scrutare.personas import PersonaDefinition
from scrutare.personas.registry import procedure_record


def _reserve_wave(run: Path) -> None:
    """Reserve the whole wave exclusively before inspection or child execution."""
    try:
        with _directory(run) as parent:
            try:
                os.stat("fanout.json", dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise SessionArtifactError("Cannot reserve wave: existing fanout artifact.")
            os.mkdir("sessions", mode=0o700, dir_fd=parent)
    except OSError:
        raise SessionArtifactError(
            "Cannot reserve wave: existing or unsafe session artifact."
        ) from None


@dataclass(frozen=True)
class _ExecutionContext:
    """One prepared run and its live ledger shared across fresh invocation phases."""

    inputs: PreparedReviewInputs
    descriptors: tuple[PersonaReviewInput, ...]
    ledger: ReviewBudgetLedger
    capability: NareCapability
    runtime: NareRuntime
    config: ReviewConfig
    run_dir: Path
    initial_attempts: tuple[Path, ...]
    initial_leases: tuple[BudgetLease | None, ...]
    assessment_persona: str | None = None
    routing: dict[str, Any] | None = None
    batches: int = 0
    deadline: float | None = None


async def _prepare_execution(
    run_dir: Path, config: ReviewConfig, *, runtime: NareRuntime,
    budget_personas: tuple[str, ...] = (),
) -> _ExecutionContext:
    """Prepare and reserve every ordered initial grant before inspecting the runtime."""
    inputs = prepare_review_inputs(run_dir, config)
    routing_record = None
    entries = config.personas
    if config.routing.enabled:
        import json
        focus = json.loads((inputs.root / "routing-focus.json").read_bytes())
        plan = plan_routing(json.loads((inputs.root / "files.json").read_bytes()),
                            tuple(focus["global_supporting_paths"]), config)
        entries = plan.personas
        routing_record = plan.record
    descriptors = prepare_persona_inputs(
        inputs, entries, procedures=config.inspection.procedures,
    )
    run = inputs.root.parent
    _reserve_wave(run)
    names = tuple(d.persona.name for d in descriptors) + budget_personas
    assessor = None
    reserved = None
    if config.findings.assessment.enabled:
        assessor = "evidence-assessor"
        while assessor in names:
            assessor += "-assessor"
        reserved = {assessor: config.findings.assessment.tokens}
        names += (assessor,)
    # An opt-in discussion allowance is carved out of the ceiling before discovery is split.
    phases = ({"discussion": config.findings.discussion.tokens}
              if config.findings.discussion.tokens is not None else None)
    findings = config.findings
    ledger = ReviewBudgetLedger(names, config.budgets, reserved_allocations=reserved,
                                phase_allowances=phases, protect_reservations=(
                                    findings.assessment.overrun != "void"
                                    or findings.discussion.overrun != "void"))
    attempts = tuple(
        create_attempt_directory(run, d.persona.name, prepared_root=inputs.root)
        for d in descriptors
    )
    # Admission is synchronous and ordered: no child can spend before every grant is reserved.
    batches = len(list(inputs.root.glob("batch-*.patch")))
    leases = tuple(
        ledger.admit(d.persona.name, f"{d.persona.name}/attempt-0001",
                     remaining_tasks=batches or 1) for d in descriptors
    )
    if routing_record is not None:
        routing_record = {**routing_record, "inputs_sha256": prepared_content_hashes(inputs),
                          "allocations": dict(ledger.allocations),
                          "allocated_total": sum(ledger.allocations.values()),
                          "review_ceiling": config.budgets.review_max_tokens,
                          "configured_per_persona_ceiling": config.budgets.per_persona_tokens,
                          "reserved_phase_personas": [*budget_personas,
                              *((assessor,) if assessor is not None else ())]}
        if phases is not None:
            routing_record["phase_allowances"] = dict(phases)
        write_owned_json(run / "routing.json", routing_record, prepared_root=inputs.root)
    capability = await inspect_nare_runtime(runtime)
    require_rail_options(config.models, capability)
    require_findings_options(config.findings, capability)
    deadline = (asyncio.get_running_loop().time() + runtime.timeout_seconds
                if config.inspection.batch_lines is not None else None)
    return _ExecutionContext(inputs, descriptors, ledger, capability, runtime, config, run,
                             attempts, leases, assessment_persona=assessor,
                             routing=routing_record, batches=batches, deadline=deadline)


_Outcome = TypeVar("_Outcome")


async def _await_wave(tasks: list[asyncio.Task[_Outcome]]) -> list[_Outcome]:
    """Await admitted work in order and finish cleanup before propagating any failure."""
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        # Repeated cancellation cannot cut short process-group cleanup in the executor.
        cleanup = asyncio.gather(*tasks, return_exceptions=True)
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        raise


def _skipped(context: _ExecutionContext, name: str, attempt: Path, reason: str) -> SessionOutcome:
    outcome = SessionOutcome(name, "not_started", reason, (), False, TokenUsage(),
                             True, 0, 0, None, attempt, 0)
    write_owned_json(attempt / "result.json", {
        "schema_version": 1, "scrutare_version": __version__,
        "nare_version": context.capability.version, "contract": context.capability.contract,
        **outcome.to_dict(),
    }, prepared_root=context.inputs.root)
    return outcome


# Stops that say nothing about the evidence. Damaged or refused evidence ends the review.
_CONTINUE_AFTER = frozenset({"timeout", "provider", *RETAINED_DEADLINES})


async def _run_batches(context: _ExecutionContext) -> tuple[SessionOutcome, ...]:
    """Fresh transcripts, one reviewer. Return unused time and tokens to later tasks."""
    assert context.deadline is not None
    descriptor, = context.descriptors
    name = descriptor.persona.name
    results = []
    continuing = context.config.inspection.continue_batches
    for index in range(context.batches):
        left = context.batches - index
        if index == 0:
            attempt, = context.initial_attempts
            lease, = context.initial_leases
        else:
            # attempt-0002 belongs to the panel's single anchor correction.
            attempt = create_attempt_directory(context.run_dir, name, index + 2,
                                               prepared_root=context.inputs.root)
            lease = context.ledger.admit(name, f"{name}/{attempt.name}", remaining_tasks=left,
                                         continuing=continuing)
        seconds = context.deadline - asyncio.get_running_loop().time()
        if lease is None or seconds <= 0:
            if lease is not None:
                context.ledger.settle(lease, TokenUsage(), True)
            why = ("timeout" if seconds <= 0 else "review_budget"
                   if context.ledger.admits(continuing=continuing) else "accounting_incomplete")
            results.append(_skipped(context, name, attempt, why))
            continue
        outcome = await run_persona_session(
            replace(descriptor, batch=index + 1), context.config.models.for_persona(name),
            lease, ledger=context.ledger, artifact_directory=attempt,
            runtime=replace(context.runtime, timeout_seconds=seconds / left),
            capability=context.capability)
        results.append(outcome)
        if continuing and not outcome.accounting_complete and outcome.reason in _CONTINUE_AFTER:
            context.ledger.charge_in_full(lease)
    return tuple(results)


async def _concurrent(context: _ExecutionContext) -> tuple[SessionOutcome, ...]:
    descriptors, ledger = context.descriptors, context.ledger
    config, runtime, capability = context.config, context.runtime, context.capability
    attempts, leases = context.initial_attempts, context.initial_leases
    tasks: list[asyncio.Task[SessionOutcome]] = []
    admitted: list[int] = []
    outcomes: list[SessionOutcome | None] = [None] * len(descriptors)
    for index, (descriptor, attempt, lease) in enumerate(zip(descriptors, attempts, leases)):
        if lease is None:
            outcomes[index] = _skipped(context, descriptor.persona.name, attempt, "review_budget")
    for index, (descriptor, attempt, lease) in enumerate(zip(descriptors, attempts, leases)):
        if lease is not None:
            admitted.append(index)
            tasks.append(
                asyncio.create_task(
                    run_persona_session(
                        descriptor,
                        config.models.for_persona(descriptor.persona.name),
                        lease,
                        ledger=ledger,
                        artifact_directory=attempt,
                        runtime=runtime,
                        capability=capability,
                    )
                )
            )
    completed = await _await_wave(tasks)
    for index, outcome in zip(admitted, completed):
        outcomes[index] = outcome
    return tuple(outcome for outcome in outcomes if outcome is not None)


async def _run_initial_wave(context: _ExecutionContext) -> FanOutResult:
    """Settle initial sessions and preserve their immutable manifest beside the live ledger."""
    inputs, descriptors, ledger = context.inputs, context.descriptors, context.ledger
    config, capability, run = context.config, context.capability, context.run_dir
    ordered = await (_run_batches(context) if context.batches else _concurrent(context))
    snapshot = ledger.snapshot()
    result = FanOutResult(
        outcomes=ordered,
        failed=any(o.status == "failed" for o in ordered),
        partial=(
            any(o.status in ("partial", "not_started") for o in ordered)
            or not ledger.accounting_complete
        ),
        usage=ledger.usage,
        review_exhausted=ledger.exhausted,
        review_overshoot_tokens=max(0, ledger.usage.total - config.budgets.review_max_tokens),
    )
    validate_prepared_inputs(inputs)
    write_owned_json(
        run / "fanout.json",
        {
            "schema_version": 1,
            "scrutare_version": __version__,
            "head_sha": inputs.head_sha,
            "nare_version": capability.version,
            "contract": capability.contract,
            "personas": [
                {
                    "name": d.persona.name,
                    "system_prompt": d.persona.system_prompt,
                    "procedure": procedure_record(
                        d.persona, procedures=config.inspection.procedures,
                        inline=any(isinstance(p, PersonaDefinition)
                                   and p.name == d.persona.name for p in (
                                       *config.personas,
                                       *(r.persona for r in config.routing.rules))),
                    ),
                    "rail": config.models.rail_record(config.models.for_persona(d.persona.name)),
                }
                for d in descriptors
            ],
            "inputs_sha256": prepared_content_hashes(inputs),
            **({"routing": context.routing} if context.routing is not None else {}),
            "result": result.to_dict(),
            "ledger": snapshot,
        },
        prepared_root=inputs.root,
    )
    return result


async def fan_out(run_dir: Path, config: ReviewConfig, *, runtime: NareRuntime) -> FanOutResult:
    """Review the exact prepared capture once, leaving verification and verdicts to callers."""
    context = await _prepare_execution(run_dir, config, runtime=runtime)
    return await _run_initial_wave(context)
