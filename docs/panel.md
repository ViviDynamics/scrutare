# Programmatic panel reviews

Panel is the default implemented review strategy. The Python engine runs one
independent concurrent wave of personas, verifies findings against the filtered
diff, offers one anchor correction opportunity per affected persona, dedupes
surviving findings and derives the verdict in code. Python callers choose when
to post. The [review CLI](cli.md) runs capture, panel execution and posting, then persists its result and artifact manifest before
printing success.

```python
import asyncio
from pathlib import Path

from scrutare.config import load_config
from scrutare.engine.session_models import NareRuntime
from scrutare.engine.strategy import run_review

config = load_config(Path("scrutare.yaml"))
result = asyncio.run(run_review(
    Path("/absolute/path/to/fresh-captured-run"),
    config,
    runtime=NareRuntime(
        executable=Path("/absolute/path/to/nare-environment/bin/nare"),
        max_turns=50,
        timeout_seconds=600.0,
    ),
))
print(result.status, result.usage.total)
if result.verdict is not None:
    print(result.verdict.verdict)
```

`run_review(run_dir, config, *, runtime)` is asynchronous and returns
`scrutare.engine.panel.PanelResult`. Its fields are `status` (`complete`,
`partial`, or `failed`), optional `verdict`, the initial `FanOutResult` snapshot,
ordered typed `corrections`, optional terminal `verification`, final `usage`,
`accounting_complete`, `run_dir`, and `cost` (the reported dollars of every
session, or unknown). The supplied config must match the captured
snapshots. Runtime inspection and preparation errors can raise before a result
exists; unsafe artifact ownership and final publication errors also raise.

Every model call goes through the external nare executable. Nare 2026.10.0 or
newer with contract 1 is required. See [session-fanout.md](session-fanout.md) for
installation, read-only tools, environment isolation and runtime limits. The
lower-level `fan_out` and `run_persona_session` APIs remain available for candidate
findings without final review artifacts.

[Iterative review](iterative-review.md) persists findings across pushes, and
[debate review](debate.md) arbitrates bounded discussions with a chair.
Panel performs exactly one convergence pass regardless of positive
`rounds.max`. It does not construct exhaustion or escalation. Blocking findings,
failed execution and budget stops do not trigger more rounds.

## Coverage, corrections and verdicts

A persona finishes when it was admitted, has complete reported accounting, and
provided a validated findings document. A partial document counts, including an
explicitly empty `findings` array. Missing output cannot stand for an empty
review. Initial sessions are not retried.

A persona that does not finish (a budget stop before any answer, a provider error
or timeout, an unadmitted session) no longer voids the review. The panel keeps
the findings of the personas that finished, ends `partial`, and its verdict names
each missing persona with its status and reason under `incomplete_coverage`, in
`verdict.json` and `panel.json`. Such a verdict is never an approval: a blocking
finding still requests changes, and otherwise it escalates under rule
`incomplete_coverage`. The posted summary adds a line such as `Incomplete: 1
persona did not finish: devops (partial: budget).` A failed session may leave the
ledger's accounting uncertain; nothing more is admitted then, so any anchor
correction is denied and drops its originals, and the result reports
`accounting_complete: false` beside `incomplete_coverage`.

A persona that stopped early but still returned a valid answer (a budget wrap-up
turn, or an unknown stop reason with valid output) keeps its findings. Its share
of the review is still incomplete, so it is listed under `incomplete_coverage`
with `"kept_findings": true` and its stop reason, the verdict never approves, and
the summary adds `Stopped early: senior-dev (partial: budget_wrapup). It stopped
before finishing; the findings it returned are included.` A caller that keeps the
all-or-nothing rule (iterative review, assessment) withholds the verdict for such
a persona as for any other that did not finish.

A finished answer whose last turn merely crossed the budget (`partial`, reason
`budget`, with output) is not a stopped-early persona: it is not marked, its
review is complete, and it may approve as before.

