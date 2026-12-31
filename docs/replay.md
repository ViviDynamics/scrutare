# Offline replay and audit

`scrutare replay <dir>` recomputes a verdict from captured artifacts and reports
whether its canonical bytes match the saved verdict and the locally recorded
posted verdict. It requires no `gh`, authentication, model, network, repository
checkout or current-directory configuration. It reads the supplied directory
without writing artifacts, taking locks, refreshing PR lifecycle, or recovering
delivery. A [local preview](cli.md#preview-a-review) has a saved verdict
and no posted verdict.

```sh
scrutare replay "/path/to/run artifacts"
python -m scrutare replay "/path/to/run artifacts"
```

The Python API exposes the same result:

```python
from pathlib import Path
from scrutare.replay import ReplayError, replay_run

result = replay_run(Path("/path/to/run artifacts"))
print(result.to_dict())
print(result.exit_code)
```

Malformed required findings or policy raise `ReplayError` with safe artifact or
field diagnostics. The CLI prints that diagnostic to stderr and exits 2 without
a traceback. When an audit result is available, including an incomplete result,
the CLI prints one deterministic JSON object to stdout and uses its exit code.
Finding text and controls in differences are JSON-escaped. Usage errors exit 2.

## Preview a saved review

Use a completed local run to try both inline comment settings without using
model tokens or writing to GitHub. The run directory stays unchanged.

```sh
scrutare replay /path/to/run --preview all | jq '.preview.comments | length'
scrutare replay /path/to/run --preview blocking | jq '.preview'
```

After an identical audit, the CLI adds `preview` to the usual report. It
renders the recorded verdict against the captured diff using the current
renderer and the selected inline setting. The event uses the run's original
posting mode. The all-zero run marker is a placeholder. The preview has no
effect on the byte comparisons or the saved delivery record.

A different or incomplete audit has no preview. Previewing requires the
capture, including the original PR metadata, config and diff. If a minimal
run can be audited but lacks these inputs, the preview command exits 2.

## Required evidence and authority

An ingestion-only run has no verdict to replay. A caller of the findings and
posting APIs must first have saved these structural artifacts:

| Artifact | Required structure and role |
| --- | --- |
| `findings.json` | Ordered array of merged finding objects, including every ordered source occurrence |
| `config.json` | Captured effective policy, with explicit `verdict.blocking_categories` and `verdict.advisory_categories` |
| `verdict.json` | Saved schema-version-1 verdict, its policy and classified findings, optionally including recorded exhaustion |

Each merged finding has `file`, `line`, `side`, `problem`, `categories`,
`personas`, `reasons`, and `sources`. Every source has its own `file`, `line`,
`side`, `category`, `problem`, `reason`, and `persona`. These are the
[`MergedFinding.to_dict()` artifact fields](findings.md#lossless-dedupe-and-artifact-data),
including duplicates. Sources decide classification; redundant categories,
personas and reasons are checked and reported if inconsistent. Replay preserves
group order, source order, original text and anchors instead of deduplicating
the stored groups again. Where replay regroups evidence-v2 sources, it uses the
grouping the saved verdict records (`"grouping": "concurring_v5"` for current panel
reviews, `"concurring_v4"` for reviews before the comparison operator guard,
`"concurring_v3"` for panel reviews recorded before evidence-linked
anchors, `"concurring_v2"` for panel reviews recorded before the opposite-claim
guard, `"concurring"` for panel reviews recorded before the identical-anchor
paraphrase rule, otherwise exact), never the current default.

When the run holds `artifact-check.json`, replay recomputes the
[artifact check](findings.md#artifact-check) from the captured `files.json`,
`diff.patch` and configuration with the patterns the record names, and adds its
findings (attributed to `check:artifacts`) ahead of the model findings, as the
saved verdict lists them. A record that disagrees with that recomputation is the
incomplete issue `artifact_check_disagrees`; a captured configuration that
cannot be parsed to recompute it is the incomplete issue
`artifact_check_unverifiable`. Check findings carry no evidence
contract, so they never enter `findings.json` and evidence v2 validation skips
them. A run without the record (the check was off, or the run predates it)
replays with no check findings.

The captured policy must partition all six categories without overlap,
duplicates or omissions. Replay uses that policy rather than current defaults,
the saved verdict's classification, or model output. Blocking sources derive
`changes_requested` and `any_blocking_finding`; none derive `approve` and
`no_blocking_findings`. An explicit recorded exhaustion assertion overrides
these outcomes as described below. Saved verdict and rule fields remain the
comparison baseline; they never decide the candidate outcome.

`config.yaml` is optional. When present, explicitly supplied verdict categories,
strategy, operator default strategy and round bound are checked against
`config.json`. Omitted YAML fields
do not introduce current defaults. Unrelated model rails and config fields are
not executed or validated as a live review configuration. Replay does not apply
path filters, reverify diff anchors, rerun re-anchoring, launch model sessions,
or reassess whether a finding is correct.

When `config.json` opts any model rail in to
[schema-constrained output](config.md#schema-constrained-output-opt-in), or any
session's `invocation.json` records the constraint, replay also audits every
`sessions/<persona>/attempt-NNNN/` record under the run that was launched (has
an `invocation.json` or a `stdout.jsonl`); an attempt that was never launched
(for example, refused admission) sent nothing and is skipped. A configured
persona's recorded rail, including `structured_output`, must equal that
persona's configured rail; a reserved executor (assessor, chair) must use one
of the configured rails. Argv must carry `--structured-output MODE` exactly
when that rail does, with the rail's own encoding (`json_schema`, `json_object`
or `tool_call`), and a launched session without `invocation.json` cannot show
either (`structured_output_unrecorded`, invalid). Its `result.json` must carry
`{"mode", "constrained_turns"}` exactly when the rail does, naming the same
encoding, with an integer count for a complete or partial session that equals
the constrained-turn records of that encoding in the retained `stdout.jsonl`; a null count (a session that never
started) allows none (`structured_output_result_disagrees`, invalid). A
launched session without `result.json`, a counted session without
`stdout.jsonl`, or an opted-in run without any session attempt is
`structured_output_evidence_missing` (incomplete). Runs that
never touch the setting are not audited, so earlier bundles replay as before.

The [output token cap](config.md#per-request-output-token-cap-opt-in) is audited
the same way when `config.json` sets `max_output_tokens` on any rail or any
session's `invocation.json` records it. Each launched session's recorded rail,
including `max_output_tokens`, must equal its configured rail (a reserved
executor may use any configured rail), and argv must carry `--max-tokens N`
exactly once with the same value exactly when the rail sets a cap
(`max_output_tokens_unrecorded`, invalid). Its `result.json` must carry
`{"limit": N, "reached": bool}` exactly when the rail does, with `reached` true
exactly when the session failed as `output_cap`, a cut-off session must carry no
findings, corrections or available output, and `reached` must agree with the
retained `stdout.jsonl`: true exactly when its terminal stop reason is
`max_tokens`, or is `budget` in status `error` right after nare's cut-off error
event and its budget error record, whose usage and budget equal the result's
(`max_output_tokens_result_disagrees`, invalid). A capped bundle recorded before this check (2026.10.29 and 2026.10.30)
that holds a cut-off whose turn also exhausted its budget recorded that session
as a budget overrun, and now replays with this issue for it. A launched session
without `result.json`, a started session without `stdout.jsonl`, or a capped
run without any session attempt is `max_output_tokens_evidence_missing`
(incomplete). Runs that never set a cap are not audited.

The [citation correction](config.md#citation-correction-turn-opt-in) is
recomputed when `config.json` sets `findings.citation_correction`. A discovery
session is a launched review attempt whose schema is the evidence-v2 findings
schema. Each must record `{"offered", "defects", "outcome", "exit_code"}` in `result.json`,
and no other session may (`citation_correction_unrecorded`, invalid). Replay
reconciles the retained `stdout.jsonl` with `session.json` as the runtime does
and, from that and `review-inputs`, decides whether a correction was owed (a
finished answer with budget left, not cut off, refused only for correctable
defects) and which defects it named. An offered session's
`citation-correction.json` must carry exactly those defects, the original
refusal, the prompt and its SHA-256 as Scrutare generates them, and an argv that
resumes this attempt's `session.json` into `correction-session.json` with no
tools and one turn, and otherwise carries exactly the session's own flags with
the same rail, root, contract and budget values; the schema file must be the
generated correction schema.
`correction.stdout.jsonl` and `correction-session.json` are reconciled as a
continuation of that same session (same session id and release, one correction
turn and at most one accounted tool-free summary ending in `error`/`max_turns`,
cumulative usage) under the recorded `exit_code`, and the recorded
outcome must follow from them: a corrected session's findings, and every
answered or unanswered session's cumulative usage, must equal what they yield,
and a refused or unanswered session must have failed with no findings, for the
right reason; both the streamed and the saved correction answer are parsed. A
correction recorded as `failed` must have failed with no findings, and the
retained evidence must not show a usable correction unless the session then
failed its own later checks (`inputs`, `artifacts`). Any disagreement, including a session recorded as not offered
that was owed one, is `citation_correction_disagrees` (invalid). A missing
request or schema, or a missing correction stream for a turn that started, is
`citation_correction_evidence_missing` (incomplete); a `failed` turn with no
exit code may have stopped before its stream existed. A run that did not opt in but holds such records is
`citation_correction_unconfigured` (invalid). Runs that never opted in are not
audited.

The [in-session citation check](config.md#citation-check-in-the-session-opt-in)
is audited when `config.json` sets `findings.citation_check: session`, or any
session records or sends it. Each discovery session must record the checker
argv as Scrutare builds it (an absolute interpreter, `-I -B -m
scrutare.findings.citation_check --digest D` with `D` its recorded
`checker_sha256`, and the session's own read root), pass it once as
`--check-command` with `--check-timeout 30` and the configured
`--max-corrections`, and, with cited reads, the pointer and this attempt's own
`cited-read-map.json`, whose bytes match the recorded digest and whose content
equals the map the retained manifest gives. Any other check, or one on a
session that is not a discovery session, is `citation_check_unrecorded`
(invalid); a map that differs is `citation_check_disagrees` (invalid). The
result record is recomputed from the retained `stdout.jsonl` and must agree,
including a spent budget's classification (`citation_check_result_disagrees`,
invalid). The recovery policy audit accepts the recorded budget in place of the
pinned `--max-corrections 1` on these sessions only. A run that did not opt in
but holds such records is `citation_check_unconfigured` (invalid). Runs that
never opted in are not audited. Replay does not run the checker on the refused
answers of a session: it binds the argv and digest that ran, and the accepted
answer passes the same post-session validation as always.

[Request retries](config.md#request-retries-opt-in),
[cache breakpoints](config.md#prompt-cache-breakpoints-opt-in),
[reasoning effort](config.md#reasoning-effort-opt-in) and
[cut-off recovery](config.md#cut-off-recovery-opt-in) are audited together when
`config.json` sets one of them on any rail or any session's `invocation.json`
records one. Each launched session's recorded rail, including these fields,
must equal its configured rail (a reserved executor uses the rail its identity
is given), and argv must carry exactly what the rail implies: `--request-retries
N` once, `--request-retry-seconds S` once exactly when `N` is above 0 (60 when
the rail sets no bound), `--cache-breakpoints` once exactly when the rail
enables it, `--effort LEVEL` once exactly when the rail sets it, and
`--max-cutoffs N` once with the rail's budget when it sets one
(`rail_options_unrecorded`, invalid). `result.json` must carry
`request_retries`, `cache_breakpoints` and `effort` exactly when the rail sets
them, with the configured limit, flag and level; the recorded resend count
must equal the retry records in the retained `stdout.jsonl` and
`correction.stdout.jsonl`; and a saved session that records a reasoning effort
must record the rail's (`rail_options_result_disagrees`, invalid). A launched
session without `result.json`, a counted session without `stdout.jsonl`, or an
opted-in run without any session attempt is `rail_options_evidence_missing`
(incomplete), and a captured configuration that cannot be read for this is
`rail_options_config_invalid` (invalid). The contract 3 and later recovery check accepts
`--request-retries N` and `--max-cutoffs N` only when each equals the value the
session's own rail recorded, and `0` otherwise. Runs that never set these
fields are not audited.

A configured [session timeout](config.md#session-timeout)
(`models.session_timeout_seconds` in `config.json`) is audited against every
launched session. Each `invocation.json` must record the configured value as
`timeout_seconds`, or its share of the remaining time for a focused file batch
(`session_timeout_unrecorded`, invalid). A run whose
configuration sets none is not audited, so earlier bundles and evaluator runs
that used `--timeout-seconds` replay as before.

For [focused file batches](config.md#focused-file-batches), replay checks the
coverage record against `panel.json`. When the record names files, replay
verifies the filtered patch digest and reconstructs each unfinished batch from
the patch and captured line target. A substituted file or missing batch list
invalidates the saved verdict. Older captures without file lists retain their
original rendering.

When discovery hands off to a final answer, replay also checks the original
citation record against the discovery stream. A timeout during the final
answer leaves the discovery checkpoint intact and contributes no finding.

[Capacity queueing](config.md#capacity-queueing-opt-in) is audited when
`config.json` sets `models.capacity`, any session's argv carries a capacity
flag, or any `result.json` records `capacity`. Each launched session's capacity
flags, in order and with their values, must be exactly those its configured
block gives its recorded `--provider`: none when off or on a rail that is not
openai, and in adaptive mode a `--capacity-shared-dir` naming the `capacity`
directory of the run that recorded the session (`capacity_unrecorded`,
invalid). Its `result.json` must record well-formed `capacity` counters exactly
when its argv carries the flags, and the counters must be the ones the retained
`stdout.jsonl` and `correction.stdout.jsonl` support: the refusals equal the
queue records, and the queue and slot seconds equal the sums those records
carry. A record with `source: events` was counted from the streams and must
match exactly; one with `source: result` is nare's own and must match to
nare's millisecond rounding, and cannot report no limit where the stream shows
one (`capacity_result_disagrees`, invalid). A session that was sent the flags
and has no `result.json`, or a recorded session without its first stream, is
`capacity_evidence_missing` (incomplete). A correction turn
must repeat the session's capacity flags and values. An unreadable block is
`capacity_config_invalid` (invalid). Runs without the block, flags or records
are not audited, so earlier bundles replay as before. Replay does not check
the `fanout.json` capacity totals against the per-session records, as with the
other fan-out totals.

[Review timing](config.md#review-timing) is audited when the run or any
session attempt has a `timing.json`. Wall clock is a measurement, so replay
never compares it with a rerun. Each launched session that wrote its
`result.json` must have a record (`timing_missing`, incomplete), and the record
must be well formed and agree with the retained evidence: its provider and
model are its invocation's recorded rail, `invocations` counts the correction
stream, `tokens` and `output_tokens` are the result's usage, the retry count and
wait sum are recomputed from the retained streams' retry records, and the
capacity waits are the result's `capacity` counters, or 0 without them, and a
version 2 record's `requests` block is recomputed from the `request_timing` of
the retained `stdout.jsonl` and `correction.stdout.jsonl` result lines, with
both derived values following from it (`timing_disagrees`, invalid). A version
1 record has no block and is checked as before, even beside a stream that
carries request timing. The run's record must be exactly the totals,
request timing sums and per-rail sums of its session records, and its `wall_seconds` must not be
shorter than its longest session (`timing_disagrees`, invalid). A run with
session records and no run record (an engine run outside a review, such as an
evaluation) audits its sessions only. Runs without any record are not audited,
so earlier bundles replay as before.

A session whose recorded argv passes a prompt by file (`--prompt-file`,
`--system-file`, on runtimes that advertise them) is bound to the retained file.
Each flag must appear once, as its own argument, and name this attempt's own
`task-prompt.txt` or `system-prompt.txt`; a file prompt must be the only prompt
(no positional text beside it, no `--system` beside `--system-file`); and the
file's SHA-256 must equal the `task_prompt_sha256` or `system_prompt_sha256`
that `invocation.json` recorded (`prompt_input_invalid`, invalid). A recorded
file that is no longer in the bundle is `prompt_input_evidence_missing`
(incomplete). The correction audits read the task and correction prompts from
these files, and require the correction turn to name the session's own system
file. Sessions that carried their prompts in argv are not audited, so earlier
bundles replay as before.

Known formats must be structurally valid UTF-8 JSON. Duplicate object keys,
nonfinite numbers, malformed fields, unsupported verdict or delivery schema
versions, and required leaf symlinks or nonregular files cannot support a clean
audit. Compatibility follows artifact format, not the producing or installed
package version: a future producer version and unrelated extra files alone do
not fail replay.

## Saved and locally recorded posted targets

`saved_verdict.byte_identical` compares the candidate's canonical UTF-8 JSON
bytes with the exact current `verdict.json` bytes. Canonical serialization uses
sorted keys, two-space indentation and a trailing newline. Equivalent JSON with
different whitespace, Unicode escaping, or a missing newline is a byte
difference, reported as `verdict.encoding` when there is no semantic difference.

`posted_verdict.byte_identical` separately compares the candidate SHA-256 with
the original verdict digest in validated local delivery evidence. Replay
inspects the original `posting.json`, exact `review-payload.json`, and confirmed
receipt for consistent target, captured head, run marker, event, payload hash,
body and receipt identity. It does not rebuild that original payload from
edited findings or configuration. Changing findings and replacing the saved
verdict can yield saved identity while still differing from the posted target.
Formatting only the saved verdict can break saved identity while retaining
posted identity. Detailed finding and rule differences compare the candidate
against the saved baseline; an original digest alone cannot recover original
finding text.

If both delivery artifacts are absent, replay is artifact-only:
`posted_verdict.status` is `absent` and its digest and comparison are null.
Saved identity can still produce exit 0; it does not claim posted identity.
Orphaned, malformed or inconsistent delivery records leave the posted target
unavailable and produce an invalid or incomplete issue. Valid review states
`prepared`, `sending`, `unknown` and `rejected` also lack a confirmed posted
target and produce exit 2. Replay never sends, reconciles or retries a review.

Historical `metadata.json` and raw `diff.patch` are optional for this digest
comparison. Present evidence is checked against original capture identity and
hashes, including the effective canonical config hash. Disagreements are
reported independently of verdict identity. Unreadable optional captures produce
an incomplete issue while retaining any independently validated original
digest. Missing historical captures do not prove that anchors were verified.

For escalation, the optional `escalation.json` and `reviewer-request.json` pair
must agree with the original confirmed COMMENT review, its receipt hash and
normalized original targets. Version 1 records targets in the original
escalation summary header; replay checks that header and request together,
without falling back to edited current config. Both request artifacts absent
is legitimate for the lower-level `post_review` API.

Reviewer requests have their own `reviewer_request_status`: `absent`, `posted`,
`observed_requested`, `skipped`, `prepared`, `sending`, `unknown`, `rejected`,
or `invalid`. `posted` records a successful POST response;
`observed_requested` records a recovery observation without claiming this run
caused the requests; `skipped` records empty targets. Pending request delivery
can coexist with identical confirmed posted verdict bytes and exit 0. An invalid
request pair or cross-stage link invalidates posted provenance. These statuses
describe stored evidence, not current GitHub state. See the
[escalation guide](escalation.md#artifacts-and-restart).

## Final answer turn evidence

Every session recorded with nare 2026.12.1 or later must show `--budget-wrapup`
once in its `invocation.json`, with the value its kind is owed under the captured
configuration ([final answer turn](config.md#final-answer-turn-before-the-budget));
a session recorded with an earlier nare must show none. A bundle that an earlier
Scrutare recorded with `--nare-executable` pointing at nare 2026.12.1 or later sent
no option, so its sessions ran on nare's own default of 0.85, and replay reports
`budget_wrapup_unrecorded` for them: the configuration it saved does not describe
the turn those sessions were offered.

## Recorded exhaustion and the trust boundary

For an escalated replay, `verdict.exhaustion` is a supplemental recorded
assertion with `strategy`, `rounds_completed`, `round_limit`, and `converged`.
It must represent a completed positive bound with `converged: false` and match
captured `config.json` strategy and `rounds.max`. Code independently recomputes
findings and policy, then derives `escalated` with
`rounds_exhausted_without_convergence` conditional on that validated assertion.
An unavailable baseline or conflicting bound produces an incomplete result
with no candidate; replay does not guess ordinary approval.

`exhaustion_basis` is `none` without exhaustion. It is `recorded_assertion` when
validated original posted evidence binds the exact saved exhaustion-bearing
bytes. Otherwise it is `unverified_recorded_assertion`, including artifact-only
captures and changed assertions. Unreadable optional metadata or diff does not
erase that original binding, although the overall audit remains incomplete.

Neither label proves genuine strategy execution or nonconvergence. Receipts and
hashes establish consistency within a local unsigned bundle; a fully coherent
rewrite of its history cannot be detected. Replay does not verify remote
delivery, continued PR state, actual model calls, or the quality of findings.
The approved conditional exhaustion rule is specified in
[SPEC section 9](SPEC.md#9-replay-and-audit).

## Output and exit codes

The result object has `schema_version: 1`, a `status` string, candidate `verdict`
and `rule` strings, `recomputed_sha256`, separate `saved_verdict` and
`posted_verdict` comparison objects, `exhaustion_basis`,
`reviewer_request_status`, `operator_default_strategy`, `differences`, and
`issues`. `operator_default_strategy` is the strategy the App operator's default
filled for a configuration that named none
([App default strategy](app.md#default-strategy)), read from `config.json`'s
`operator_defaults`, or null when the file chose its own. A recorded default
that disagrees with the captured `strategy`, or one recorded with no captured
`strategy`, is refused like any other malformed policy. A supplied `config.yaml`
must carry the same `operator_defaults` as `config.json` and, when it does, name
no `strategy` of its own; otherwise replay reports `config_snapshots_disagree`. An unavailable candidate
or comparison uses null. Differences name their `path`, `kind`, `before`,
`after` and, where applicable, the affected `finding`. Issues name their `code`,
`path` and `severity`.

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `identical` | Every available comparison matches, saved target is available, and there are no audit issues |
| 1 | `different` | An available comparison differs, or named semantic, encoding or evidence differences exist |
| 2 | `incomplete` | Required baseline or candidate is unavailable, or evidence is incomplete or invalid |

Incomplete or invalid evidence takes priority over known differences. Exit 0
with posted comparison null confirms only the saved target. Exit 0 with a
pending reviewer request confirms verdict identity while request delivery
remains pending. Argument errors and required-input `ReplayError` also use
exit 2, with stderr diagnostics instead of a result object.


With `findings.protocol_correction`, replay audits discovery, assessor and focused
discussion sessions using the same native evidence reconciliation as the runtime.
It derives immutable candidate IDs from the original invocation's quoted caller pool,
recomputes every deterministic defect, and requires the original full-answer schema
and one tool-free resumed turn with the same rail, grant and root. Both saved and
streamed outputs are independently validated. It verifies every outcome and cumulative
usage, including failed/refused/unanswered turns. Issues use `protocol_correction_`
with suffixes `unrecorded`, `disagrees`, `evidence_missing`, `unconfigured` or
`config_invalid`. Runs that never opted in and contain no protocol records retain
the earlier replay behavior. With both settings on, only protocol correction is owed.
