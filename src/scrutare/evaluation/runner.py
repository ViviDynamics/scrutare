"""Explicit non-posting experiments through the production nare engine."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

from scrutare import __version__
from scrutare.config import (
    AnalysisSettings,
    AssessmentSettings,
    BudgetSettings,
    DiscussionSettings,
    FindingSettings,
    InspectionSettings,
    ReviewConfig,
)
from scrutare.engine import assessment_inputs, discussion_inputs
from scrutare.engine.assessment_inputs import assessor_persona
from scrutare.engine.budgets import ReviewBudgetLedger
from scrutare.engine.nare_session import (
    inspect_nare_runtime,
    require_findings_options,
    require_structured_output,
)
from scrutare.engine.preflight import run_preflight
from scrutare.engine.recovery import (
    RULE_A,
    attempt_record,
    retryable_sessions,
    select_attempt,
    sum_usage,
)
from scrutare.engine.repository_context import capture_repository_context, encoded
from scrutare.engine.repository_snapshot import RepositorySnapshot
from scrutare.engine.review_inputs import (
    PreparedReviewInputs,
    prepare_review_inputs,
    prepared_content_hashes,
)
from scrutare.engine.routing import plan_routing
from scrutare.engine.session_models import NareRuntime, TokenUsage
from scrutare.engine.static_analysis import capture_static_analysis, read_capture
from scrutare.engine.strategy import run_review
from scrutare.evaluation.corpus import Case, parse_json, read_json, source_contents
from scrutare.evaluation.focused_trace import discussion_trace
from scrutare.evaluation.transient import (
    model_repetition_failures,
    transient_provider_failures,
)
from scrutare.personas import PersonaDefinition, load_persona, resolve_personas
from scrutare.personas.registry import procedure_record
from scrutare.provenance import write_artifact_manifest

# Halts a campaign may resume after: the rail failed, never the model or the protocol.
RESUME_REASONS = ('transport', 'gateway', 'preflight', 'launch')
# Snapshot fields a launch fills in after its identity is fixed; a resume checks the nare
# fields against the runtime and records its own preflight in its segment.
_LATER_SNAPSHOT_FIELDS = ('nare_version', 'nare_contract', 'nare_structured_output',
                          'preflight', 'case_variants')


def _normalized(data: Any) -> Any:
    return json.loads(json.dumps(data, sort_keys=True, allow_nan=False))


def _identity(snapshot: dict[str, Any]) -> Any:
    return _normalized({key: value for key, value in snapshot.items()
                        if key not in _LATER_SNAPSHOT_FIELDS})


def _replace_json(path: Path, data: Any) -> None:
    temporary = path.with_name(path.name + '.next')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')
    temporary.replace(path)


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        record = read_json(path)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _final(record: dict[str, Any] | None) -> bool:
    """A retained cell outcome no resume may rerun: anything not stopped by the halt."""
    return record is not None and record.get('status') != 'missing' and record.get(
        'error') != 'Interrupted' and all(attempt.get('error') != 'Interrupted'
                                         for attempt in record.get('attempts', []))


def _pending_replay(record: dict[str, Any]) -> bool:
    """A rule A original whose one replay is still owed."""
    attempts = record.get('attempts', [])
    return len(attempts) == 1 and bool(attempts[0].get('retryable_session_failures'))


def write_json(path: Path, data: Any) -> None:
    with path.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')


def comparison_configs(config: ReviewConfig, *, comparison_set: str = 'baseline',
                       variant_names: tuple[str, ...] | None = None,
                       assessment_tokens: int | None = None
                       ) -> dict[str, ReviewConfig]:
    """Select explicit arms in their comparison order; never invent or reorder one.

    `assessment_tokens` replaces the default one-fifth assessor reservation in every
    assessed arm. The total ceiling is unchanged, so the reviewers share the rest.
    """
    variants = _comparison_configs(config, comparison_set=comparison_set,
                                   assessment_tokens=assessment_tokens)
    if variant_names is None:
        return variants
    if (not isinstance(variant_names, tuple) or not variant_names
            or len(set(variant_names)) != len(variant_names)
            or any(name not in variants for name in variant_names)):
        raise ValueError('variant selection requires distinct arms of the comparison set')
    selected = {name: value for name, value in variants.items() if name in variant_names}
    if assessment_tokens is not None and not any(
            value.findings.assessment.enabled for value in selected.values()):
        raise ValueError('assessment reservation requires a selected arm with an assessor')
    return selected


def _comparison_configs(config: ReviewConfig, *, comparison_set: str = 'baseline',
                        assessment_tokens: int | None = None) -> dict[str, ReviewConfig]:
    """Freeze current roster, shared rail and total cap; reserve a fifth debate chair quota."""
    if comparison_set not in ('baseline', 'procedures', 'architectures', 'focused'):
        raise ValueError('unknown comparison set')
    if config.models.overrides:
        raise ValueError('comparison requires a single fixed model rail without overrides')
    total = config.budgets.review_max_tokens
    # Every arm keeps the configured final answer turn, so arms differ only where compared.
    wrapup = config.budgets.wrapup
    if total < 5:
        raise ValueError('comparison total ceiling must support five participants')
    roster = ('senior-dev', 'junior-dev', 'security', 'devops')
    # The bound assumes assessed arms use exactly this fixed roster; an assessed arm with
    # more reviewers would need a tighter one to keep every grant positive.
    if assessment_tokens is not None and (
            comparison_set not in ('architectures', 'focused')
            or type(assessment_tokens) is not int
            or not 0 < assessment_tokens <= total - len(roster)):
        raise ValueError('assessment reservation requires an assessed comparison set and a '
                         'positive integer that leaves every reviewer a grant')
    if comparison_set in ('architectures', 'focused'):
        base = replace(config, strategy='panel', personas=roster,
            budgets=BudgetSettings((total + 3) // 4, total, wrapup),
            context=replace(config.context, enabled=False),
            findings=FindingSettings(artifacts=config.findings.artifacts),
            inspection=InspectionSettings(),
            analysis=AnalysisSettings(), routing=replace(config.routing, enabled=False))
        context = replace(base, context=replace(base.context, enabled=True))
        procedures = replace(context, inspection=InspectionSettings('v1'))
        # The opt-in citation correction applies to every arm whose findings carry citations.
        protocol = config.findings.protocol_correction
        correction = config.findings.citation_correction
        # So does the in-session citation check, with its correction budget and read hold.
        check = replace(FindingSettings('v2', artifacts=config.findings.artifacts),
                        citation_correction=correction,
                        protocol_correction=protocol,
                        citation_check=config.findings.citation_check,
                        max_corrections=config.findings.max_corrections,
                        cited_reads=config.findings.cited_reads)
        evidence = replace(procedures, findings=check)
        assessed = replace(evidence, findings=replace(check, assessment=AssessmentSettings(
            True, total // 5 if assessment_tokens is None else assessment_tokens)))
        if comparison_set == 'focused':
            discussion = replace(assessed, strategy='debate',
                findings=replace(assessed.findings, discussion=DiscussionSettings(True)))
            return {'aggregate': evidence, 'assessed': assessed,
                'focused1': replace(discussion, rounds=replace(config.rounds, max=1)),
                'focused3': replace(discussion, rounds=replace(config.rounds, max=3))}
        return {'baseline': base, 'context': context, 'procedures': procedures,
            'evidence': evidence,
            'assessment': assessed,
            'tools': replace(assessed, analysis=AnalysisSettings(True)),
            'routing': replace(evidence, routing=replace(config.routing, enabled=True))}
    if comparison_set == 'procedures':
        return {name: replace(config, strategy='panel', personas=names,
                    inspection=InspectionSettings(cast(Literal['baseline', 'v1'], profile)),
                    budgets=BudgetSettings(total // len(names), total, wrapup))
                for name, names, profile in (
                    ('current4', roster, 'baseline'), ('revised4', roster, 'v1'),
                    ('revised5', (*roster, 'testing-verification'), 'v1'))}
    return {
        'senior': replace(config, strategy='panel', personas=('senior-dev',),
                          budgets=BudgetSettings(total, total, wrapup)),
        'panel': replace(config, strategy='panel', personas=roster,
                         budgets=BudgetSettings(total // 4, total, wrapup)),
        'debate': replace(config, strategy='debate', personas=roster,
                          budgets=BudgetSettings(total // 5, total, wrapup)),
    }


def _observed_usage(directory: Path) -> TokenUsage:
    """Recover disjoint session counters or a later aggregate, never sum both.

    Interrupted sessions write their own outcomes before propagating cancellation;
    a panel aggregate may therefore be absent or lag those durable outcomes.
    Missing or invalid evidence remains unknown, so this is always a lower bound.
    """
    fields = ('input', 'output', 'cache_read', 'cache_write')
    session_totals = dict.fromkeys(fields, 0)
    seen = set()
    for path in sorted(directory.glob('sessions/*/attempt-*/result.json')):
        try:
            saved = read_json(path)
            usage = TokenUsage(**{key: saved['usage'][key] for key in fields})
            session_key = saved['session_key']
            if session_key in seen:
                continue
            seen.add(session_key)
            for key in fields:
                session_totals[key] += getattr(usage, key)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    recovered = session_totals.copy()
    for name in ('panel.json', 'debate.json'):
        try:
            saved = read_json(directory / name)
            usage = TokenUsage(**{key: saved['ledger']['usage'][key] for key in fields})
            for key in fields:
                recovered[key] = max(recovered[key], getattr(usage, key))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return TokenUsage(**recovered)


async def run_experiment(cases: tuple[Case, ...], config: ReviewConfig, output: Path, *,
                         runtime: NareRuntime, evidence_kind: str = 'model', concurrency: int = 1,
                         comparison_set: str = 'baseline',
                         variant_names: tuple[str, ...] | None = None,
                         transient_retries: int = 0,
                         transient_retry_delay_seconds: float = 0.0,
                         transient_retry_budget: int | None = None,
                         assessment_tokens: int | None = None,
                         qualification_rule_a: bool = False,
                         resume: str | None = None,
                         screen: dict[str, Any] | None = None,
                         ) -> dict[str, Any]:
    """Fresh 3-repeat job; ordinary CI calls this only with explicitly offline evidence.

    A cell interrupted only by upstream HTTP 5xx may rerun in a fresh directory
    up to `transient_retries` times, within `transient_retry_budget` reruns for the
    whole job when one is given. Every attempt stays on disk and in its record.

    `resume` continues a rule A campaign in `output` after an infrastructure halt, under
    the same freeze. Its value is the halt's declared kind (`RESUME_REASONS`). Every cell
    with a retained outcome keeps it untouched; a cell the halt stopped is moved under
    `_halted/` with its spend recorded and runs again from its frozen inputs; unstarted
    cells run as frozen. Anything that changed since the freeze refuses the resume.
    `screen`, when given, is the screening manifest this job runs under, recorded in
    the snapshot so the screen gate can tell a screen from a full qualification.
    """
    if (evidence_kind not in ('model', 'offline') or not cases
            or type(concurrency) is not int or not 1 <= concurrency <= 32):
        raise ValueError('nonempty cases and model/offline evidence kind required')
    if (type(transient_retries) is not int or not 0 <= transient_retries <= 5
            or type(transient_retry_delay_seconds) not in (int, float)
            or not 0 <= transient_retry_delay_seconds <= 600
            or transient_retry_budget is not None and (
                type(transient_retry_budget) is not int or transient_retry_budget < 0)):
        raise ValueError('transient retry policy requires 0-5 retries, 0-600 seconds and a '
                         'nonnegative job budget')
    if type(qualification_rule_a) is not bool or qualification_rule_a and transient_retries:
        raise ValueError('rule A requires a boolean and cannot combine with transient retries')
    if resume is not None and (resume not in RESUME_REASONS or not qualification_rule_a):
        raise ValueError('a resume needs rule A and a halt kind among '
                         + ', '.join(RESUME_REASONS))
    if screen is not None and not qualification_rule_a:
        raise ValueError('a screen runs under rule A, like the qualification it screens for')
    variants = comparison_configs(config, comparison_set=comparison_set,
                                  variant_names=variant_names,
                                  assessment_tokens=assessment_tokens)
    needs_context = any(v.context.enabled for v in variants.values())
    needs_analysis = any(v.analysis.enabled for v in variants.values())
    # Freeze before the first await; snapshot hashes and every repeat use these bytes.
    captures = {case.id: {name: (case.capture / name).read_bytes()
                         for name in ('diff.patch', 'files.json', 'metadata.json')}
                for case in cases}
    analysis_captures = {case.id: read_capture(case.analysis_capture)
                         if case.analysis_capture is not None else None
                         for case in cases} if needs_analysis else {}
    context_clients: dict[str, RepositorySnapshot] = {}
    context_sources: dict[str, dict[str, Any]] = {}
    derived_metadata: dict[str, bytes] = {}
    if needs_context:
        for case in cases:
            if not case.context_sources:
                raise ValueError('context evaluation requires explicit corpus source declarations')
            metadata = parse_json(captures[case.id]['metadata.json'])
            snapshots: dict[tuple[str, str], dict[str, bytes]] = {}
            transformations = []
            for side in case.context_sources:
                key = side.repository, side.revision
                contents = source_contents(side.directory)
                if key in snapshots and snapshots[key] != contents:
                    raise ValueError('corpus snapshot identity binds inconsistent source bytes')
                snapshots[key] = contents
                captured = metadata['pull_request'][side.side]
                if captured['sha'] != side.revision:
                    raise ValueError('corpus source revision changed after loading')
                identity = captured.get('repo')
                if (side.side == 'base' and not isinstance(identity, dict)
                        or identity is not None and not isinstance(identity, dict)):
                    raise ValueError('corpus source captured identity is missing or malformed')
                if identity is not None and identity.get('full_name') != side.repository:
                    raise ValueError('corpus source identity changed after loading')
                if identity is None:
                    captured['repo'] = {'full_name': side.repository}
                    transformations.append({'side': side.side, 'field': 'repo',
                                            'original': None, 'declared': captured['repo']})
            client = RepositorySnapshot(snapshots)
            context_clients[case.id] = client
            context_sources[case.id] = {**client.provenance(),
                'metadata_transformations': transformations,
                'original_metadata_sha256': hashlib.sha256(
                    captures[case.id]['metadata.json']).hexdigest()}
            derived_metadata[case.id] = encoded(metadata)
    defect_cases = {case.id for case in cases if read_json(case.labels).get('defects')} \
        if qualification_rule_a else set()
    label_hashes = {case.id: hashlib.sha256(case.labels.read_bytes()).hexdigest()
                    for case in cases}
    # Resolved, so every launch and resume of a campaign names its paths the same way.
    output = output.resolve()
    previous: dict[str, Any] | None = None
    if resume is not None:
        try:
            previous = read_json(output / 'experiment.json')
            frozen = read_json(output / 'snapshot.json')
            segments = read_json(output / 'segments.json')
        except (OSError, ValueError) as error:
            raise ValueError('a resume needs a campaign with snapshot, experiment and '
                             'segment records') from error
        if previous.get('status') == 'complete':
            raise ValueError('the campaign is complete; there is nothing to resume')
    # Opt-in, and before the output directory, which is this job's one-run claim: a route
    # that cannot answer raises PreflightError having claimed and spent nothing.
    preflight = await run_preflight(config, runtime)
    if resume is None:
        output.mkdir(parents=True, exist_ok=False)
    snapshot: dict[str, Any] = {
        'schema_version': 1, 'scrutare_version': __version__, 'evidence_kind': evidence_kind,
        'nare_version': None, 'nare_contract': None,
        'runtime': {**asdict(runtime), 'executable': str(runtime.executable)},
        'repeats': 3, 'concurrency': concurrency,
        'expected_runs': [{'run_id': f'{case.id}/{variant}/{repeat}', 'case_id': case.id,
                           'variant': variant, 'repeat': repeat}
                          for case in cases for variant in variants for repeat in range(1, 4)],
        'configs': {name: value.to_dict() for name, value in variants.items()},
        'comparison_set': comparison_set,
        'variant_selection': list(variants),
        'assessment_tokens': assessment_tokens,
        'transient_retry': {
            'max_retries': transient_retries, 'delay_seconds': transient_retry_delay_seconds,
            'max_job_retries': transient_retry_budget,
            'eligibility': 'attempt incomplete without evaluator error; every native session '
                           'complete, not started, or failed with a retained provider HTTP 5xx',
            'accounting': 'usage is the final attempt; retry_usage sums earlier attempts as '
                          'a lower bound; latency_seconds spans all attempts and waits; '
                          'each attempt has its own review ceiling'},
        'variant_personas': {variant: {name: {
                'profile': value.inspection.procedures,
                'system_prompt': load_persona(
                    name, procedures=value.inspection.procedures).system_prompt,
                'system_prompt_sha256': hashlib.sha256(load_persona(
                    name, procedures=value.inspection.procedures
                    ).system_prompt.encode()).hexdigest()}
                for name in value.personas if isinstance(name, str)}
                for variant, value in variants.items()},
        'personas': {name: load_persona(name).system_prompt for name in
                    variants.get('panel', next(iter(variants.values()))).personas
                     if isinstance(name, str)},
        'cases': [{'id': case.id, 'split': case.split, 'domain': case.domain,
                   'capture_sha256': {name: hashlib.sha256(data).hexdigest()
                                      for name, data in captures[case.id].items()},
                   'labels_sha256': label_hashes[case.id],
                   **({'analysis_source_sha256': hashlib.sha256(
                       cast(bytes, analysis_captures[case.id]))
                       .hexdigest() if analysis_captures[case.id] is not None else None}
                      if needs_analysis else {}),
                   **({'context_source': context_sources[case.id]} if needs_context
                      else {})}
                  for case in cases],
    }
    if preflight is not None:
        snapshot['preflight'] = preflight.to_dict()
    if qualification_rule_a:
        snapshot['qualification'] = RULE_A
    if screen is not None:
        snapshot['screen'] = screen
    if resume is not None and _identity(snapshot) != _identity(frozen):
        changed = sorted(key for key in set(snapshot) | set(frozen)
                         if key not in _LATER_SNAPSHOT_FIELDS
                         and _normalized(snapshot.get(key)) != _normalized(frozen.get(key)))
        raise ValueError('the campaign changed since its freeze: ' + ', '.join(changed))
    def prepare(directory: Path, case: Case, conf: ReviewConfig) -> PreparedReviewInputs:
        """Materialize one attempt from the bytes frozen above, never from the corpus."""
        directory.mkdir(parents=True)
        for name, data in captures[case.id].items():
            (directory / name).write_bytes(data)
        write_json(directory / 'config.json', conf.to_dict())
        write_json(directory / 'config.yaml', conf.to_dict())
        if conf.context.enabled:
            (directory / 'metadata.original.json').write_bytes(
                captures[case.id]['metadata.json'])
            (directory / 'metadata.json').write_bytes(derived_metadata[case.id])
            capture_repository_context(context_clients[case.id], directory, conf,
                                       source=context_clients[case.id].provenance())
        capture_static_analysis(directory, conf,
                                capture_bytes=analysis_captures.get(case.id)
                                if conf.analysis.enabled else None)
        if qualification_rule_a:
            write_json(directory / 'qualification-policy.json', RULE_A)
        return prepare_review_inputs(directory, conf)

    # Prepare every case synchronously before provider inspection. This records
    # actual routed participants and fixed ledger reservations, not guessed rosters.
    case_variants: dict[str, dict[str, Any]] = {}
    for case in cases if resume is None else ():
        case_variants[case.id] = {}
        for variant, conf in variants.items():
            for repeat in range(1, 4):
                inputs = prepare(output / case.id / variant / str(repeat), case, conf)
                if repeat != 1:
                    continue
                personas = resolve_personas(conf.personas,
                                            procedures=conf.inspection.procedures)
                routing = None
                if conf.routing.enabled:
                    focus = read_json(inputs.root / 'routing-focus.json')
                    plan = plan_routing(read_json(inputs.root / 'files.json'),
                                        tuple(focus['global_supporting_paths']), conf)
                    personas, routing = plan.personas, plan.record
                names = tuple(p.name for p in personas)
                phases = {}
                if conf.strategy == 'debate' and not conf.findings.discussion.enabled:
                    name = 'debate-chair'
                    while name in names:
                        name += '-chair'
                    phases[name] = replace(load_persona('senior-dev',
                        procedures=conf.inspection.procedures), name=name)
                names += tuple(phases)
                reserved = None
                if conf.findings.assessment.enabled:
                    name = 'evidence-assessor'
                    while name in names:
                        name += '-assessor'
                    phases[name] = assessor_persona(name)
                    names += (name,)
                    reserved = {name: conf.findings.assessment.tokens}
                ledger = ReviewBudgetLedger(names, conf.budgets,
                                            reserved_allocations=reserved)
                inline_names = {p.name for p in conf.personas
                                if isinstance(p, PersonaDefinition)} | {
                    rule.persona.name for rule in conf.routing.rules
                    if isinstance(rule.persona, PersonaDefinition)}
                def describe(persona: PersonaDefinition) -> dict[str, Any]:
                    return {**procedure_record(persona,
                        procedures=conf.inspection.procedures, inline=persona.name in inline_names),
                        'system_prompt': persona.system_prompt}
                phase_descriptions = {n: {**describe(p), 'origin': 'engine',
                    'version': 'assessment-v1' if n.startswith('evidence-assessor')
                               else 'debate-chair-v1'} for n, p in phases.items()}
                cell = {'effective_personas': [p.name for p in personas],
                        'personas': {p.name: describe(p) for p in personas},
                        'phase_personas': phase_descriptions,
                        'allocations': dict(ledger.allocations),
                        'review_ceiling': conf.budgets.review_max_tokens,
                        'inputs_sha256': prepared_content_hashes(inputs),
                        'routing': routing}
                if conf.findings.discussion.enabled:
                    cell['phase_budget_policy'] = 'reuse_discovery_and_assessor_grants'
                    cell['protocol_sources'] = {
                        'assessment_inputs_sha256': hashlib.sha256(Path(
                            assessment_inputs.__file__).read_bytes()).hexdigest(),
                        'discussion_inputs_sha256': hashlib.sha256(Path(
                            discussion_inputs.__file__).read_bytes()).hexdigest()}
                if conf.analysis.enabled:
                    cell['analysis_status'] = read_json(inputs.root / 'static-analysis.json')[
                        'status']
                case_variants[case.id][variant] = cell
    if resume is None:
        snapshot['case_variants'] = case_variants
        write_json(output / 'snapshot.json', snapshot)
    else:
        case_variants = frozen['case_variants']
    capability = await inspect_nare_runtime(runtime)
    require_structured_output(config.models, capability)
    require_findings_options(config.findings, capability)
    if resume is None:
        snapshot.update(nare_version=capability.version, nare_contract=capability.contract)
        if config.models.structured_output:
            snapshot['nare_structured_output'] = list(capability.structured_output)
        write_json(output / 'snapshot.next.json', snapshot)
        (output / 'snapshot.next.json').replace(output / 'snapshot.json')
        segments = []
    elif (capability.version, capability.contract) != (frozen['nare_version'],
                                                       frozen['nare_contract']):
        raise ValueError('the campaign was frozen on nare '
                         f"{frozen['nare_version']}; this runtime is {capability.version}")
    else:
        snapshot = frozen
    completed: dict[str, dict[str, Any]] = {}
    halted: dict[str, list[dict[str, Any]]] = {}
    started_journal = output / 'started.jsonl'
    segment_number = len(segments)
    if resume is not None:
        assert previous is not None
        if config.models.structured_output and list(capability.structured_output) != frozen.get(
                'nare_structured_output'):
            raise ValueError('the runtime answer encodings differ from the freeze')
        # The latest segment that started each attempt directory, before any spend.
        started: dict[str, int] = {}
        for line in (started_journal.read_text(encoding='utf-8').splitlines()
                     if started_journal.exists() else ()):
            try:
                entry = json.loads(line)
                started[entry['run_dir']] = max(started.get(entry['run_dir'], -1),
                                                int(entry['segment']))
            except (ValueError, KeyError, TypeError):
                continue
        persisted = {row['run_id']: row for row in previous['runs']}
        for run_id, row in persisted.items():
            if row.get('halted_attempts'):
                halted[run_id] = list(row['halted_attempts'])
        by_id = {case.id: case for case in cases}
        halted_root = output / '_halted' / f'segment-{segment_number:04d}'
        # Adopt what an earlier resume moved but was stopped before it could record.
        referenced = {h['run_dir'] for entries in halted.values() for h in entries}
        for folder in sorted((output / '_halted').glob('segment-*')):
            for expected in snapshot['expected_runs']:
                run_id = expected['run_id']
                for relative in (Path(run_id), Path('_retries') / run_id / 'attempt-0002'):
                    moved = folder / relative
                    if moved.is_dir() and str(moved) not in referenced:
                        record = _read_record(moved / 'evaluation.json')
                        halted.setdefault(run_id, []).append({
                            'segment': int(folder.name.removeprefix('segment-')) - 1,
                            'set_aside_in': int(folder.name.removeprefix('segment-')),
                            'source_dir': str(output / relative), 'run_dir': str(moved),
                            'status': (record or {}).get('status', 'unrecorded'),
                            'error': (record or {}).get('error'),
                            'usage': _observed_usage(moved).to_dict()})

        def ran_since_set_aside(run_id: str, directory: Path) -> bool:
            """Started after its last set-aside: a fresh, never-run directory is not halted."""
            last = max((h['set_aside_in'] for h in halted.get(run_id, ())
                        if h.get('source_dir') == str(directory)), default=0)
            return started.get(str(directory), -1) >= last

        # First pass decides and verifies everything without touching the campaign, so a
        # refusal leaves it exactly as the halt left it.
        # (cell, directory, its record, case, arm, prepare the cell again, discard): a
        # discarded directory is a copy a resume prepared that never ran, so holds no spend.
        moves: list[tuple[str, Path, dict[str, Any] | None, Case, str, bool, bool]] = []

        def resume_copy(run_id: str, directory: Path) -> bool:
            """Prepared by an earlier resume and never run since: no spend, no evidence."""
            return (not (directory / 'evaluation.json').exists()
                    and any(h.get('source_dir') == str(directory)
                            for h in halted.get(run_id, ()))
                    and not ran_since_set_aside(run_id, directory))
        for expected in snapshot['expected_runs']:
            run_id = expected['run_id']
            case, variant = by_id[expected['case_id']], expected['variant']
            conf = variants[variant]
            directory = output / run_id
            row = persisted.get(run_id)
            original = _read_record(directory / 'evaluation.json')
            retry = output / '_retries' / run_id / 'attempt-0002'
            kept = row if row is not None and _final(row) else (
                original if _final(original) else None)
            if kept is not None:
                completed[run_id] = kept
                # A replay the halt stopped, or finished but never persisted, runs again.
                if _pending_replay(kept) and retry.exists():
                    record = _read_record(retry / 'evaluation.json')
                    # Prepared but never started (no journal line, no record) holds no spend.
                    unused = record is None and not ran_since_set_aside(run_id, retry)
                    moves.append((run_id, retry, record, case, variant, False, unused))
                continue
            if directory.exists() and (ran_since_set_aside(run_id, directory)
                                       or original is not None):
                moves.append((run_id, directory, original, case, variant, True, False))
                continue
            if not directory.exists():
                # Set aside by an earlier resume that stopped before preparing it again.
                moves.append((run_id, directory, None, case, variant, True, False))
                continue
            if resume_copy(run_id, directory):
                # Possibly half-written by a resume that was stopped: prepare it afresh.
                moves.append((run_id, directory, None, case, variant, True, True))
                continue
            try:
                unchanged = all((directory / name).read_bytes() == data
                                for name, data in captures[case.id].items()) and (
                    prepared_content_hashes(prepare_review_inputs(directory, conf))
                    == case_variants[case.id][variant]['inputs_sha256'])
            except Exception:
                unchanged = False
            if not unchanged:
                raise ValueError(f'the frozen inputs of {run_id} changed; refusing to resume')
        # The segment is claimed before anything moves, so a resume stopped midway leaves
        # the next one a fresh segment and never a half-used one.
        segments.append({'segment': segment_number, 'reason': resume,
                         'started_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                         'preflight': preflight.to_dict() if preflight is not None else None,
                         'nare_version': capability.version,
                         'retained_cells': sorted(r for r in completed
                                                  if not any(m[0] == r for m in moves)),
                         'halted_cells': sorted({m[0] for m in moves
                                                 if m[1].exists() and not m[6]})})
        _replace_json(output / 'segments.json', segments)
        for run_id, directory, record, case, variant, again, discard in moves:
            if discard and directory.exists():
                shutil.rmtree(directory)
            if directory.exists():
                target = halted_root / directory.relative_to(output)
                target.parent.mkdir(parents=True, exist_ok=True)
                directory.replace(target)
                halted.setdefault(run_id, []).append({
                    'segment': segment_number - 1,
                    'set_aside_in': segment_number, 'source_dir': str(directory),
                    'run_dir': str(target),
                    'status': (record or {}).get('status', 'unrecorded'),
                    'error': (record or {}).get('error'),
                    'usage': _observed_usage(target).to_dict()})
            if again:
                inputs = prepare(directory, case, variants[variant])
                if prepared_content_hashes(inputs) != case_variants[case.id][variant][
                        'inputs_sha256']:
                    raise ValueError(f'the frozen inputs of {run_id} changed; '
                                     'refusing to resume')
    elif qualification_rule_a:
        segments.append({'segment': 0, 'reason': None,
                         'started_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                         'preflight': preflight.to_dict() if preflight is not None else None,
                         'nare_version': capability.version,
                         'retained_cells': [], 'halted_cells': []})
        _replace_json(output / 'segments.json', segments)
    def persist() -> dict[str, Any]:
        records = [completed.get(cell['run_id'], {**cell, 'status': 'missing',
                   'accounting_complete': False, 'usage': TokenUsage().to_dict(),
                   'findings': [], 'latency_seconds': 0}) for cell in snapshot['expected_runs']]
        # A set-aside attempt stays on its cell's record until the cell runs again, so a
        # second halt cannot drop the first one's spend.
        records = [dict(r, halted_attempts=halted[r['run_id']])
                   if r['run_id'] in halted and 'halted_attempts' not in r else r
                   for r in records]
        result = {'schema_version': 1, 'evidence_kind': evidence_kind,
                  'status': 'complete' if len(completed) == len(records) and all(
                      _final(r) and not (qualification_rule_a and _pending_replay(r))
                      for r in records) else 'incomplete',
                  'runs': records}
        if qualification_rule_a:
            result['cumulative_usage'] = sum_usage([a for r in records
                                                  for a in r.get('attempts', [])])
            stopped = [h for r in records for h in r.get('halted_attempts', [])]
            if stopped:
                # Spend the halts stopped mid-cell, a lower bound kept apart from scored usage.
                result['halted_usage'] = sum_usage(stopped)
        temporary = output / 'experiment.next.json'
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(result, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write('\n')
        temporary.replace(output / 'experiment.json')
        if qualification_rule_a:
            journal = output / 'runs.next.jsonl'
            journal.write_text(''.join(json.dumps(r, sort_keys=True) + '\n' for r in records
                                       if r['status'] != 'missing'), encoding='utf-8')
            journal.replace(output / 'runs.jsonl')
        return result
    persist()
    async def attempt_once(run_id: str, case: Case, variant: str, conf: ReviewConfig,
                           repeat: int, directory: Path) -> tuple[dict[str, Any], bool]:
        started = time.monotonic()
        record: dict[str, Any] = {
            'run_id': run_id, 'case_id': case.id, 'variant': variant, 'repeat': repeat,
            'run_dir': str(directory), 'status': 'failed', 'accounting_complete': False,
            'usage': TokenUsage().to_dict(), 'findings': [], 'error': None,
        }
        interrupted = False
        if qualification_rule_a:
            # Before any spend: a resume tells a started cell from an unstarted one by this.
            with started_journal.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'run_id': run_id, 'run_dir': str(directory),
                                         'segment': segment_number}, sort_keys=True) + '\n')
        try:
            panel = await run_review(directory, conf, runtime=runtime)
            record.update(status=panel.status,
                          accounting_complete=panel.accounting_complete,
                          usage=panel.usage.to_dict())
            if panel.verdict is not None:
                record['findings'] = [source for group in panel.verdict.findings
                                      for source in cast(list[dict[str, Any]],
                                                         group.to_dict()['sources'])]
                if getattr(panel.verdict, "checks", ()):
                    # The deterministic artifact check's findings: the same in every arm,
                    # so recorded apart from the model findings that arms are scored on.
                    record['checks'] = [source for group in panel.verdict.checks
                                        for source in cast(list[dict[str, Any]],
                                                           group.to_dict()['sources'])]
            elif panel.status != 'failed':
                record['status'] = 'invalid'
        except asyncio.CancelledError:
            interrupted = True
            record['error'] = 'Interrupted'
            record['usage'] = _observed_usage(directory).to_dict()
        except Exception as error:
            # Provider details remain in private engine captures.
            record['error'] = type(error).__name__
            record['usage'] = _observed_usage(directory).to_dict()
        if conf.findings.discussion.enabled:
            record['discussion_trace'] = discussion_trace(directory)
            if record['discussion_trace']['availability'] != 'recorded':
                if record['status'] != 'failed':
                    record['status'] = 'invalid'
                    record['error'] = 'UnavailableFocusedTrace'
        if qualification_rule_a and record['status'] == 'complete' and not record[
                'findings'] and case.id in defect_cases:
            record.update(status='invalid', error='EmptyEvidence')
        if run_id in halted:
            record['halted_attempts'] = halted[run_id]
        record['latency_seconds'] = time.monotonic() - started
        return record, interrupted

    reruns = {'used': 0}

    async def execute(case: Case, variant: str, conf: ReviewConfig, repeat: int) -> None:
        run_id = f'{case.id}/{variant}/{repeat}'
        directory = output / run_id
        started = time.monotonic()
        attempts: list[dict[str, Any]] = []
        while True:
            record, interrupted = await attempt_once(run_id, case, variant, conf, repeat,
                                                     directory)
            if transient_retries:
                # A failed engine status with no evaluator error is the only rerun candidate.
                transient = (transient_provider_failures(directory)
                             if record['status'] != 'complete' and record['error'] is None
                             else None)
                attempts.append({'attempt': len(attempts) + 1, 'run_dir': record['run_dir'],
                    'status': record['status'], 'error': record['error'],
                    'accounting_complete': record['accounting_complete'],
                    'usage': record['usage'], 'latency_seconds': record['latency_seconds'],
                    'transient_provider_failures': transient})
                # A repetition abort is a model failure, never rerun; it is named apart.
                repeated = (model_repetition_failures(directory)
                            if transient is None and record['status'] != 'complete'
                            and record['error'] is None else [])
                if repeated:
                    attempts[-1]['model_repetition'] = repeated
                earlier = [TokenUsage(**{key: a['usage'][key] for key in (
                    'input', 'output', 'cache_read', 'cache_write')}) for a in attempts[:-1]]
                record.update(attempt=len(attempts), attempts=list(attempts),
                    retry_usage=TokenUsage(*(sum(getattr(u, key) for u in earlier) for key in (
                        'input', 'output', 'cache_read', 'cache_write'))).to_dict())
            if qualification_rule_a:
                failures = retryable_sessions(directory) if record['status'] != 'complete' \
                    and record['error'] is None else None
                first = attempt_record(record, 1)
                first['retryable_session_failures'] = failures
                select_attempt(record, [first])
            write_json(directory / 'evaluation.json', record)
            write_artifact_manifest(directory)
            if (interrupted or not transient_retries or attempts[-1][
                    'transient_provider_failures'] is None or len(attempts) > transient_retries):
                break
            if transient_retry_budget is not None and reruns['used'] >= transient_retry_budget:
                # The declared spend bound wins; the eligible failure stays recorded.
                record['retry_denied'] = 'job_retry_budget'
                break
            reruns['used'] += 1
            refused = None
            planned = output / '_retries' / run_id / f'attempt-{len(attempts) + 1:04d}'
            try:
                await asyncio.sleep(transient_retry_delay_seconds)
                if prepared_content_hashes(prepare(planned, case, conf)) != case_variants[
                        case.id][variant]['inputs_sha256']:
                    # Never spend on inputs that differ from the frozen first attempt.
                    refused = 'RetryInputsDiffer'
            except asyncio.CancelledError:
                # The spent attempt must still reach the job record before cancellation.
                interrupted, refused = True, 'Interrupted'
            except Exception as error:
                refused = type(error).__name__
            if refused is not None:
                record['error'] = refused
                attempts.append({'attempt': len(attempts) + 1, 'run_dir': str(planned),
                    'status': 'refused', 'error': refused, 'accounting_complete': True,
                    'usage': TokenUsage().to_dict(), 'latency_seconds': 0.0,
                    'transient_provider_failures': None})
                record['attempts'] = list(attempts)
                break
            directory = planned
        if transient_retries:
            record['latency_seconds'] = time.monotonic() - started
        completed[run_id] = record
        if not qualification_rule_a:
            with (output / 'runs.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, sort_keys=True) + '\n')
        persist()
        if interrupted:
            raise asyncio.CancelledError

    semaphore = asyncio.Semaphore(concurrency)
    async def bounded(case: Case, variant: str, conf: ReviewConfig, repeat: int) -> None:
        async with semaphore:
            await execute(case, variant, conf, repeat)
    tasks = [asyncio.create_task(bounded(case, variant, conf, repeat))
             for case in cases for variant, conf in variants.items() for repeat in range(1, 4)
             if f'{case.id}/{variant}/{repeat}' not in completed]
    try:
        await asyncio.gather(*tasks)
        if qualification_rule_a:
            # All originals precede the fixed-order recovery phase. No successful cell reruns.
            for case in cases:
                for variant, conf in variants.items():
                    for repeat in range(1, 4):
                        run_id = f'{case.id}/{variant}/{repeat}'
                        original = completed[run_id]
                        if (len(original['attempts']) > 1
                                or not original['attempts'][0]['retryable_session_failures']):
                            continue
                        directory = output / '_retries' / run_id / 'attempt-0002'
                        inputs = prepare(directory, case, conf)
                        if prepared_content_hashes(inputs) != case_variants[
                                case.id][variant]['inputs_sha256']:
                            raise ValueError('RetryInputsDiffer')
                        record, interrupted = await attempt_once(
                            run_id, case, variant, conf, repeat, directory)
                        second = attempt_record(record, 2)
                        second['retryable_session_failures'] = None
                        select_attempt(record, [original['attempts'][0], second])
                        write_json(directory / 'evaluation.json', record)
                        write_artifact_manifest(directory)
                        record['latency_seconds'] += original['latency_seconds']
                        completed[run_id] = record
                        persist()
                        if interrupted:
                            raise asyncio.CancelledError
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        persist()
    return persist()