When no persona answered, `incomplete_coverage.none_finished` marks a review
that needs a person. The summary names each missing persona and the reason.
Verified [artifact warnings](findings.md#artifact-check) can stand alone when
every discovery session stops, even during a provider outage. These findings
come from the captured files. The model review remains incomplete.

Without a warning, an outage affecting every persona fails with no verdict.
The default panel also has a budget exception. If at least one persona ran
out of budget or could not be admitted within the budget, and the rest
stopped on the budget or provider, it escalates with no findings. Independent
assessment and iterative review do not use this budget exception.

Code checks every candidate anchor against the validated filtered diff. It groups
invalid originals by their source persona, preserving configured persona and
finding order. Equal originals share a deterministic request ID; distinct
originals retain distinct IDs. At most one fresh correction invocation per
affected persona receives those requests. It keeps the exact persona system,
resolved provider/model/base URL and three-file read root. It can return only
request ID, file, line and side. Models cannot change text, category or persona,
introduce findings, or declare the verdict.

With `findings.match_reanchored_lines`, a correction request can include
`supported_lines`. These are nearby additions or deletions in the original
file and on the original side. Each matches a unique quoted step and would
pass the full citation check. The reviewer still checks the diff, chooses
the line that best explains the defect, or omits the request. Scrutare
never picks the first suggestion automatically. The panel verifies the
returned location independently before deriving the verdict.

Omitted, invalid or excluded anchors are dropped after that opportunity. Denied
correction admission or a known budget-stopped correction without a document
leaves the original unresolved and drops it. Valid partial correction documents
count, including an explicitly empty `corrections` array. Failed, protocol-invalid
or uncertain correction execution fails the panel without a verdict.

Code groups survivors with [concurring grouping](findings.md#concurring-grouping-panel):
the same claim from several personas within three lines, or farther apart and in
other files when their citations link the anchors (or a close paraphrase on the same
line), unless one wording is the opposite of the other, becomes one finding led by
its best-evidenced source, posted as one comment that names every concurring
persona and counted once. Every source occurrence is retained, including equal
duplicates and conflicting categories. Any configured blocking
category requests changes; otherwise the verdict is `approve`. Partial coverage
or dropped anchors are recorded separately in `panel.json`. By default an
approval from survivors does not imply complete coverage.

For a panel using anchor evidence without assessment, enable
`verdict.escalate_dropped_blockers` to require human review when a potential
blocker has no valid location after correction. The panel counts each
distinct unresolved request in a blocking category once. It keeps the
claim in the local panel record and does not publish an invalid inline
comment. Dropped advice has no effect on this check. A supported blocker
still requests changes. The [targeted profile](../examples/self-hosted-targeted.yaml)
also tries to recover the location locally before the correction round.

## One shared reported allowance

Fair ordered persona allocations and the live `ReviewBudgetLedger` survive both
phases. Corrections receive only remaining persona and review allowance, with a
zero baseline and canonical `persona/attempt-0002` identity. An initial 60 tokens
against a 100-token allocation leaves at most 40 for correction. Correction use
of 30 brings the final total to 90; the immutable initial snapshot remains 60.

Nare enforces cumulative reported thresholds after turns. A 40-token correction
can report three 15-token tool turns and stop at 45, retaining any validated
partial document and recording 5 tokens of overshoot. Reported totals count
disjoint input, output, cache-read and cache-write counters once, without clipping.
Initial and correction `done` responses above their allocation are partial even
with exit 0. Successful `done` exactly at threshold can remain complete while
closing further admission. Exhausted or uncertain accounting closes later
admission; already admitted work can finish and overshoot. This is no hard
spending ceiling or complete provider billing claim. No new YAML budget or retry
settings are introduced.

## Artifacts and offline replay

Use a fresh captured run for each execution. Panel refuses prior execution or
posting evidence, including symlinks and nonregular entries, before preparation.
Artifact writes use exclusive ownership, no-follow paths and private permissions;
earlier evidence is never overwritten.

- `sessions/<persona>/attempt-0001/` retains the initial schema, invocation,
  JSONL/stderr, nare session when available and engine result.
- `attempt-0002/` retains admitted correction schema, purpose and original request
  bindings, invocation, JSONL/stderr, session and typed result. Denied corrections
  retain a `not_started` result without launching a process.
- `fanout.json` is the immutable initial wave snapshot.
- `panel.json` records schema/application versions, captured head, strategy,
  one convergence pass, status/reason, input and config digests, initial and
  correction evidence, verification/drop reasons and the final ledger.
- `findings.json` is the bare ordered array of `MergedFinding.to_dict()` values.
- `verdict.json` contains exact `Verdict.to_bytes()` schema 1 bytes, without
  exhaustion. Failed classified panels publish diagnostic panel evidence and
  withhold final findings and verdict.

Publication installs findings and panel evidence before verdict last. Installation
is per artifact, not a multi-file transaction: an error can leave partial evidence
without a verdict. A new captured run is required to try again. Producer evidence
is compatible with the existing Python posting API; `run_review` does not post or
request human reviewers.

```sh
scrutare replay /absolute/path/to/completed-run
```

Replay recomputes the verdict from saved findings and policy without a model or
network. An unposted successful panel can establish saved byte identity while
the posted target remains absent. An ingestion-only or failed panel lacks final
verdict evidence. Local unsigned artifacts prove recorded consistency, not remote
delivery or resistance to a coherent history rewrite. See [replay.md](replay.md)
for exit codes and the trust boundary.
