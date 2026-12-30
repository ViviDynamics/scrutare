# Initial persona session fan-out

The Python API runs one initial concurrent wave against a captured run. The
[review CLI](cli.md) runs capture, the complete panel and posting. Fan-out
returns candidate session records. Use the [panel API](panel.md), `scrutare.engine.strategy.run_review`,
for anchor verification, bounded corrections, deduplication, convergence and
verdict derivation; posting remains caller-owned. Fan-out creates neither
`findings.json` nor `verdict.json`, and a complete empty candidate output is not
an approval.

```python
import asyncio
from pathlib import Path

from scrutare.config import load_config
from scrutare.engine.fanout import fan_out
from scrutare.engine.session_models import NareRuntime

config = load_config(Path("scrutare.yaml"))
result = asyncio.run(fan_out(
    Path("/absolute/path/to/captured-run"),
    config,
    runtime=NareRuntime(
        executable=Path("/absolute/path/to/nare-environment/bin/nare"),
        max_turns=50,
        timeout_seconds=600.0,
    ),
))
for outcome in result.outcomes:
    print(outcome.persona, outcome.status, outcome.usage.total)
```

`NareRuntime` is an operational Python argument, with positive finite timeout
and turn limits. It adds no YAML fields; the review CLI and the MCP server
build it with the configured
[`models.session_timeout_seconds`](config.md#session-timeout), or 600 seconds. Scrutare requires Python 3.10 or newer;
install nare 2026.12.23 separately (supported minimum 2026.10.0) with the interpreter required by its
release. For the pinned integration runtime, clone the public
[ViviDynamics/nare release](https://github.com/ViviDynamics/nare/tree/2026.12.23),
verify commit `87dc640fbbd2fea55c6b814916b263a7689ccac4` (the release and commit in
`nare.pin`), and run
`uv sync --project /path/to/nare-checkout --python 3.14 --locked --no-dev`.
Point `NareRuntime.executable`, or the CLI option `--nare-executable`, at that
checkout's `.venv/bin/nare`. The CLI defaults to `nare` on PATH. Nare is
an external process, without a Scrutare production import or dependency.
Inspection checks its version and contract once per wave before any session
launch. All model calls go through nare.

### Upgrading to contract 4

The pinned runtime uses contract 4, first released in nare 2026.11.135. Contract
4 changes only what `--allowed-tools` does: it pre-approves the named tools
instead of narrowing the tool set. Scrutare narrows with `--tools read` and never
passes `--allowed-tools`, so a contract 4 runtime takes every contract 3 path
below: the advertised flags, native recovery controls, capability entries and
replay audit. Elsewhere in these documents "a contract 3 runtime" includes
contract 4. Inspection expects contract 4 from 2026.11.135 and contract 3 from
2026.11.33 up to it, and Scrutare passes `--contract` equal to the inspected
contract. The replay audit binds a recorded invocation to the contract its
recorded release speaks, so a contract 4 run's evidence must say 4 throughout.

### Upgrading to contract 3

Contract 3 was first released in nare 2026.11.33. Its
redaction rules preserve code expressions while redacting credential values;
Scrutare continues to decode and replay historical contract 1/2 evidence.
Unknown contracts and release/contract mismatches fail inspection before review.
See nare's [machine contract](https://github.com/ViviDynamics/nare/blob/2026.12.23/docs/contract.md).

On contract 3, every initial and resumed correction invocation explicitly sets
`--max-cutoffs 0`, `--request-retries 0`, and `--max-corrections 1`. This retains
Scrutare's existing recovery bounds instead of inheriting Nare's newer cutoff
and provider-request retry defaults. A rail that sets
[`request_retries`](config.md#request-retries-opt-in) sends its own count
instead of 0, with an explicit `--request-retry-seconds`, and a rail that sets
[`max_cutoffs`](config.md#cut-off-recovery-opt-in) sends its own cut-off budget
instead of 0. The proxy's own
`proxy_num_retries` setting is separate and unchanged. Recorded argv retains these controls; replay checks
the policy and correction consistency. Read requirements and navigation tools
are not enabled.

Inspection also reads the `flags` map a contract 3 runtime prints in `nare
contract`: every `nare run` option, whether it takes a value, and its choices.
Each optional flag is sent only when that map lists it, so a capability is
decided from the runtime's own data and not from its release number. A contract
3 object without a well-formed `flags` map, or without an option Scrutare always
sends, fails inspection. A rail option the runtime does not advertise is refused
before any session launches. Contracts 1 and 2 keep their release-number rules.

Where the runtime lists `--system-file` and `--prompt-file`, the persona system
prompt and the task prompt are written to owner-only `system-prompt.txt` and
`task-prompt.txt` in the attempt directory and passed by path, so no prompt
text is left in argv (visible in a process listing and bounded by the operating
system). nare decodes the files as UTF-8 and keeps every byte, so the request
is the one the argv form sent. `invocation.json` keeps `system_prompt_sha256`,
`task_prompt_sha256` and the argv actually used; replay checks each recorded
file against its digest (`prompt_input_invalid`, or
`prompt_input_evidence_missing` when the file is gone). A correction turn
writes its prompt to `citation-correction.prompt.txt` or
`protocol-correction.prompt.txt` and names the session's own
`system-prompt.txt` again. The system option stays on the resume on purpose:
without one nare resends the prompt its session file recorded, and that record
is the redacted copy. Each of the two inputs falls back to argv where its flag
is not listed, as on contracts 1 and 2.

Where the runtime lists them, every contract 3 invocation also sets
`--compaction elide`, `--compaction-trigger 0.8` and `--compaction-target 0.6`
(nare 2026.11.94). These are the values nare used before the options existed,
and in `elide` mode nare sends the same requests as before, so this changes no
request. It keeps a later nare default from changing a review.

Where the runtime lists it (nare 2026.12.23), every invocation also sets
`--budget-wrapup`: the configured
[`budgets.wrapup`](config.md#final-answer-turn-before-the-budget) share on a
panel discovery session without assessment, and `off` on every other session,
correction turn and route preflight. nare's
command-line default for the option is 0.85, and a run that answers on that
final turn ends `done` with stop reason `budget_wrapup`, which Scrutare records
as `partial`, reason `stopped_early`, never `complete`. Inspection refuses a
runtime at or above the first release with this flag if it omits the option.
Replay checks, by the
release each session recorded rather than by the flag itself, that every session
on such a runtime sent the value its kind is owed once, that none on an earlier
runtime sent it, and that each correction sent `off`.
`--budget-cache-read-weight` is not sent.

The optional [soft deadline](config.md#soft-deadline) also uses a single
tool-free answer turn. The resume sends `--budget-wrapup off` and keeps
the original hard deadline. A timed answer has status `partial` and
reason `soft_deadline`. Its coverage note identifies any retained findings.

Nare's additive wire `usage.total` is checked against the four disjoint counters
when present; saved sessions retain the counter-only shape. Cumulative resumed
usage is still reconciled against the initial session and correction cost events.


OpenAI sessions enable nare `--stream` when a contract 3 runtime advertises the
flag, and on contract 1 and 2 runtimes from 2026.10.4. Supported 2026.10.0
through 2026.10.3 keep buffered invocation; Anthropic invocation is unchanged. Streaming progress stays in private captures and never
becomes candidate findings. Interrupted streams or missing terminal usage fail
without a verdict, with incomplete accounting retained. After-turn budgets
remain soft allowances and provider billing remains uncertain. Published
`2026.10.2` completed a
[focused hosted on-prem host review](https://github.com/ViviDynamics/scrutare/actions/runs/37459891906)
through nare `2026.10.4` streaming: two completed turns and 6,024 reported tokens,
with confirmed bot COMMENT delivery. Its
[hosted invalid-config failure](https://github.com/ViviDynamics/scrutare/actions/runs/37462193493)
stopped before model work, retained diagnostics and added no review. See the
[dated acceptance record](action-acceptance.md). The immutable `2026.10.1` on-prem host
attempt failed with HTTP 524; this success does not prove that slow first bytes
or silent gaps are fixed generally.

A rail with [`structured_output: json_schema`](config.md#schema-constrained-output-opt-in)
adds `--structured-output json_schema` to each of its sessions. Inspection reads
the capability from `nare contract` (`structured_output`, nare 2026.10.12 or
newer); an entry of unfamiliar shape advertises nothing. A wave whose
configuration asks for it on a runtime that does not advertise it fails before
any session launches. When any rail opts in, every rail in `fanout.json`
records `structured_output`, with `null` where it is off, as in `config.json`. Each session
counts nare's constrained-turn `progress` records into `result.json`; such a
record on a session that did not ask for the constraint is a protocol failure.
The constraint is sent on either provider that the runtime's `structured_output`
entry names: the openai rail, and on contract 3 runtimes that list it the
anthropic rail. The `json_object` and `tool_call` encodings (openai rails only)
add `--structured-output json_object` or `--structured-output tool_call`
instead, and are offered only when the entry's `provider_modes` (nare
2026.11.135) lists the mode for openai and the advertised flag lists it among
its choices. An entry without `provider_modes` offers `json_schema` alone, as
before. Each constrained-turn record must name the rail's own encoding.
A rail with [`cache_breakpoints`](config.md#prompt-cache-breakpoints-opt-in) or
[`effort`](config.md#reasoning-effort-opt-in) adds `--cache-breakpoints` or
`--effort LEVEL` to each of its sessions, and records them like
`structured_output`.
A review with a [`models.capacity`](config.md#capacity-queueing-opt-in) block
adds nare's capacity flags (nare 2026.11.100) to every initial and resumed
correction invocation on an openai rail, after the recovery and compaction
values: `--capacity-queue` with its two limits in `fixed` mode, and in
`adaptive` mode also `--capacity-adaptive`, its bounds and
`--capacity-shared-dir` naming the run's own owner-only `capacity/` directory.
nare then waits out a provider capacity refusal and resends the same request,
and in adaptive mode keeps one in-flight limit for the run's sessions. A queued
refusal adds no turn, no usage and no resend. The result line's
`capacity_refusals`, `capacity_wait_seconds`, `capacity_limit` and
`capacity_slot_wait_seconds` are checked against the saved session and against
the stream's own queue and limit records, and kept apart from usage, turns and
retries. Without the block no session is sent a capacity option, and capacity
evidence on a session that did not ask for it is a protocol failure.
Every launched session also writes `timing.json` beside its `result.json`:
its wall clock, tokens, retry and capacity waits and rail, as
[review timing](config.md#review-timing) describes. It is a measurement and
changes no argv, request byte or outcome.
A rail with [`max_output_tokens: N`](config.md#per-request-output-token-cap-opt-in)
adds `--max-tokens N` to each of its sessions, and records the cap in
`fanout.json` like `structured_output`. A session on a capped rail whose last
turn nare cut off at `max_tokens` fails as `output_cap`, with complete accounting
and no findings or corrections, also when the same turn exhausted its budget and
nare's terminal stop reason is `budget`.
With [`findings.citation_correction`](config.md#citation-correction-turn-opt-in),
a discovery session whose answer is refused only for correctable citation
defects is resumed once, in the same attempt, for one tool-free turn under the
same lease and budget limit; its usage stays cumulative in the session's
outcome and the shared ledger.
The pinned nare release may make one further tool-free summary request at the
turn limit. Its usage is counted, and its `error`/`max_turns` result leaves the
original refusal standing even when the summary contains a valid answer.
With [`findings.citation_check: session`](config.md#citation-check-in-the-session-opt-in),
a discovery session instead carries Scrutare's citation validator as nare's
`--check-command`, with `--check-timeout 30` and the configured
`--max-corrections`, so a refused citation is corrected by a later turn of the
same process, inside the same lease and budget; no session is resumed.
The broader [`findings.protocol_correction`](config.md#protocol-correction-turn-opt-in)
applies that same bound to deterministic full-answer refusals in discovery, assessment
and focused discussion. It takes precedence if both correction settings are enabled.
The model supplies a complete replacement answer; the engine never edits content.
Scrutare passes `--contract` equal to the inspected contract: 1 for releases
before 2026.10.7, 2 from then. Contract 2 only changes when `ask` blocks, and
these sessions offer only `read`.

The supplied configuration must agree with the capture's canonical and raw
configuration snapshots. Preparation validates the captured target and head,
then copies only selected diff sections, minimal file records and safe context
into `review-inputs/`. Existing copies must match the same bytes. Persona
resolution preserves configured order and exact built-in or inline systems.
Each invocation consumes the descriptor's prompt and read/root arguments
verbatim (the prompt in argv or in its private file, as above), with a separate
system and its resolved provider, model and base URL.
An empty effective selection stays empty. The read root never expands to the
raw capture, discussion artifacts, configuration or sibling session outputs.

The engine removes ambient nare controls and unrelated authentication from
child environments, forwarding only the selected provider's credential when
needed for an authorized live run. A configured null base URL stays null even
with ambient `NARE_BASE_URL`. Each child has separate working, home and temporary
directories. Nare offers only `read`; its dispatch rejects fabricated write,
edit, bash and ask calls and refuses traversal, outside absolute paths and
symlink escapes. These tool rails are not an operating-system sandbox. Use a
trusted nare executable and an appropriate OS boundary for adversarial runtimes.
The offline proof additionally guards network, DNS, secondary processes and
writes outside the invocation artifacts, and forwards no real credentials.

## Admission and accounting

The ledger divides the smaller of the review allowance and the total persona
allowances fairly in configured order. All initial leases are reserved
synchronously before the first await. Only admitted sessions become concurrent
`asyncio` tasks. Zero allocations create explicit `not_started` records with
reason `review_budget` and no child process. Results preserve configured order
regardless of completion order. A failed persona retains its evidence without
preventing siblings from finishing.

Token totals count disjoint reported input, output, cache-read and cache-write
counters once. Actual use is never clipped. For example, a 25-token invocation
with two reported 15-token read turns stops at 30, retains the latest complete
schema-valid findings, records 5 tokens of overshoot and admits no third call.
A `done` response using 15 tokens under a limit of 1 is partial even though
nare exits 0. A successful `done` exactly at 15 under a limit of 15 may remain
complete, with further admission closed. The response output flag
`--max-tokens` does not impose a cumulative allowance.

Dollar cost is carried beside the token counters, never in place of them. nare
reports a `cost` on each request and on its result, and says whether any part
was `estimated` (calculated from prices) or all of it came from the backend.
Each session records `cost: {"usd": N, "source": "provider_reported"}` when
nare reports an amount with `estimated: false`, and
`{"usd": null, "source": "unknown"}` otherwise: when the backend reported
nothing, when nare calculated the figure from discovered prices, or when an
older nare does not say which. A session whose accounting is incomplete (it
timed out, was cancelled, broke protocol, or ended on a failed request) also
records unknown, whatever its stream had reported: that amount is a lower
bound, and a session that completed no request would otherwise read as a
reported zero. Unknown is never recorded as zero. The record is
in the session's `result.json`, in every outcome a wave or panel record
embeds, and in the ledger snapshot's `sessions`. The ledger's own `cost` is
the review's total: the sum over sessions that used tokens when every one of
them is reported, and unknown as soon as one is not, because a partial sum
would read as a total. `panel.json`, `debate.json` and `fanout.json` carry it
in `ledger`, `iterative.json` and the review receipt carry it as `cost`.

If a stream ends before the provider reports usage, nare marks the session
with `usage.incomplete`. A successful retry can still produce a valid review.
Scrutare counts the reported tokens once and keeps the total cost unknown when
a charge is missing. It checks `usage.known_cost` against the charges that did
arrive, including any from a resumed session. That subtotal cannot stand in for
the full cost. A provider can still report a charge of zero when token counts
are incomplete.

Where a reported amount comes from depends on whether the reply is streamed.
A reply that is not (every anthropic session) carries it in a LiteLLM proxy's
response headers. Openai sessions are streamed, and a stream's headers arrive before
the reply is metered, so nare ignores them there. From nare 2026.11.100 a
streamed openai turn instead takes `usage.cost` from the final usage chunk,
and only from a response that carries `x-litellm-*` headers, because another
gateway's `usage.cost` may count in other units. So a streamed openai session
behind a LiteLLM proxy that reports the charge records a `provider_reported`
amount, where the previous pinned release recorded unknown. This is the one
record a default configuration can see change with the pin: no request and no
token count differs. A streamed session still records unknown when the gateway
is not LiteLLM, when it reports no `usage.cost`, when any one turn has none,
or when nare filled the figure from the gateway's listed prices
(`estimated: true`). Scrutare has no price table, cost report or dollar cap
yet.

Leases govern admission, and nare enforces thresholds after completed turns.
An already admitted invocation may finish internal turns while sibling use
exhausts the review allowance. Concurrent actual use can exceed the review
allowance; artifacts preserve that overshoot. There is no strict spending
ceiling or claim of complete provider billing. Exhausted or uncertain allowance
prevents future persona, retry, re-anchor or round admissions. Accounting
uncertainty remains distinct from known zero use and from validated empty
findings.

The panel retains the same live ledger after the initial wave. A fresh anchor
correction receives only the persona's remaining quota and available review
allowance, with zero baseline and a distinct `persona/attempt-0002` session key.
For example, initial usage of 60 against 100 leaves a correction grant of at most
40. Initial `fanout.json` remains an immutable snapshot; `panel.json` records
the final total. Exact threshold use can deny correction without making the
initial session partial. Denial drops unresolved anchors after their one
opportunity, without resetting the allowance or creating escalation.

`ReviewBudgetLedger` supports cumulative high-water observations for future
strategies. Observing 30 and then 45 tokens on the same session charges only
15 more; repeated settlement does not double-charge. Fresh retries start from
zero and receive only remaining allowance. Panel corrections are fresh typed
anchor-only sessions, not initial retries. This release ships no resume
invocation adapter, retry loop or later rounds. The session decoder validates
fresh invocations; the supplemental real CLI resume test checks persisted
cumulative evidence directly against ledger baselines.

## Artifacts and confidence

A wave reserves a fresh private `sessions/` root exclusively. Existing wave
roots or `fanout.json`, including symlinks, fail without overwrite. An interrupted
or failed setup may leave evidence in the reserved root. Create a new capture
for a new wave; fan-out never silently reuses an old attempt.

Each `sessions/<persona>/attempt-0001/` contains the schema, invocation manifest,
`stdout.jsonl`, `stderr.txt`, nare's session document when available, and an
engine `result.json`. Engine records are owner-only, atomic and exclusive.
The final owner-only `fanout.json` binds schema and application versions, the
validated captured head, nare version/contract, ordered exact systems and model
rails, copied-input SHA256 digests, ordered outcomes and the ledger snapshot.
Provider keys are never included in these manifests.

Outcomes distinguish `complete`, `partial`, `failed` and `not_started`, with
caller-owned persona attribution. A session that stopped before it finished but
still returned a valid structured answer ends `partial` with reason
`stopped_early` and keeps its findings: a `done` answer whose stop reason names a
budget wrap-up (any stop reason starting `budget_`, such as `budget_wrapup`), or
an `error` with any named stop reason whose answer parsed against the schema,
including a stop reason this version does not know. The exceptions are `budget`
(handled as a budget stop) and the stops where nare refused or never produced the
answer (`schema_violation`, `reads_required`, `no_answer`, `max_tokens`,
`repetition`): those still fail, and any document nare kept is not an answer. A
wrap-up answer that crossed the allowance is still `stopped_early`. Its
`stop_reason` records nare's own value. An `error` without a stop reason is a
failed request and never an answer, and a reply cut off at the output cap still
fails as `output_cap`. `output_available` distinguishes explicit
validated empty findings from unavailable output. Latest complete schema-valid
output survives later invalid text; earlier documents are not implicitly
aggregated. Findings remain candidates until code verifies their anchors.
The aggregate records failure, partial coverage, actual usage, review exhaustion
and overshoot. The ledger and per-session records expose accounting confidence.
Malformed or inconsistent protocol evidence fails and closes admission rather
than inventing an empty success.

Timeouts and caller cancellation terminate and reap owned process groups. A
session sent capacity flags has its deadline moved out by the queue waits nare
announces and the slot waits nare reports once they end, bounded per session
by the block's `wait_seconds`; every other session's deadline is its timeout.
A slot wait still in progress at the deadline is not credited, so that session
ends as `timeout`.
Cancellation waits for cleanup before propagating and does not publish a
completed wave manifest. Captures and prepared input bytes remain unchanged.
Provider failures retain logs and session evidence with uncertain accounting.
Under contract 1, nare records a denied fabricated ask call as a blocked terminal
session; the engine treats blocked sessions as failed without deriving a verdict.
Under contracts 2 and 3 (nare 2026.10.7 and newer), the denied ask is an ordinary error
tool result and the session continues to its answer.

For panel execution, each admitted correction's `attempt-0002/` retains an
anchor-only schema, original request IDs, exact unchanged system and model rail,
filtered root, invocation, streamed output, saved session and typed result.
Only file/line/side anchors can change. Omitted or still invalid corrections drop
their original findings. Valid partial correction documents count, including
empty corrections. A known budget-stopped correction with no document also
drops unresolved originals; failed, protocol-invalid or uncertain corrections
fail the panel without a verdict. See [panel.md](panel.md) for final publication
and replay contracts.

## Offline installed CLI proof

Set `SCRUTARE_TEST_NARE_EXECUTABLE` to the absolute installed console path for
nare 2026.12.23, then run:

```sh
uv run --python 3.10 --locked --extra dev pytest tests/test_nare_cli_integration.py
uv run --python 3.14 --locked --extra dev pytest tests/test_nare_cli_integration.py
```

The helper uses that console script's separate Python 3.14 interpreter and
replaces `nare.cli.make_transport` with a deterministic `FakeProvider`.
During metadata discovery only, the helper reports the unused OS shell sandbox
as unavailable, avoiding its host-probing subprocess while retaining the strict
network/process audit. Review execution still offers only `read`.
Parser, loop, policy/dispatch, schema validation, token accounting, JSONL and
persistence remain real. The proof verifies overlapping processes, isolated
contexts, exact systems/rails, filtered and empty input boundaries, tool denials,
after-turn budget stops, terminal overshoot, disjoint cache counts, cumulative
resume evidence, remaining retry grants, provider failure and process cleanup.
It also runs the complete panel producer, including successful and denied
corrections, shared remaining grants, partial and missing initial documents,
fatal correction results, filtered correction tools, duplicate/conflicting
source preservation, exact correction rails and replay of producer artifacts.
Scenario selection reads existing purpose, the task prompt (positional or its
`--prompt-file`) and attempt data; it never rewrites the persona system or
changes the runner's invocation.
The OpenAI SSE fixture replaces only the HTTP client boundary with fragmented
SSE responses. It retains the actual installed parser, vendor transport, loop,
tools, schema validation, accounting and persistence. It checks read tool-call
assembly followed by final findings, exact disjoint usage, and failure without
a verdict on interruption or missing usage. It makes no live provider claim.
The installed-wheel proof in `tests/test_installed_review.py` also launches
Scrutare's real console/module entrypoints outside the source checkout. It uses
the same nare factory substitution and a fake gh executable with actual HTTP
header/receipt framing and recorded POST input. Capture, service orchestration,
panel, posting journal and replay remain production code. Scenarios cover
approval, blocking findings, correction, comment mode, partial coverage, failed
or missing output, closure, missing runtime and uncertain
delivery. It checks installed import paths, version agreement, exact result
bytes, complete manifest digests and saved/posted canonical replay identity.
No live GitHub or model delivery is established by these offline fixtures.
No network, credential or model access is needed during the scenario runs;
building and installing the test wheel can download public build dependencies.

Absent runtime configuration permits an explicit local skip. A configured
missing, nonexecutable or incompatible runtime fails. CI installs the pinned
public release outside the checkout and project virtual environment using its
own locked dependencies, requires the executable setting, and runs the proof
in both existing Python jobs. Both jobs retain environment, test, lint, strict
type, wheel and installed CLI gates. A skip is not proof that this boundary works.

The installed [iterative strategy proof](iterative-review.md) and
[debate strategy proof](debate.md) exercise their actual multi-round execution
through installed nare and candidate wheel artifacts.
