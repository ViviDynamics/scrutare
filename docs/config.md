# Configuration reference

The standalone configuration is one YAML mapping in `scrutare.yaml`. The
configuration loader validates it without calling a model or GitHub. Model
identifiers are always explicit: there is no default billable model.

For multiple projects, [organization configuration](organization-config.md)
lets an operator supply shared defaults and limits. The same fields below can
appear in each layer. Scrutare resolves the selected layers before applying
profiles and built-in defaults.

A minimal valid file is:

```yaml
models:
  default:
    model: your-model
```

All other fields take the defaults below. Each section must be a mapping,
collections must be YAML lists, and strings must be nonempty. Unknown fields,
duplicate keys at any level, nonstring field keys, unsafe YAML tags, malformed
YAML, recursive aliases, and nonmapping documents fail with `ConfigError`.
Sections cannot be `null`. YAML booleans and floats do not count as integers.
Errors identify a field path or YAML location without echoing field values.

## Fields and defaults

| Field | Accepted values | Default |
| --- | --- | --- |
| `profile` | `self-hosted@1` (requires `provider: openai` on every rail) | none |
| `strategy` | `panel`, `iterative`, `debate` | `panel` |
| `operator_defaults.strategy` | Written by the App, never by a repository: the strategy its operator's default filled because the file named none; must equal `strategy`. A repository's file that contains `operator_defaults` is refused by the CLI, the Action, MCP, `scrutare setup` and the App ([App default strategy](app.md#default-strategy)) | none |
| `rounds.max` | Positive integer | `3` |
| `personas` | Nonempty list of built-in names or inline definitions; unique names | `senior-dev`, `junior-dev`, `security`, `devops` |
| `budgets.per_persona_tokens` | Positive integer | `100000`; `300000` with `context.enabled` ([why](#budgets-with-repository-context)) |
| `budgets.review_max_tokens` | Positive integer | `500000`; `1500000` with `context.enabled` |
| `budgets.wrapup` | Number above 0 and at most 1, or `false` (YAML `off` reads the same) | `0.85` ([final answer turn](#final-answer-turn-before-the-budget)) |
| `models.default.provider` | `anthropic`, `openai` | `anthropic` |
| `models.default.base_url` | HTTP or HTTPS URL with a host, or `null` | `null` |
| `models.default.model` | Explicit nonempty string | Required |
| `models.default.structured_output` | `json_schema`; `json_object` or `tool_call` (requires `provider: openai`); or `null` | `null` (off) |
| `models.default.max_output_tokens` | Positive integer, or `null` | `null` (off) |
| `models.default.proxy_num_retries` | Nonnegative integer (requires `provider: openai`), or `null` | `null` (off) |
| `models.default.request_retries` | Integer from 0 to 10, or `null` | `null` (never resend) |
| `models.default.request_retry_seconds` | Positive number (requires `request_retries` above 0), or `null` | `null` (60 when retries are on) |
| `models.default.cache_breakpoints` | Boolean (requires `provider: openai`), or `null` | `null` (off) |
| `models.default.effort` | `low`, `medium`, `high`, `xhigh`, `max`, or `null` | `null` (not sent) |
| `models.default.max_cutoffs` | Integer from 0 to 3, or `null` | `null` (the first cut-off reply ends the session) |
| `models.overrides` | Mapping from a configured persona name to partial model settings | `{}` |
| `models.capacity` | Capacity queueing on openai rails: `mode` `off`, `fixed` or `adaptive`, plus that mode's values | `mode: off` |
| `models.preflight` | Route checks before anything is claimed: `route` and `request` booleans, `timeout_seconds` up to 300 | both `false` (off) |
| `models.session_timeout_seconds` | Positive number up to 21600, or `null` ([session timeout](#session-timeout)) | `null` (600 seconds) |
| `models.session_wrapup_seconds` | Positive number below the session timeout, or `null` to disable the [soft deadline](#soft-deadline) | `null` |
| `models.enforce_wrapup_seconds` | Start the final answer at the time limit even between reads. Requires `session_wrapup_seconds` and at least one read request | `false` |
| `models.session_wrapup_turns` | Positive model response count for the [soft deadline](#soft-deadline) | `null` |
| `models.reserve_final_turn` | Reserve the last response for a tool-free answer. Requires at least two configured turns | `false` |
| `inspection.batch_lines` | Positive integer target for [focused file batches](#focused-file-batches), or `null` | `null` |
| `inspection.compact_context` | Start discovery with a [compact source index](#compact-source-index). Requires `context.enabled` | `false` |
| `inspection.short_paths` | Combine the [index and patch](#compact-source-index) and give captured files short names. Requires `inspection.compact_context` | `false` |
| `inspection.targeted` | Use [targeted review](#targeted-review) with a panel, repository context and comment delivery | `false` |
| `inspection.compare_behavior` | Trace one input through a caller on both revisions. Requires `inspection.targeted` | `false` |
| `inspection.continue_batches` | Run the remaining [file batches](#focused-file-batches) after one times out or loses its provider. Requires `inspection.batch_lines` | `false` |
| `inspection.generated_shell_checks` | Check for lost failure status in Python code that generates Bash. Requires `inspection.targeted` | `false` |
| `context.tests_and_contracts` | Find [supporting tests and API contracts](repository-context.md#tests-and-api-contracts) at the head revision. Requires `context.enabled`. | `false` |
| `verdict.blocking_categories` | List drawn from the fixed vocabulary | `correctness`, `security`, `regression` |
| `verdict.advisory_categories` | List drawn from the fixed vocabulary | `style`, `consistency`, `docs` |
| `verdict.require_anchor_evidence` | Require [evidence at the reported line](#evidence-at-the-reported-line) for model blockers. Requires v2. | `false` |
| `verdict.escalate_dropped_blockers` | Require human review if an otherwise approved panel lost a potential blocker outside the patch. Requires `require_anchor_evidence` and a panel without assessment. | `false` |
| `verdict.require_failure_path` | Require an example and [source-matched steps](#failure-paths) for model blockers. Requires `verdict.require_anchor_evidence`. | `false` |
| `verdict.require_statement_quotes` | Reject bare control headers and standalone comments as evidence. Requires `verdict.require_failure_path`. | `false` |
| `verdict.require_verified_examples` | Hold model blockers for [independent example verification](regression.md#verify-a-reviewers-failure-example). Requires `require_statement_quotes` and `inspection.compare_behavior`. | `false` |
| `github.post_mode` | `comment` (advisory), `review` (allow approvals and change requests) | `comment` |
| `github.inline_comments` | `all` or `blocking`. The latter moves advisory model findings into a [collapsed summary](posting.md#inline-comments) without changing the verdict. | `all` |
| `github.human_reviewers` | List of nonempty reviewer-name strings for escalation | `[]` |
| `github.paths.include` | List of nonempty glob strings | `[]` |
| `github.paths.exclude` | List of nonempty glob strings; an explicit list replaces the whole default ([keep the defaults and add to them](path-filters.md#keep-the-defaults-and-add-to-them)) | `["docs/**", "*.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "**/vendor/**", "**/node_modules/**", "*.min.js", "*.min.css", "*.snap"]` |
| `github.paths.review_docs_with_code` | Boolean; `true` reviews a changed file that only `docs/**` or `*.md` exclude whenever another changed file is reviewed, so documentation is checked against the code it describes ([path filters](path-filters.md#documentation-that-a-code-change-describes)) | `true` when `exclude` is unset, `false` with an explicit `exclude` |
| `github.paths.exclude_generated` | Boolean; `true` also leaves out files the head's root `.gitattributes` marks `linguist-generated` ([path filters](path-filters.md#what-the-defaults-leave-out)) | `true` |
| `github.timing_footer` | Boolean; `false` leaves the [review time line](#review-timing) out of the posted summary | `true` |
| `github.review_drafts` | Boolean; `false` gives a draft pull request no review until it is marked ready ([holds](#holds-for-drafts-and-required-checks-opt-in)) | `true` |
| `github.require_checks` | Up to 20 distinct check run names, each at most 200 characters, that must all pass before the App reviews a head ([holds](#holds-for-drafts-and-required-checks-opt-in)) | `[]` (off) |
| `github.checks_timeout_seconds` | Integer from 1 to 86400: how long the App waits on a required check that is pending or missing | `3600` |
| `github.quiet_seconds` | Integer from 0 to 3600: the App starts a push's review only after the pull request has had no newer push for this long ([push bursts](#push-bursts-opt-in)) | `0` (off) |
| `github.stop_superseded` | Boolean; `true` lets the App stop a running review when a newer push arrives, before it posts ([push bursts](#push-bursts-opt-in)) | `false` |
| `findings.protocol_correction` | Boolean; `true` requires v2 evidence and OpenAI rails; takes precedence over citation correction | `false` (off) |
| `findings.citation_correction` | Boolean; `true` requires `findings.evidence: v2` and `provider: openai` on every rail | `false` (off) |
| `findings.citation_check` | `post_session`, or `session` (requires `findings.evidence: v2` and a nare release that advertises `check_command`; excludes both correction turns) | `post_session` |
| `findings.max_corrections` | Integer from 1 to 3 (requires `citation_check: session`), or `null` | `null` (2 with `session`) |
| `findings.cited_reads` | Boolean (requires `citation_check: session` and a release that advertises `cited_reads.map`) | `false` (off) |
| `findings.trace_correction` | Allow one [failure path repair](#failure-paths). Requires cited reads, required failure paths and OpenAI rails | `false` (off) |
| `findings.trace_correction_timeout_seconds` | Positive time limit for the optional citation repair. Requires `trace_correction`. | Remaining session time |
| `findings.match_trace_lines` | Try unique source-line matches before model repair. Requires `trace_correction` | `false` |
| `findings.match_deleted_lines` | Correct a comment placed on the wrong side of a deletion. Requires `match_trace_lines` and `verdict.require_statement_quotes` | `false` |
| `findings.match_deleted_blocks` | Recover a base-only failure path within one contiguous deletion. Requires `match_deleted_lines` | `false` |
| `findings.match_reanchored_lines` | Recheck citations after a panel moves a comment. Requires `match_trace_lines`, `verdict.require_statement_quotes` and a panel without assessment | `false` |
| `findings.match_corrected_lines` | Recheck a corrected quote and its comment location together using recorded reads. Requires `match_trace_lines` and `verdict.require_statement_quotes` | `false` |
| `findings.match_blank_lines` | After a reference repair, move a comment from a blank line to one adjacent quoted operation. Requires `match_trace_lines` and `verdict.require_statement_quotes` | `false` |
| `findings.match_off_patch_lines` | Recover an off-patch comment from a unique nearby quote in its own citation. Requires `match_trace_lines` and `verdict.require_statement_quotes` | `false` |
| `findings.artifacts.enabled` | Boolean; `false` turns off the deterministic [artifact check](findings.md#artifact-check) for committed binaries, generated output and runtime state | `true` |
| `findings.artifacts.allow` | List of unique repository-relative path patterns (the `github.paths` pattern rules) for files that are meant to be committed; the check never flags them | `[]` |
| `replies.enabled` | Boolean; `true` requires `strategy: iterative` | `false` |
| `replies.trust` | `write` (verified write access), `anyone` (any non-bot account) | `write` |

Validation only accepts settings here. It does not execute strategies, enforce
budgets, filter paths, derive a verdict, or post reviews. Configured capture uses
the typed path settings to prepare a filtered reviewer view. See the
[path filters guide](path-filters.md) for the glob dialect, rename exclusions,
artifact format, and persona input API. Configuration has no API-key,
credential, or arbitrary extension fields.

## Budgets with repository context

With `context.enabled`, a persona reads related files as well as the diff, and
every turn re-reads the growing transcript. nare's `--budget-tokens` counts those
cache-read tokens in full, so the plain defaults ran out on ordinary pull
requests. When context is enabled, each budget field the file leaves unset
defaults to three times its plain value (`CONTEXT_BUDGET_FACTOR`):
`per_persona_tokens: 300000` and `review_max_tokens: 1500000`. A value the file
sets always wins. The captured `config.json` records both resolved values, so a
replay never applies a newer default. Scaling the default was chosen over
discounting cache reads because nare enforces the budget on its own reported
totals; a discount in Scrutare alone would let a session's grant and nare's stop
disagree. Most of the added allowance is cache reads, which providers bill well
below fresh input.

## Final answer turn before the budget

A persona that reaches its token budget used to stop with nothing: whatever it had
found was lost, and on a large change every persona could stop that way (#194).
With a runtime that offers `--budget-wrapup`, a session can get one final answer turn before its budget
stops it. `budgets.wrapup` is the share of each session's budget at which nare
makes the next turn that final turn: tools disabled, and the model told to answer
now with what it has found. nare also takes it earlier when the next turn is
expected not to fit in what is left. The default is `0.85`; `false` turns the
turn off, and a session then stops at its budget as before.

The share applies only where a stopped-early answer can be used: the discovery
sessions of `strategy: panel` without `findings.assessment`. Every other session
is sent `off` and stops at its budget exactly as before the option existed: an
anchor correction, an assessor, a debate or discussion position, every session of
an iterative review, and the discovery sessions of a panel with assessment.
Each of those consumers needs a session that finished. A stopped-early answer
there would mark discovery or assessment incomplete, or make an iterative round
ineligible, and fail a review that used to post. The tool-free citation and
protocol correction turns and the route preflight request also send `off`: each
is already a single answer turn. Scrutare always sends the option explicitly to
a runtime that lists it, so a later nare default never changes a review. A
runtime without the option receives no such flag and has no budget wrap-up turn.

An answer on the final turn ends nare's run `done` with stop reason
`budget_wrapup`. Scrutare never reads that as complete: the session ends
`partial` with reason `stopped_early`, its findings are kept, and the review
names the persona as stopped early and never approves
([panel](panel.md), [outcomes](session-fanout.md)). A final turn that does not
give an accepted answer ends as a budget stop, as before.

nare 2026.12.23 can also count cache reads at a weight against the budget
(`--budget-cache-read-weight`). Scrutare does not send it, so every token
counts in full, as before. The review ledger grants each session its share of
`budgets.review_max_tokens` and settles it on nare's raw reported usage; a
weight applied in nare alone would let a session's raw spend run past its grant
and draw down the review ceiling the other personas share. Adopting it needs the
ledger to count the same weighted figure.

## Personas

The built-in names are `senior-dev`, `junior-dev`, `security`, and `devops`.
Each list entry can instead define a persona with exactly two fields:

```yaml
personas:
  - senior-dev
  - name: accessibility
    system_prompt: |
      Review the changed interface for accessibility issues.
```

An inline `name` is a lowercase slug beginning with a letter. It contains
letters and digits separated by single hyphens, matching
`[a-z][a-z0-9]*(?:-[a-z0-9]+)*`. `system_prompt` is a nonempty string;
its whitespace is preserved. An inline definition can replace a built-in
name, but every name must occur only once in the configured panel.
An undefined custom name cannot be used as a bare string. See the
[persona authoring guide](writing-personas.md) for the built-in perspectives,
complete custom and replacement examples, prompt guidance, and registry API.

## Profiles

A profile fills a fixed set of opt-in options with fixed values, so a
repository does not assemble them by hand:

```yaml
profile: self-hosted@1
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: onprem/<model>
```

The one profile is `self-hosted@1`, for an OpenAI-compatible self-hosted
backend. It sets `structured_output: json_schema`, `max_output_tokens: 20000`
and `proxy_num_retries: 0` on the default rail, `models.preflight.route: true`,
and, for reviews of the matching shape, `context.line_counts`,
`findings.protocol_correction` and `findings.assessment.tokens: 50000`. The
[self-hosted guide](self-hosted.md) gives each value, the evidence behind it,
the options it leaves at their defaults and why, and what remains unqualified.

- The value is `NAME@VERSION`. A bare name, an unknown name or an unknown
  version fails at load, and a version's values never change.
- A field the file sets, `null` and `false` included, overrides the profile.
  Overrides inherit the filled default-rail fields like any other.
- `self-hosted@1` requires `provider: openai` on every rail and is refused
  otherwise.
- An error on a value the profile filled names the profile.
- `config.to_dict()` records `profile` and every field the profile covers
  explicitly, so the record parses back to the same settings. A file without
  `profile` records exactly what it did before.

`scrutare config show` prints the resolved configuration and the source of
each value the profile covers; see the [CLI guide](cli.md#inspect-a-configuration).

## Model inheritance

The default rail resolves omitted `provider` to `anthropic` and omitted
`base_url` to `null`. Its `model` must be supplied even when every persona has
an override. The `openai` provider supports compatible gateways and local
endpoints. HTTP URLs such as `http://localhost:8000/v1` and
`http://127.0.0.1:11434` are accepted alongside HTTPS URLs.

An override can supply any subset of `provider`, `base_url`, and `model`:

```yaml
models:
  default:
    provider: openai
    base_url: http://localhost:8000/v1
    model: your-model
  overrides:
    security:
      model: your-security-model
    devops:
      base_url: null
    junior-dev: {}
```

Omitted fields inherit the review-wide default. Explicit `base_url: null`
clears an inherited URL. Empty override mappings inherit the whole default.
`provider` and `model` cannot be `null` or empty, and a URL must have a host
and a valid optional port. Override keys must name personas present in the
configured panel, including inline personas.

## Schema-constrained output (opt-in)

Self-hosted models can end a session with a final answer that is not valid
JSON for the required schema. A rail can ask the backend to enforce the schema
at decode time instead:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: onprem/glm-5.3-flash
    structured_output: json_schema
```

Every nare session on that rail (discovery findings, assessment, discussion
positions and chair selections, anchor corrections) is launched with nare's
`--structured-output json_schema`. nare then sends the OpenAI-compatible
`response_format` `json_schema` with the session's own output schema on the
turns where it can: the single schema correction turn, after a final answer
fails the schema, which is sent without tools. Tool-using turns stay
unconstrained, because a constrained request cannot call `read` (measured on
vLLM behind LiteLLM: the model invents an answer instead). A valid first answer
is accepted as before. The setting is a transport aid only: every answer is
still decoded by the same findings, assessment, discussion, identity and
citation validation, and an answer that fails it fails the session as before.

The setting is off by default and inherited by overrides like the other rail
fields; an override can set it alone or clear an inherited value with `null`.
It is refused before any session launches when the nare runtime does not
advertise the capability for that rail's provider: the openai rail from nare
2026.10.12, the anthropic rail on contract 3 or later runtimes that list it (the pinned
2026.12.23 does). Use it only with a backend that enforces `response_format`
json_schema, such as vLLM; an OpenAI-compatible server that ignores the field
answers unconstrained, and validation still decides.

On the anthropic rail nare sends Anthropic's structured outputs instead,
`output_config.format` with the schema passed through the SDK's
`transform_schema`, on the same turns. Every schema Scrutare sends passes
nare's startup check for that rail. Two limits apply there. Anthropic enforces
only part of JSON Schema at decode time (types, `required`, `enum`, closed
objects), which covers Scrutare's schemas. And nare withholds the tools on the
constrained turn by sending an empty tool list while the earlier `read` calls
and their results are still in the transcript. The offline proof shows that
request shape through the real transport. It has not been run against a live
Anthropic endpoint, and the [citation correction](#citation-correction-turn-opt-in)
requires the openai rail because Anthropic refused tool blocks in a request
that defines no tools. Treat the anthropic constraint as unproven until a live
run confirms the correction turn is accepted. A refusal fails the session as a
provider failure; it cannot produce a wrong answer.

### Answer encodings on the openai rail

Some self-hosted backends (vLLM behind LiteLLM, for example) are stronger at a
forced tool call than at `response_format` json_schema, or support one and not
the other. An openai rail can choose the encoding nare uses on the same
constrained turns:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: onprem/glm-5.3-flash
    structured_output: tool_call
```

| Value | What nare sends on a constrained turn |
| --- | --- |
| `json_schema` | `response_format` `json_schema` with the session's schema, `strict: true` |
| `json_object` | `response_format: {"type": "json_object"}`: JSON syntax only, the schema is checked locally |
| `tool_call` | only the forced `nare_final_answer` function, whose parameters are the session's schema, with `parallel_tool_calls: false` |

The session is launched with `--structured-output json_object` or
`--structured-output tool_call` in place of `json_schema`, and nothing else in
its argv changes. A `tool_call` answer function is never an action: nare
decodes exactly one call with no accompanying text into the answer text, and a
missing, extra or malformed call spends the same correction as a schema-invalid
answer. In every encoding nare still validates the answer against the schema,
its usage, truncation and repetition guards stay active, and Scrutare's own
validation decides as before.

Both values need nare 2026.11.109 or newer, whose `nare contract` lists each
provider's modes under `structured_output.provider_modes`; the pinned release
does. A review that asks for one on a runtime that does not list it for the
openai rail is refused before any session launches, and a review that never
asks is unaffected. nare offers neither on the anthropic rail, so
configuration refuses them there at load:
`models.default.structured_output: tool_call requires provider openai`. An
anthropic override does not inherit one from an openai default: the load error
says so, and the override clears it with `structured_output: null` or chooses
`json_schema`.

When no rail sets it, the canonical configuration, rail records,
`invocation.json` and `result.json` are byte-identical to earlier releases.
When any rail sets it, every rail in `config.to_dict()` records
`structured_output` (with `null` where it is off), each session's
`invocation.json` records it in `rail` and its argv, and `result.json` records
`{"mode": MODE, "constrained_turns": N}`, where `MODE` is the rail's encoding
(`constrained_turns` is `null` when the session never reported). [Replay](replay.md) reports `structured_output_unrecorded` or
`structured_output_result_disagrees` as invalid when a session's record does not
match a configured rail, and `structured_output_evidence_missing` as incomplete
when a launched session's record is missing or an opted-in run has no session
attempt.

## Per-request output token cap (opt-in)

Without a cap, a single model request can generate until the session timeout
kills it: nare's OpenAI transport sends no `max_tokens` unless it is asked to,
and an OpenAI-compatible server such as vLLM then bounds the request only by
the context window. A rail can cap every request instead:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: onprem/glm-5.3-flash
    max_output_tokens: 12000
```

Every nare session on that rail is launched with `--max-tokens 12000`, and nare
sends `max_tokens: 12000` on every request of the session, tool turns included.
The session's token budget (`budgets`) still bounds the whole session; the cap
bounds each request.

A request cut off at the cap (OpenAI `finish_reason: length`, which nare reports
as stop reason `max_tokens`) fails its session with reason `output_cap`. When
the cut-off turn also exhausts the session's token budget, nare's after-turn
budget check replaces the terminal stop reason with `budget`; Scrutare then
reads the cut-off from nare's error event "the model's turn was cut off at
max_tokens" in the stream, and still records `output_cap` (with `reached: true`;
`stop_reason` stays nare's `budget`, and `overshoot_tokens` still measures the
overrun). nare
does not run tool calls from a cut-off turn, and Scrutare never uses any answer
from a capped session, including a schema-valid document an earlier tool turn
carried. The cut-off response reported its usage, so the session's tokens stay
in the review's shared accounting in full (`accounting_complete: true`). A
capped session is then handled like any other failed session of its phase
(for discovery or assessment, the review ends without a verdict). It is not a
budget overrun, so an opt-in overrun
`fallback` never applies to it. It is never a silent partial answer.

The setting is off by default, accepted on either provider, and inherited by
overrides like the other rail fields; an override can set it alone or clear an
inherited value with `null`. Every supported nare release (2026.10.0 and newer)
accepts `--max-tokens`, so no capability check is needed. With the cap off, a
backend's own length stop remains a `provider` failure, as before.

When no rail sets it, the canonical configuration, rail records,
`invocation.json` and `result.json` are byte-identical to earlier releases.
When any rail sets it, every rail in `config.to_dict()` and `fanout.json`
records `max_output_tokens` (with `null` where it is off), each session's
`invocation.json` records it in `rail` and its argv, and `result.json` records
`{"limit": N, "reached": true|false}`. [Replay](replay.md) audits these records.

## Per-request proxy retries (opt-in)

Set `models.default.proxy_num_retries: 0` on an OpenAI rail to ask a compatible
proxy such as LiteLLM for zero retries on every request (nare 2026.10.33 or newer). Scrutare passes
`--proxy-num-retries 0` to nare, including tool and correction turns. This controls
proxy retries; verify the proxy's support and fallback behavior separately.

The setting accepts nonnegative integers, inherits through persona overrides,
and can be cleared with `null`. Other providers refuse it, and an override that
changes the provider must clear the inherited value with `null`. The inspected nare
contract must advertise the capability before any session starts.

When unset everywhere, request arguments and canonical configuration retain their
previous bytes. When any rail opts in, canonical configuration and `fanout.json`
record the setting on all rails (`null` where off). Each invocation records its
rail and exact native flag; replay rejects a missing or altered retry control.
The default remains off.

## Request retries (opt-in)

Scrutare starts every contract 3 or later session with `--request-retries 0`, so one
transient provider failure (a timeout, a dropped connection, HTTP 429, 502,
503, 504 or 529) ends the session, and with it the review and every token it
had spent. A rail can let nare resend the failed request instead:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: your-model
    request_retries: 3
    request_retry_seconds: 120
```

Every nare session on that rail, correction turns included, is launched with
`--request-retries 3 --request-retry-seconds 120`. nare resends one failed
model request up to that many times, waiting 2, 4, 8 and 16 seconds and then 30
each (longer when the provider sends `Retry-After`), and never waits past the
seconds bound for one request. The count is per request, not per session.
Without `request_retry_seconds` Scrutare passes 60. A failure that is not
transient (400, 401, 403, 404, 422, and a 500 on the openai rail) still ends
the session on the first attempt. The session timeout is unchanged and covers
the waiting, so a session can still time out while it waits.

`request_retries` accepts an integer from 0 to 10 on either provider, inherits
through overrides, and is cleared with `null`. The cap is Scrutare's: nare
takes any count, and ten resends of one request already wait far longer than
the default bound allows. `request_retry_seconds` accepts a positive number and
requires `request_retries` above 0 on the same rail. The bound belongs to the
resends, so an override that sets `request_retries` to 0 or `null` does not
inherit the default rail's `request_retry_seconds`; setting the bound itself
on such an override is refused.
The runtime must be a contract 3 or later nare that lists `--request-retry-seconds`;
otherwise the wave is refused before any session starts. This is separate from
`proxy_num_retries`, which asks a proxy to retry upstream inside one of nare's
attempts.

Accounting. A failed attempt adds no turn, no `cost` event and no usage, and
the resent request carries the same bytes, so a caching backend's prefix still
hits. Scrutare counts tokens from `cost` events and reconciles their sum with
nare's result, so a resend is never counted twice; the installed proof checks
this through the real transport, including a resumed correction turn. What no
one reports is anything a provider charged for the abandoned attempt, for
example a reply that was generated and then lost when the connection dropped.
With retries on, treat a session's usage as a lower bound by at most its
resends, each of one request. `accounting_complete` keeps its meaning: every
token nare reported was counted once.

When no rail sets it, argv, the canonical configuration and every record keep
their previous bytes. When any rail sets it, every rail in `config.to_dict()`
and `fanout.json` records `request_retries` (`null` where it is off), each
session's `invocation.json` records it in `rail` and its argv, and
`result.json` records `{"limit": N, "retried": M}`, where `M` counts the
resends in the retained streams (`null` for a session that never started).
A retry record on a session that asked for none, or a count that disagrees
with nare's own, fails the session as a protocol failure.
[Replay](replay.md) audits these records.

## Prompt-cache breakpoints (opt-in)

`cache_breakpoints: true` on an openai rail adds `--cache-breakpoints` to each
of its sessions. nare then marks two positions in every request with
`cache_control: {"type": "ephemeral"}`: the newest block of the transcript and
the last tool. Chat Completions has no breakpoint of its own, so this only
helps behind a proxy that forwards the marker to a caching backend, such as
LiteLLM in front of Anthropic or Bedrock. A server with automatic prefix
caching (OpenAI, vLLM) needs no marker, and one that does not know the field
may refuse the request; nare's error then names the option. A cache hit shows
up as `cache_read` in the session's usage.

The setting is a boolean, off by default, inherited by overrides and cleared
with `null`. Other providers refuse it: the anthropic rail always marks. An
override that changes the provider and inherits the setting is refused with a
message that says so; set `cache_breakpoints: null` on that override. The
runtime must be a contract 3 or later nare that advertises the capability for the
openai rail. When any rail sets it, the canonical configuration and
`fanout.json` record it on every rail, `invocation.json` records it in `rail`
and its argv, and `result.json` records `{"enabled": true|false}`.

## Reasoning effort (opt-in)

`effort: high` adds `--effort high` to each session on that rail. On the
anthropic rail nare sends `output_config: {"effort": "high"}` with adaptive
thinking; on the openai rail it sends `reasoning_effort: "high"`, and what a
level means belongs to the server behind `base_url`. A model that does not take
a level answers with its own error, which fails the session as a provider
failure. The accepted levels are `low`, `medium`, `high`, `xhigh` and `max`;
the runtime must list the level among its `--effort` choices.

Thinking counts toward the output cap, so nare raises its default cap when
effort is set and `max_output_tokens` is not: 64000 on a streamed turn, and the
model's nonstreaming ceiling otherwise. Scrutare's anthropic sessions are not
streamed. Set `max_output_tokens` to choose the cap yourself.

The setting is off by default, accepted on either provider, inherited by
overrides and cleared with `null`. When any rail sets it, the canonical
configuration and `fanout.json` record it on every rail, `invocation.json`
records it in `rail` and its argv, and `result.json` records
`{"level": "high"}`. nare's session file records the effort each invocation
sent; a file that records another level fails the session as a protocol
failure.

## Cut-off recovery (opt-in)

Scrutare starts every contract 3 or later session with `--max-cutoffs 0`, so a reply
the provider cut off at the output cap, or one that repeated itself until nare
stopped it, ends the session at once. A rail can let nare correct such replies
instead:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: your-model
    max_output_tokens: 20000
    max_cutoffs: 1
```

Every nare session on that rail, correction turns included, is launched with
`--max-cutoffs 1` in place of `--max-cutoffs 0`, and no other option changes.
What nare then does (nare `docs/contract.md`, "Cut-off replies"):

- A reply that stopped at the output cap (`stop_reason` `max_tokens`) or that
  repeated one span until it was cut off (`repetition`: the last 2048
  characters repeat one span of at most 256 characters at least eight times,
  or the same with digits folded, which catches a counting loop) is corrected
  while the budget lasts. The correction is one user message telling the model
  to reason briefly, write each record once and return the complete answer,
  and that the tool calls in the cut-off reply did not run.
- The cut-off reply still counts as a turn against the session's turn limit,
  and its tokens are charged to the session and the review budget like any
  other reply. A correction is another full reply, so each one can cost up to
  `max_output_tokens` more output.
- Each cut-off is a `progress` event with a `cutoff` detail (`kind`,
  `output_tokens`, `attempt`, `limit`, `corrected`), and nare's result and
  session record `cutoffs`, the count over the session's life.
- With the budget spent, the session ends `error` with `stop_reason`
  `max_tokens` or `repetition`, exactly as the first cut does under 0, and the
  review treats it as before.
- The budget is per invocation, so a resumed correction turn gets its own.

`max_cutoffs` accepts an integer from 0 to 3 on either provider, inherits
through overrides, and is cleared with `null`. The cap is Scrutare's: nare
takes any count, and nare's own command-line default is 2, which Scrutare never
inherits. The runtime must be a contract 3 or later nare that lists `--max-cutoffs`
taking a value (every contract 3 and 4 release does); against an older runtime the
wave is refused before any session starts.

When no rail sets it, argv, the canonical configuration and every record keep
their previous bytes. When any rail sets it, every rail in `config.to_dict()`
and `fanout.json` records `max_cutoffs` (`null` where it is off), and each
session's `invocation.json` records it in `rail` and as the `--max-cutoffs`
value. It leaves no `result.json` record of its own: the retained stream and
session file carry nare's count. [Replay](replay.md) binds the recorded rail to
the configuration and the argv value to the recorded rail.

The setting is unmeasured: no qualification schedule has run with it, and
[`self-hosted@1`](self-hosted.md) does not set it.

## Session timeout

Each nare session of a review runs under one wall-clock bound, 600 seconds
unless the configuration sets another:

```yaml
models:
  session_timeout_seconds: 1800
```

The field sits under `models`, not on a rail: it bounds every session of the
review alike, whichever rail it runs on. It accepts a positive number up to
21600 (the App's longest job deadline), or `null`. A session that reaches the
bound is stopped and fails as a timeout. A resumed correction turn continues
its session's deadline rather than starting a new one, and
[capacity queueing](#capacity-queueing-opt-in) still credits announced waits,
up to `models.capacity.wait_seconds`, against the same deadline.

Where it applies:

- `scrutare review` and the MCP `review` tool run every session under it.
- The GitHub App runs the same CLI, so its jobs follow the repository's
  setting. The App refuses a job whose configured timeout, plus the capacity
  wait credit when queueing is on, is not below `SCRUTARE_APP_JOB_TIMEOUT`,
  before any preflight or review starts ([App guide](app.md#job-deadline-and-token-refresh)).
- `python -m scrutare.evaluation run` uses the configured value when there is
  one. `--timeout-seconds` applies only to a configuration that sets none, and
  a flag that disagrees with a configured value is refused before anything
  runs. With neither, sessions run under 600 seconds as before.

Unset, the canonical configuration and every record keep their previous bytes,
and each session's `invocation.json` still records `timeout_seconds: 600.0`.
Set, `config.json` records `models.session_timeout_seconds`, and
[replay](replay.md) requires every session's recorded `timeout_seconds` to
equal it.

The setting is unmeasured as a default: the GLM campaigns ran 600 seconds in g2
and s1 and 1800 from s2 on, but [`self-hosted@1`](self-hosted.md) does not set
it.

### Soft deadline

For an OpenAI-compatible panel without assessment, set
`models.session_wrapup_seconds` below `models.session_timeout_seconds`.
The [targeted example](../examples/self-hosted-targeted.yaml) uses 600 and
1200 seconds respectively. The setting defaults to off. Shorter file
batches reserve the same fraction of their allocated time for an answer.
Credited capacity waits extend both deadlines.

For the same type of panel, `models.session_wrapup_turns` sets a positive
integer threshold on completed model responses. It defaults to off.
Each reported response counts once, including a response that asks for
several files. The example uses nine turns. Either threshold can stand
alone. When both are set, the first one reached takes effect.

The targeted example sets `models.reserve_final_turn: true`. This option
requires `session_wrapup_turns` of at least two. With nine configured turns,
the reviewer is asked to answer by response eight. A read request on that
response triggers the handoff so the ninth response can give the answer.
The recorded invocation contains the effective read threshold of eight.
Without this option a read on response nine triggers the handoff instead.
Neither mode adds time or tokens.

By default, Scrutare acts on either threshold at the next read request.
The targeted example also sets `models.enforce_wrapup_seconds: true`.
After the first read request, the timer can interrupt a slow response
even when the model never asks for another file. This can discard an
answer in progress. A session with no read request can still finish
normally or hit the hard timeout. The timer applies only to discovery.

At handoff, Scrutare asks Nare to save the session with SIGTERM and
resumes it once with tools disabled. The model must answer from what it
has already seen. The original schema, model, token allowance and hard
deadline still apply. The session records the trigger as `seconds` or `turns`.
Replay checks the threshold against the recorded request and verifies
that a turn-triggered handoff followed a read request at the limit.
An invalid or missing final answer gives no usable coverage.

A timed answer always gives partial coverage. Supported findings can still
block, and an empty answer cannot approve. Check for `soft_deadline` in the
coverage note. A request may already have started when Nare receives the
signal, so token usage is a lower bound. Scrutare stops admitting more work
on that review budget, including later batches and anchor corrections. Set
[`inspection.continue_batches`](#continue-after-an-unfinished-batch) to let
later batches run.

The attempt's `deadline.json` records the elapsed time and resume command.
Replay checks the original checkpoint, final stream and saved answer,
including the cumulative usage and tool restrictions. When cited reads are
required, Scrutare checks citations against successful reads recorded before
the handoff and verifies the captured file digests.

## Capacity queueing (opt-in)

A shared proxy such as LiteLLM can refuse a request before it dispatches
anything: HTTP 429 naming `max_parallel_requests` once its deployment is full.
The model produced nothing and nothing was charged, but by default that refusal
ends the session like any other failed request. nare can wait such a refusal
out and resend the identical request, and can also limit how many requests the
review's sessions have in flight on the route. Scrutare passes this through
only when asked:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: your-model
  capacity:
    mode: adaptive        # off (default), fixed or adaptive
    wait_seconds: 1800    # most seconds one request may spend queued (see Timeout)
    refusals: 50          # most refusals one nare invocation queues
    ceiling: 8            # adaptive: most requests in flight on the route
    floor: 1              # adaptive: lowest limit a refusal can cut to
    quiet_seconds: 60     # adaptive: seconds without a refusal before the limit rises
```

| Mode | Values (all required) | nare flags |
| --- | --- | --- |
| `off` | none | none; argv and every record keep their previous bytes |
| `fixed` | `wait_seconds`, `refusals` | `--capacity-queue` with its two limits |
| `adaptive` | `fixed`'s, plus `ceiling`, `floor`, `quiet_seconds` | also `--capacity-adaptive`, its bounds and `--capacity-shared-dir` |

The block is review-wide. It applies to every rail with `provider: openai`,
default and overrides alike, and to no other rail, because only nare's openai
rail declares a capacity marker. An enabled mode with no openai rail is
refused. A rail has no capacity field of its own.

`wait_seconds` bounds one request's queue time in nare. It is also the most
waiting Scrutare credits one whole session against its timeout, so a session
whose requests together queue for longer than that can still end as `timeout`
(see Timeout below). `refusals` bounds one nare invocation: a resumed
correction turn is a new invocation and starts its own count. `wait_seconds` and `quiet_seconds` are positive numbers; `refusals`,
`ceiling` and `floor` are positive integers, and `floor` must not exceed
`ceiling`. The most each may be is 3600 seconds for `wait_seconds` and
`quiet_seconds`, 1000 for `refusals` and 64 for `ceiling`. A value the mode does
not use is refused. Scrutare does not fill in nare's own defaults: every value
an enabled mode uses must be written, so the configuration states the whole
policy. The example values are nare's defaults and have not been measured for
reviews. YAML reads an unquoted `off` as false, which is accepted as `off`.

The inspected runtime must be a contract 3 or later nare that offers the mode: its
`capacity_queue` entry and flags for `fixed`, and also its `capacity_adaptive`
entry and flags for `adaptive` (nare 2026.11.95 and 2026.11.96). It must also
list `--stream`, for the timeout rule below. Otherwise the wave is refused
before any session starts. nare's `NARE_CAPACITY_*` environment variables never
reach a session, because the session environment is an allowlist.

**What nare queues.** A refusal qualifies only when it is HTTP 429, its error
text carries the proxy's capacity marker (`max_parallel_requests`), and no
response has started. nare waits the `Retry-After` the proxy gives, or 2
seconds doubling to 60 with jitter, and resends the identical request, so a
caching backend's prefix still hits. Queueing is not a retry. Scrutare still
passes `--request-retries 0` unless a rail sets
[`request_retries`](#request-retries-opt-in), and a queued refusal spends none
of that budget. A refusal past `wait_seconds` or `refusals`, or one that does
not qualify, is handled exactly as without the queue: the retry policy judges
it, and with zero retries the session fails as an ordinary `provider` failure.

**One limit per review run.** In adaptive mode every session of one review run,
correction turns included, names the same `capacity/` directory inside the run
directory, so all concurrent persona processes on a route share one limit and
its slots. A refusal cuts the limit to half, never below `floor`; after
`quiet_seconds` without one it rises by one, never above `ceiling`. nare keeps
its slot locks and limit state there, and a process that crashes frees its
slot. Scrutare creates the directory owner-only, beside `sessions/` and
`review-inputs/` and outside every persona's read root, and refuses one that is
a link or that others can enter. Its place is never read from configuration.
It must be on a local filesystem, because nare uses `flock`; neither Scrutare
nor nare checks this. Separate review runs each have their own directory, so
concurrent runs against one proxy do not share a limit: each may hold up to
`ceiling` requests.

**Accounting.** A refused request was never dispatched: nare adds no turn, no
`cost` event and no usage for it. Scrutare counts tokens only from `cost`
events and reconciles their sum with nare's result, so a queued or refused
request never enters the token ledger, spends no budget and never counts as
failed coverage. Refusals, queue time, the last limit and slot wait are
recorded apart from token usage, turns and retries. Every session launched
with the capacity flags records `capacity` in `result.json`, zeros included:
`{"refusals", "wait_seconds", "limit", "slot_wait_seconds", "source"}`.
`source` is `result` when nare's terminal record reported the counters, or
`events` when the session ended without one (a timeout, for example) and they
were counted from the queue and limit records in its streams. `fanout.json`
adds the wave's totals under `result.capacity`.

**Checks.** nare's result line must agree with its saved session, and nothing
may shrink over a resumed correction turn. The stream must agree with both:
the number of queue records and the sum of the waits they announce equal nare's
totals, and so do the slot waits it reports. Evidence a session did not ask for
fails it as a protocol failure: any capacity record or nonzero counter on a
session that was sent no capacity flag, and any limit, limit record or slot
wait on a session that was sent the queue alone.

**Timeout.** The session timeout (`NareRuntime.timeout_seconds`, 600 seconds
from the CLI) is a liveness limit, and a session waiting on capacity is alive.
So waiting that nare reports is credited:

- Queue waits. nare writes each queue record before it waits, with the seconds
  it is about to wait, and Scrutare moves that session's deadline out by the
  same seconds. This needs a streamed session, which is why the runtime must
  list `--stream`.
- Slot waits, once they end. In adaptive mode a request that finds the limit
  full waits for a slot. nare reports that wait only after it has ended, and
  Scrutare credits it then.
- One bound. A session is credited at most `wait_seconds` in total, for both
  kinds of waiting together, so it runs for at most its timeout plus
  `wait_seconds`. A correction turn continues the same deadline and credit.
- Only records earn credit. A session that goes silent is still stopped at its
  deadline.

What is not covered: a slot wait still in progress. nare writes nothing while
a request polls for a slot, and that poll has no bound, so from outside it
cannot be told from a hang. A session whose single slot wait outlasts its
remaining time is stopped as `timeout`, with incomplete accounting and a
`capacity` record counted from its stream. Under heavy contention adaptive mode
can therefore still end a healthy session; a lower `ceiling`, a longer session
timeout or `fixed` mode avoids it. Limits outside the session are not moved
either: the App's job timeout and a CI job's own limit still apply.

With `mode: off` or no block, argv, the canonical configuration, every record
and the session's wait are what they were. [Replay](replay.md) audits the flags
and the counters of a run that used the block.

## Route preflight (opt-in)

A self-hosted route can fail before the model is ever asked: a gateway that
answers 502, a DNS timeout inside a cluster, a model the proxy no longer
serves. By default that failure is found by a review's first session, after the
review has captured its run, admitted its budget and, under the App, consumed
its job. A preflight checks the route first:

```yaml
models:
  default:
    provider: openai
    base_url: https://litellm.example/v1
    model: your-model
  preflight:
    route: true           # GET {base_url}/models must list the model
    request: false        # one tiny model request through nare
    timeout_seconds: 30   # bound for each check, at most 300 (default 30)
```

- `route` sends `GET {base_url}/models` on each distinct openai route, with the
  rail's credential in the `Authorization` header, and requires the configured
  model among the listed ids. It is not a model request: no prompt, no tokens.
  The anthropic rail is skipped with a recorded reason, because its route is
  the vendor's own API. At least one rail must be openai.
- `request` sends one tiny request through nare on each distinct rail, with the
  rail's own options (`structured_output`, `max_output_tokens`, retries,
  `effort` and the rest), tools off and a one-field schema. Because the run
  offers no tools, nare constrains every turn, so the rail's answer encoding is
  exercised. This is a model call and is billed like one. Its usage is recorded
  in the preflight report, not charged to the review budget.

The checks run before anything is claimed: before the CLI reads GitHub or
creates a run directory, before the App starts the review CLI, and before an
evaluation run creates its output directory. Redirects are refused, ambient
proxy variables are not used (nare's sessions run without them too), and the
credential never appears on argv or in a file. Under the App, a route outside
`SCRUTARE_APP_MODEL_ORIGINS` is never asked.

A failure ends the command with `status: not_started` and a typed `reason`,
and nothing is charged or posted:

| Reason | Check | Meaning |
| --- | --- | --- |
| `origin_refused` | both | The rail's origin is outside the App's allowlist |
| `credential_missing` | route | `OPENAI_API_KEY` is not set |
| `route_unreachable` | route | No answer within the bound: connection, DNS, TLS or timeout |
| `gateway_error` | route | HTTP 5xx |
| `credential_refused` | route | HTTP 401 or 403 |
| `route_refused` | route | Any other non-2xx answer, or a redirect |
| `route_invalid` | route | The answer is not an OpenAI-style model list |
| `model_missing` | route | The list does not name the configured model |
| `runtime_refused` | request | nare is absent, older than contract 3, or cannot send the rail's options |
| `request_failed` | request | nare's model request failed (`stop_reason` null) |
| `request_timeout` | request | No answer within the bound |
| `answer_invalid` | request | The model answered, but not with the schema's answer |
| `encoding_refused` | request | The backend refused the constrained request (HTTP 400 or 422 on the answer turn) |

On a nare release that advertises `provider_failure` (2026.11.108 and newer),
a failed request is classified from nare's failure record, which the check
keeps as `failure` (reason, HTTP status, transient, constrained, attempts; never
a response body): a 400 or 422 on the constrained answer turn is
`encoding_refused`, 401 or 403 `credential_refused`, a 5xx or an overloaded
provider `gateway_error`, a connection that never opened `route_unreachable`, a
timeout `request_timeout`, and anything else `request_failed`. On an older
release nare reports how the request failed only in its error text, which a
caller must not parse, so every failed request is `request_failed`.

The CLI prints the not-started document to stdout and exits 4; the evaluation
`run` command does the same. The App records every preflight result on the job
and retries a failed one with a backoff; see [the App guide](app.md#jobs).
Without the block, or with both checks off, no check runs, and argv, requests,
the canonical configuration and every record are what they were.

## Citation correction turn (opt-in)

With [evidence v2](findings.md), one citation that does not match the captured
bytes fails a reviewer's whole session (`citation_validation`), or, for a
malformed revision or content hash, `protocol`. A review can instead give such
a session one bounded chance to fix it:

```yaml
context:
  enabled: true
findings:
  evidence: v2
  citation_correction: true
```

It requires `provider: openai` on every model rail. The correction resumes a
transcript that holds the session's tool calls with no tools offered; nare's
OpenAI rail then omits the tool list, which OpenAI-compatible servers such as
vLLM accept, while Anthropic's API refuses tool blocks in a request that defines
no tools. It applies only to discovery sessions (the reviewers of the initial
wave), and only to these deterministic defects:

- `line_range_outside_capture` on a captured file with at least one line. The
  correction prompt states the file's last citeable line, which is the bound the
  unchanged validator enforces.
- A `revision` that is not 40 lowercase hexadecimal characters, or a `sha256`
  that is not 64, including an empty one or a non-hexadecimal placeholder. The
  prompt states the expected form and where `repository-context.json` records
  the value; it never states the value. (A placeholder of the right shape, such
  as 64 zeros, is well-formed and wrong, so it is not offered.)

A correction is offered only when every refusal in the answer is one of these.
A well-formed but wrong revision or hash, an uncaptured path, a reversed range,
an empty file, a schema failure or any other refusal fails the session exactly
as before. To decide this, Scrutare checks the answer once with each named
defect hypothetically satisfied, and discards that check. The session must have
finished with an answer, with some of its token budget left (nare does not start
a turn once usage reaches the limit), and not been cut off at an
[output cap](#per-request-output-token-cap-opt-in).

The correction is one more turn of the same nare session: Scrutare resumes it
(`--resume`) with no tools (`--tools none`), `--max-turns 1`, the same
`--budget-tokens` and the rail's other settings. The model keeps everything it
read. nare's budget is cumulative, so the turn counts in the session's budget,
and its usage counts in the review's shared accounting. On a
[`structured_output: json_schema`](#schema-constrained-output-opt-in) rail,
nare constrains every turn of a run with no tools, so the correction answer is
decoded under its schema. The turn gets whatever is left of the session's
timeout.

On nare 2026.10.33, reaching this turn limit can trigger one additional
tool-free summary request if the cumulative token budget still permits it.
Scrutare accounts for that request but keeps the original refusal: nare ends
with `error`/`max_turns`, so even a valid answer in the summary cannot correct it.

The answer is citation-only, like anchor correction: exactly one entry per named
citation, with its `revision`, `sha256`, `start_line` and `end_line`; the prompt
spells out that shape, because nare does not restate a schema in a resumed
session. The
corrected answer is the original findings document with those values in those
citations, and nothing else changes. It goes through the same parser, identity,
hash and line checks. Scrutare never clamps a range or fills in a value. The
session's outcome is one of:

- `corrected`: the corrected answer is valid, and the session completes with it;
- `refused`: the corrected answer is refused, and the session fails for that
  refusal (`citation_validation` or `protocol`), as an uncorrected answer would;
- `no_answer`: nare ended without a correction answer (for example its budget
  or turn limit), and the session fails with its original refusal;
- `failed`: the turn did not finish (timeout, cancellation, unreadable or
  inconsistent evidence), and the session fails as such a session does today.

With the setting off, the canonical configuration and every artifact are
byte-identical to earlier releases. With it on, `config.to_dict()` records
`findings.citation_correction: true`, and every discovery session's
`result.json` records `{"offered": bool, "defects": N, "outcome": ...,
"exit_code": ...}` (`outcome` and the correction run's `exit_code` are `null`
when nothing was offered, and `exit_code` also when the run did not finish).
For a corrected session, the session's own `nare_status`, `stop_reason`,
`exit_code` and cumulative `usage` are those of the correction run; for a
refused or unanswered one they are `null`, as for any refused answer today.
The `structured_output` and `max_output_tokens` records count the first run's
stream only; the correction's constrained turn and any cut-off are in
`correction.stdout.jsonl`. An offered session's attempt
directory also keeps `citation-correction.json` (the original refusal, the named
defects, the exact prompt and its SHA-256, and the argv), the correction schema,
and the turn's `correction.stdout.jsonl`, `correction.stderr.txt` and
`correction-session.json`; nare's original `session.json` and `stdout.jsonl` are
left as they were. [Replay](replay.md) recomputes these records from the
retained streams and inputs. The evaluator
passes the setting to every evidence-v2 arm.

## Citation check in the session (opt-in)

By default Scrutare validates a reviewer's citations after the session ends,
and a refused citation fails the session (or, with the
[citation correction](#citation-correction-turn-opt-in), costs a second nare
process that resumes the session for one tool-free turn). A review can instead
run the same validator inside the session:

```yaml
context:
  enabled: true
findings:
  evidence: v2
  citation_check: session
  max_corrections: 2   # optional, 1 to 3; 2 by default with session
  cited_reads: false   # optional
```

nare (2026.11.102 and newer) then runs Scrutare's validator as its check
command on every final answer that passes the findings schema. A refused answer
goes back to the model as an in-session correction, with the transcript still
cached and the read tool still offered (nare 2026.11.109 restores the session's
tools after such a correction), so the model can read the file again and fix the
citation in the next turn of the same process. It works on any provider rail.
It applies to discovery sessions only (the reviewers of the initial wave);
evidence assessors and focused discussion keep post-session validation.

**What it checks.** Exactly what post-session validation checks: the findings
parser and each citation's side, revision, logical path, `sha256` and
`end_line` against the capture manifest. It accepts an answer exactly when the
post-session validator would, and post-session validation still runs on every
accepted answer. When it refuses, it names every refused finding and citation,
each with a location and fixed guidance, for example
`findings[0].evidence.citations[0].end_line: line_range_outside_capture: the
cited file's last line is 1, got end_line 2`, followed by the artifact to read.
Its messages never repeat model text. The checker runs as
`<scrutare python> -I -B -m scrutare.findings.citation_check --digest D ROOT`:
Scrutare's own interpreter, isolated from `PYTHON*` variables and the current
directory, writing no bytecode, with no provider credentials (nare withholds
them) and reading only the read root. `D` is the SHA-256 of the `scrutare`
package's Python sources; the checker refuses to give a verdict if the package
it imported differs. nare is given `--check-timeout 30` explicitly.

**The correction budget.** `max_corrections` is nare's `--max-corrections` for
these sessions, and nare shares it between schema, read and check corrections.
Every other session keeps the pinned 1. The default of 2 keeps the schema
correction a session always had and adds one for citations; 1 lets a citation
correction spend the schema one. nare makes a correction free when the answer
has fewer distinct errors than every earlier failing answer, so with 2 or more a
model that keeps improving may be corrected more often than the budget says.
Every correction is one more model turn inside the session's `--budget-tokens`
and `--max-turns`, so a higher budget costs tokens and time. 3 is the cap until
a screen shows more helps.

**When the budget runs out.** nare ends the session with `schema_violation`.
When the last refusal was the checker's, the session fails exactly as the
post-session validator fails the same answer: `citation_validation` with the
first refused citation's reason (and `citation-validation.json`), or `protocol`
for a refusal that is not a citation's. A check command that cannot give a
verdict (an unreadable capture, a changed package) fails the session as
`protocol`.

**Cited reads.** `cited_reads: true` also holds an answer until each cited
file has been read with `read`: Scrutare passes
`--require-cited-reads /findings/*/evidence/citations/*/path` and
`--cited-read-map` with the attempt's own `cited-read-map.json`, which maps each
captured logical path to the artifacts that capture it. nare's correction names
the artifacts to read. The map does not know sides, so reading either side's
capture satisfies a citation; the check binds the side. This is a rule
post-session validation does not have (a citation copied from
`repository-context.json` without opening the file is accepted today), so it is
separate. A session that spends its budget on it fails as `protocol`.

**Together with the correction turns.** `citation_check: session` is refused
together with `citation_correction` or `protocol_correction`: the check covers
what either turn corrects, inside the session, and a session that spends its
budget ends without an answer for a resumed turn to correct.

**Records.** With the setting unset, the configuration record, argv, requests
and artifacts are unchanged. With it, `config.to_dict()` records the chosen
fields, and each discovery session's `invocation.json` records
`citation_check`: the checker `argv`, `checker_sha256`,
`check_timeout_seconds`, `max_corrections`, and with cited reads the pointer and
`cited_read_map_sha256`. Its `result.json` records
`citation_check: {"outcome", "corrections", "refusal"}`: `outcome` is
`passed`, `corrected`, `refused`, `reads_required`, `no_verdict`, or `null`
when no answer reached the check; `corrections` lists each correction nare made
(`kind` `domain` for the check, `schema` or `reads`, `charged`, and for a check
correction the checker's error codes); `refusal` holds the codes of a spent
budget's last refusal. [Replay](replay.md) recomputes these from the retained
stream, manifest and configuration.

It is unmeasured: the default stays `post_session` until a screen on the
self-hosted rail compares citation refusals, corrections, tokens and time with
and without it (see the [plan](plans/2026-11-20-session-citation-check.md)).

## Review timing

Every review records how long it took, hosted or self-hosted, with no setting.
Each launched session writes `timing.json` beside its `result.json`, and each
review run writes one `timing.json` at its root after its verdict and before
anything is posted. They are measurements, so they never feed a verdict, and
replay checks them for form and consistency rather than equality with a rerun
(see [replay](replay.md)).

A session's record:

| Field | Meaning |
| --- | --- |
| `provider`, `model` | The rail its invocation recorded |
| `invocations` | 1, or 2 with a resumed correction turn |
| `wall_seconds` | Scrutare's monotonic clock from launch to the session's last record, both turns included |
| `tokens`, `output_tokens` | The session's `usage.total` and `usage.output` |
| `retries`, `retry_wait_seconds` | Resent requests and the waits nare announced before them (`detail.retry.wait`) |
| `capacity_wait_seconds`, `capacity_slot_wait_seconds` | The session's recorded [capacity](#capacity-queueing-opt-in) waits, 0 without the block |
| `requests` | nare's [request timing](https://github.com/ViviDynamics/nare/blob/2026.12.23/docs/contract.md#request-timing) summed over the session's invocations, or `null` when no result line carried it |
| `first_token_seconds` | Mean time to first token: `requests.first_token_seconds` over `requests.first_tokens`, `null` with none |
| `decode_tokens_per_second` | `requests.generation_output_tokens` over `requests.generation_seconds`, `null` when that is zero or `null` |

`requests` has nare's fields: `requests` (model requests that answered),
`timed`, `headers_seconds`, `total_seconds`, `first_tokens`,
`first_token_seconds`, `generation_seconds` and `generation_output_tokens`.
nare reports them per invocation on each `result` line, so a session with a
resumed correction turn adds its two lines. A seconds sum is `null` when no
request measured it. nare's clock covers the HTTP request alone, so retry
backoff, capacity waits and failed attempts are not in it; they are the
session's other fields.

The review's record has `wall_seconds` from the start of the review (capture
included) to its verdict, the session totals (`sessions`,
`session_wall_seconds`, `longest_session_seconds`, `tokens`, `output_tokens`,
`retries` and the three wait sums), `requests` (the sum of the sessions'
blocks, `null` when none had one), the same two derived values from that sum,
and `rails`, the sessions, session seconds and tokens per provider and model.
The CLI's result document carries it as `timing`, so the App's job record has
it too.

What nare can measure depends on the rail. A streamed request (every openai
rail session on a runtime that advertises `--stream`) has a first token and a
generation window. An unstreamed one has neither, so its session's two derived
values are `null`; nare's scripted `--replay` transport reports zeros, which
give a first token of 0 and no decode rate. Records are `schema_version: 2`.
Runs written before this (version 1) have no `requests` block and both values
`null`, and still validate and replay as they did. Scrutare reads the field
from the stream rather than gating on a release, and sends nothing new for it.

The posted summary carries one compact line from the review's record, just
above the run marker:

```text
Review wall time: 4 min 5 s, 5 sessions (12 min 40 s summed, 10 requests), 45210 tokens (1200 output)
```

The wall time is the review record's `wall_seconds`. Sessions run in parallel,
so it is usually shorter than `session_wall_seconds`, the summed session time
in parentheses. The request count is `requests.requests` and is left out when
no request was reported.

When every request was timed and streamed, the line ends with an end to end
rate, to one decimal: `requests.generation_output_tokens` over
`requests.total_seconds`, the average output rate of one request over its
whole duration:

```text
Review wall time: 4 min 5 s, 5 sessions (12 min 40 s summed, 10 requests), 45210 tokens (1200 output), 17.3 output tokens per second per request
```

The record's `decode_tokens_per_second` is not shown: it divides by the time
after the first visible token, which for a buffered response is close to zero
and gives rates in the thousands. Time to first token is not shown either:
nare reports only its sum over all requests, so short tool-call turns dilute the
review turns, and for a buffered response it equals the headers time. Both stay
in the records as measured.

`github.timing_footer: false` leaves it out, and the summary is then byte for
byte what it was before this line existed. A run with no review record (an
older run, or a direct poster call) has no line either. The setting is recorded
in `config.json` only when it is `false`.

## Category partition

The fixed vocabulary is `correctness`, `security`, `regression`, `style`,
`consistency`, and `docs`. Both verdict lists together must contain each
category exactly once, with no overlap, duplicate, missing, or unknown
category. Categories can be reclassified, for example:

```yaml
verdict:
  blocking_categories: [security, docs]
  advisory_categories: [correctness, regression, style, consistency]
```

Configured advisory categories never block. Personas cannot invent new
categories. Either list may be empty if the other covers the complete
vocabulary. When only one list is supplied, the other keeps its default and
the combined partition must still be valid.

By default `docs`, `style` and `consistency` are advisory: a review whose only
findings are in those categories is approved, and the findings are still posted
as comments. To make documentation findings block, move `docs` into
`blocking_categories`:

```yaml
verdict:
  blocking_categories: [correctness, security, regression, docs]
  advisory_categories: [style, consistency]
```

The partition only works if a finding's category matches what is wrong, and the
model picks the category. Every initial review prompt therefore defines each
category in code, whatever the persona's own wording: `correctness` for code that
behaves incorrectly, `security` for an exploitable weakness, `regression` for
behavior that worked before the change and now breaks, `docs` for documentation,
comments, runbooks, examples or messages that are wrong or incomplete while the
code behaves as intended, `consistency` for divergence from established
conventions, and `style` for presentation only. A missing step in a runbook is
`docs`, so it does not block under the default partition.

Severity is not part of the findings schema, and v2 evidence `preconditions`
does not change blocking: nearly every real defect has a triggering state, so
treating any listed precondition as conditional would make most findings
advisory.

### Evidence at the reported line

With `verdict.require_anchor_evidence: true`, a model finding in a blocking
category needs a validated v2 citation covering its own file, side and line in
at most 20 lines. The trigger, expected result, observed result and impact must
be present. Scrutare rejects common placeholders and identical expected and
observed results. A merged group can block only for categories with a qualifying
source. Deterministic file checks keep their category policy.

If a potential blocker lacks that evidence and no supported blocker remains,
the review escalates for a person under `insufficient_evidence`. An existing
incomplete review or other escalation keeps its own reason. With blocking-only
inline comments, the unsupported claim stays in the advisory summary. The checks
establish where the model looked and what it asserted. A person still needs to
verify the reasoning. Use the [focused example](../examples/self-hosted-focused.yaml)
to also require actual reads of cited files.

### Failure paths

With `verdict.require_failure_path: true`, discovery requests a `failure_path`
array in each v2 evidence record. The trigger should include an example call
or literal input such as `average([])`. Each step names a citation by its
one-based index, quotes an entire source line in `statement` and explains
what happens to that input in `effect`.

For a model finding to block, at least two distinct steps must match.
Each quoted line must occur exactly once in its cited range of at most 20
lines, ignoring leading and trailing whitespace. One step must match the
reported file, side and line. Repeated locations, repeated effects and
placeholder effects fail the check. A weak path follows the same
`insufficient_evidence` policy as a missing anchor citation. Invalid
protocol messages and invalid citations retain their existing error handling.

Scrutare derives `matched_line` from the captured bytes and checks it again
during replay. Comments show the locations and claimed effects. These
are mechanical checks. They do not execute code or verify reachability,
intent or causality. Review the path before acting on it.

**Statement quotes.** Set `verdict.require_statement_quotes: true` to
require a source statement for every step. For example, a claim about a
failing call should quote that call. A bare `try:`, `} else {` or
`catch (err) {` cannot support it. Scrutare also rejects common standalone
comment forms such as `# note` and `// note`. This is a text filter.
It does not parse every language or decide whether the quoted statement
caused the effect. A failed check is eligible for reference repair if enabled.

**Repair time limit.** Set `findings.trace_correction_timeout_seconds: 90` to
allow up to 90 seconds for the tool-free trace repair, including any wait for
capacity during that turn. The session deadline still applies. If the shorter
repair limit expires, Scrutare keeps the original checked findings, marks
coverage partial and records `timed_out` in `trace_correction.outcome`. The
reported tokens are a lower bound. Incomplete accounting prevents admission
of more work on the same ledger. This limit leaves discovery and the reserved
final answer unchanged.

**Optional repair.** Set `findings.trace_correction: true` with
`verdict.require_failure_path: true`, v2 evidence, `citation_check: session`,
`cited_reads: true` and `provider: openai` on every rail. After a complete
discovery answer passes the citation check, Scrutare can offer one more
turn if budget remains. The offer covers all eligible blocking claims in
that answer. A missing example or vague effect still needs human review.

The reviewer has no tools during this turn. The claim, trigger and effects
stay fixed. Scrutare checks every affected path again. All repairs must
pass together.

With `require_statement_quotes`, each step quotes one physical source line.
When a quote misses its range, Scrutare looks for a unique match in the
same captured file and revision. It checks single lines and adjacent pairs
joined by a space, ignoring outer whitespace. For a repeated single line,
Scrutare can offer the one changed occurrence in the original patch hunk
if a narrow citation covers the comment on the same side and the match
is within 19 lines. A match in another hunk cannot break a tie.

If every step needing repair has verified options and the path can still
cover the original comment location, the reviewer returns
only line numbers keyed by step ID. For example, `{"lines":{"f1s2":85}}`
selects line 85 for the second step of the first finding. Zero declines
the whole repair. Scrutare copies the selected text from the original
captured revision. The reviewer cannot supply replacement text or change
citations in this mode. A matching line verifies the quote. The reviewer
still has to judge whether the operation supports the claimed effect.

Otherwise, the reviewer can still supply exact quotes and
line numbers from previously cited files and sides. Joined quotes fail
validation. Replay checks the original repair format against the captured
inputs, including reviews saved before line selection was available.

An empty or invalid repair keeps the original claims under the
`insufficient_evidence` policy. A malformed answer can also incur a Nare
summary at the turn limit. Scrutare counts that usage and ignores the
summary as evidence. Check `trace_correction` in the attempt's `result.json`
for the offer and outcome. Replay verifies both answers.

**Local matching.** With `findings.match_trace_lines: true`, Scrutare first
tries to locate each misplaced quote in its original captured file, on the
same side and revision. The whole line must occur exactly once in that
file, ignoring outer whitespace. The original references remain available.
Scrutare appends narrow references to the matches and rechecks the complete
path. It keeps a supported anchor. Otherwise it can follow a single
displaced quote whose original citation covered the reported line.

With statement quotes required, a move must be within 19 lines of the
original location. If no displaced quote supplies the anchor, Scrutare
can use the sole quoted statement in the patch on that file and side.
The original location must have a checked, narrow citation, and the new
quote must be unique in that revision of the file. Ambiguous alternatives
stay unresolved. These checks apply to completed and timed answers.

The option requires `findings.trace_correction`. Unmatched or ambiguous
claims keep the usual repair and escalation policy. A timed answer can
use local matching after the read checks but receives no extra model call.
Replay repeats the line matching. A match establishes the source location
only. It cannot supply missing inputs, establish causality or restore
incomplete coverage.

**Deleted lines.** Enable `findings.match_deleted_lines` to recover a comment
that names a removed statement but uses the new side of the diff. Scrutare
changes only `RIGHT` to `LEFT`, keeping the file and line number. It does
so only if the original location is outside the patch, the entire failure
path already checks out on the corrected side, and a validated base citation
quotes the exact deletion. The line must occur once in both the base file
and the patch, ignoring outer whitespace. Context lines appear on both
sides and cannot qualify. The original model response stays intact.
This works on the reserved final turn without another model request.

**Deleted blocks.** A reviewer can cite a removed function, quote operations
past the end of that citation and leave the comment on a new line. With
`findings.match_deleted_blocks`, Scrutare can move the comment from `RIGHT`
to `LEFT` even if the original line exists in the patch. The only citation
must be a verified base range of at most 20 lines in that file. Exactly
one quoted operation must already match within it. That operation becomes
the comment location. Every step must quote a different line unique in
both the file and patch, within the same uninterrupted deletion and less
than 20 lines from the range. The quoted lines may span at most 40 lines.
Scrutare keeps the original citation and adds single-line references for
the remaining quotes, then rechecks the entire path. This verifies the
locations. A reviewer still needs to evaluate the claimed effects.

**Corrected lines.** Enable `findings.match_corrected_lines` when a reviewer
can quote an operation correctly but miscount the line or place the comment
on a different branch. After the ordinary correction fails, Scrutare checks
the returned references and the comment together. Each quoted statement
must occur once in the same captured file, revision and side, ignoring
outer whitespace. The original read records must cover the whole line,
including its bytes. Missing read evidence disables this fallback.

The quote can move at most 19 lines from the returned number. If the
comment also needs to move, exactly one quoted change must be within
19 lines on the original file and side in the same diff hunk. For an
off-patch comment, `match_off_patch_lines` must also be enabled and
the original citation covering the comment must overlap only that hunk.
Scrutare keeps the claim, effects and original citations. An incomplete
repair or an ambiguous match leaves the original finding for review.
Replay repeats these checks without another model call. Verifying a line
does not establish that the reviewer's example works.

**Blank lines.** With `findings.match_blank_lines`, a reference repair
can leave the comment on a blank line. Scrutare checks that line against
the patch and a narrow citation in the captured file. If exactly one
adjacent line on the same file and side quotes a step in the corrected
failure path, Scrutare can move the comment there. The quote must be
unique in the file and the full path must pass validation at the new
line. The claim, effects and original citations stay intact. Replay
repeats the check without calling the model.

**Outside the patch.** With `findings.match_off_patch_lines`, Scrutare
can move a potential blocker into the patch before asking the model
to correct it. The original line must fall in a validated citation of
at most 20 lines. A step using such a citation must identify a single
quoted operation on the same file and side, within 19 lines of the
original location. Its text must be unique in the captured file and
match the patch at the same line. The complete failure path must then
pass the strict evidence checks. This also works on a reserved answer.

With `findings.match_reanchored_lines`, the panel suggests changed lines
within 19 lines of the original comment where the complete failure path
would pass. Suggestions stay on the same file and side. The reviewer
can decline. The panel checks the original quotes again after accepting
a corrected location. Each missing quote
must match a unique full line in its previously cited file and revision.
The entire failure path must pass at the new location. This local check
uses no model turns and cannot move the comment again. Replay applies
the same check only when the recorded configuration enabled it.

If a correction still leaves a comment outside the patch, the panel
records it in `panel.json` and omits it from inline comments. Enable
`verdict.escalate_dropped_blockers` to prevent approval when any such
claim belongs to a blocking category. An otherwise approved review
escalates with `insufficient_evidence`. A supported blocker still requests
changes. The verdict includes `dropped_blockers` when the count is positive.
Replay reconstructs that count from the captured review and corrections.

## Programmatic loading and normalization

`parse_config(data: bytes | str)` validates bytes or text, and
`load_config(path: Path)` reads and validates a file. Both return frozen
`ReviewConfig` dataclasses with typed nested settings and tuple collections.
Inline definitions become reusable `PersonaDefinition` objects. File read
failures also raise `ConfigError`.

`config.models.for_persona(name)` resolves the persona's override or the
default rail. `config.to_dict()` returns a fresh dictionary in the approved
YAML shape, including every effective default and fully resolved override
rails. It retains inline definition text and list order for personas,
reviewers, and globs. Verdict lists normalize to the fixed vocabulary order
above; override keys normalize by name. Serializing the dictionary with
`yaml.safe_dump` and passing it to `parse_config` produces equal settings.

For exhausted runs, [`post_escalation`](escalation.md) validates
`github.human_reviewers` as plain human GitHub login syntax before network
access. Case-insensitive duplicates keep their first spelling and order.
Team paths, `@` prefixes and literal `[bot]` suffixes are unsupported. Empty
targets still publish the escalation COMMENT and skip the request stage.
No additional escalation or retry settings are required.

## Focused file batches

Set `inspection.batch_lines` for a panel with one reviewer, routing off and
independent assessment off. Scrutare counts additions plus deletions after
file filtering. It packs whole files in diff order, raising the target when
necessary to fit at most four tasks. One oversized file stays whole. Binary
and mode changes stay in the review. Small changes use the ordinary diff.

Each task gets a fresh session with its own patch and list of paths. All tasks
share the captured source context so the reviewer can check callers and tests.
This is a focus aid, not an access boundary. Findings outside the assigned
files invalidate the task. The original file filters and global anchor checks
still apply. The panel keeps verified findings from completed tasks. Each
unfinished task records its selected paths in `incomplete_coverage.personas[].files`.
The preview lists files needing manual review. Very long lists are shortened
in the comment, with the complete list available in `verdict.json`.

If the first task times out and token usage is uncertain, later tasks stay
unstarted. With no usable answer, Scrutare escalates for human review and
keeps any independent checks. A partial panel never approves a change.
An outage alone can still fail the review without producing a verdict.

The reviewer runs tasks in sequence. Each gets an equal share of remaining
reviewer tokens and session time, then returns any unused share to the later
tasks. Uncertain accounting stops further admissions. Any anchor correction
uses time left in that same window. Capture, process overhead and configured
capacity wait credits can add wall time. Turn-level token overshoot still applies.
The saved input hashes include every batch file. The first task uses attempt
1, any anchor correction uses attempt 2, and additional tasks start at attempt 3.

### Continue after an unfinished batch

Set `inspection.continue_batches: true` to review the remaining batches after
one stops with uncertain token usage. This applies to a hard timeout, a soft
deadline, a citation repair that ran out of time and a failed provider request.
Damaged or refused evidence still ends the review.

Scrutare charges the stopped batch its whole token allowance, whatever it
reported, before it admits the next one. The review ceiling holds under the
same turn-level overshoot as before. The `ledger` in `panel.json` lists each
charge in `charged_in_full`. Reported usage remains a lower bound and
`accounting_complete` stays false. Anchor corrections stay unavailable.

The verdict still names every unfinished batch with its files and never
approves. If the provider fails every batch there is no verdict, as before.

### Allow enough time for each batch

`models.session_timeout_seconds` covers all of the batches together. With four
batches a 1200 second window gives the first one 300 seconds. A model that
always reasons before it answers can spend that on two or three turns. Multiply
the time one batch needs by the number of batches, up to four. Reserve enough
time after `session_wrapup_seconds` for one full reply at the output cap. A
model that writes 30 tokens per second takes about 275 seconds to reach 8,192
tokens. Allow more when other work shares the server.

## Compact source index

Set `inspection.compact_context: true` with `context.enabled: true` to start
discovery with the patch and `sources.jsonl`. The first line gives the base
and head revisions. Each subsequent line identifies a file on one side,
its capture status and, when available, the artifact name, SHA-256 and
line count. A rename retains the link to the changed path.

Each batch gets its own index of assigned and related files. The full index
remains available to check other selected files. Reviewers are prompted to
read short ranges around relevant changes and check counterexamples. This is
guidance for managing input size. The full capture, read permissions, diff
anchors and citation checks stay the same. Scrutare validates the indexes
against the captured manifest when preparing or replaying the inputs.

With `inspection.short_paths: true`, the first read is `review.txt` or
`batch-N-review.txt` for an assigned batch. Each contains the index, a
blank line and the corresponding patch. Captured sources have short names
such as `f001.txt` that are stable within the capture. The prompt asks the
reviewer to copy these names exactly and check the index after a failed read.
This guidance cannot prevent repeated mistakes. Citations still use the
repository path, side and line numbers.

## Targeted review

Enable `inspection.targeted: true` for a narrow correctness pass. This requires
`strategy: panel`, `context.enabled: true` and `github.post_mode: comment`.
Use [the example](../examples/self-hosted-targeted.yaml) with `review --no-post`
to keep the preview private. A clean result covers only the paths examined.

The example also enables [tests and API contracts](repository-context.md#tests-and-api-contracts)
and [failure paths](#failure-paths). Both settings are independent of targeted
mode. Existing configurations retain their original capture and verdict rules.

Scrutare chooses questions from the selected files in each task. For shell
scripts and GitHub workflows the reviewer traces a failed command to the
step result. For JavaScript it traces displayed text through a rendering
helper. Tasks containing neither ask about a missing value or failed operation.
The model receives the captured evidence and questions. It cannot read the
deterministic results from its input directory.

Set `inspection.compare_behavior: true` to try an experimental comparison.
The targeted example leaves this off by default. The reviewer
selects a concrete boundary input or a single failing operation and follows
the same scenario through the base and head revisions. It checks what a
caller observes, including required side effects, and whether the change
was intentional. For a deletion, the reviewer may cite the removed line
on the base side and trace the changed behavior through the head. This
replaces the generic missing-value question. Shell
and rendering questions still apply to the corresponding files.

With short paths the prompt lists up to eight matching base and head
artifact pairs in the current batch. The index still lists the other
captured files. A rename pairs the old and new paths. If a revision is
missing, the reviewer needs evidence from a captured caller or contract
to establish the expected behavior. The comparison guides discovery.
It adds no extra review session and leaves the evidence checks unchanged.

Two independent pattern checks use captured head source and anchor only
on selected additions.

* **Ignored exit status.** Look for `set +e` and a standalone verification
  script that redirects output to a file variable. If the step later reads
  that file without checking for failure, empty output can mask a failed
  verification. The check covers simple `.sh` and `.bash` scripts and
  literal `run: |` blocks in GitHub workflows.
* **Double escaping.** Look for an escaped first argument passed directly
  or via an adjacent constant into an imported renderer that interpolates
  it through the same HTML escape helper. This covers simple named imports
  in `.js` and `.mjs`. The check needs both caller and renderer.

To check imported renderers, the capture can include up to eight sibling
JavaScript modules named in added import lines. Only the head revision is
requested. Context filters, sensitive path exclusions and capture limits
still apply. There is no recursive import search.

An optional third check compares both revisions. Set
`inspection.generated_shell_checks: true` to flag a Python generator that
replaces a Bash `ERR` trap with a conditional subshell. A compound command
such as `false; true` can then report success despite the first failure.
The check looks for a Bash shebang and `set +e` in a list, then matches the
function, list and command names across revisions. It needs captured Python
files at the same path with at most 262,144 characters per revision and an
added line starting the condition. Scrutare parses the source without
running the generator or its shell commands.

These patterns can miss other syntax and cannot prove runtime behavior.
Verify each claim against the cited code. The summary lists these findings
under **Code check**. They use `check:code` and the `correctness` category,
so they can change the local verdict. GitHub delivery stays comment-only.
The separate `findings.artifacts` setting controls file warnings. Replay
recomputes both kinds from saved inputs and checks `artifact-check.json`.

## Opt-in inspection procedures

The default procedure profile is `baseline`; it retains the existing prompts
and four-persona roster. The profile is omitted from canonical configuration
when baseline is selected, preserving older captured configurations.

```yaml
models:
  default:
    model: your-model
inspection:
  procedures: v1
personas: [senior-dev, junior-dev, security, devops, testing-verification]
```

`inspection.procedures` accepts exactly `baseline` or `v1`. The versioned profile
resolves named built-ins to explicit inspection procedures. Inline definitions,
including overrides of built-in names, retain their exact supplied text.
`testing-verification` is an optional built-in available in either profile;
omitting `personas` still selects the original four reviewers. Selecting it
uses the same shared review budget and category/verdict policy as other reviewers.

Structured evidence is opt-in:

```yaml
context:
  enabled: true
findings:
  evidence: v2
```

`findings.evidence` accepts `legacy` (default) or `v2`; v2 requires context to be
enabled. Default/explicit legacy is omitted from canonical configuration
snapshots, preserving the established baseline. See [findings](findings.md) for
the citation contract and its mechanical-versus-semantic validity boundary.

Independent semantic assessment is separately opt-in and requires v2:

```yaml
context:
  enabled: true
findings:
  evidence: v2
  assessment:
    enabled: true
    tokens: 2000
```

`tokens` is a positive explicit assessor allocation (default 2000) below
`budgets.review_max_tokens`. The same review ledger reserves it before discovery,
then fairly divides remaining tokens among discovery/debate participants, subject
to `per_persona_tokens`. The assessor uses the default model rail in a separate,
fresh read-only nare session; its quota does not inherit a discovery persona's
model override. Assessment alone uses one assessor batch with the same runtime turn and
timeout limits. After-turn token overshoot remains observable, and can prevent
assessment admission; it never creates a second ledger or extra token ceiling.

Focused evidence discussion is a further opt-in for assessed v2 debate reviews:
`findings.discussion.enabled: true` requires `strategy: debate` and enabled
independent assessment. It uses `rounds.max` and the existing shared quotas;
reassessments spend the remaining original assessor reservation. See
[focused debate](debate.md#focused-evidence-discussion-opt-in).

### Phase allowances and overrun fallback (opt-in, unmeasured)

By default an assessor or discussion session that ends past its grant voids the
whole review: no verdict, even when discovery and assessment had completed. Two
opt-in settings change that; both are omitted from canonical configuration at
their defaults, so existing configurations produce the same artifacts.

```yaml
findings:
  evidence: v2
  assessment:
    enabled: true
    tokens: 30000
    overrun: fallback        # default: void
  discussion:
    enabled: true
    tokens: 20000            # default: unset, reuse discovery and assessor grants
    overrun: fallback        # default: void
```

- `findings.discussion.tokens` is a separate discussion allowance. Like the
  assessor reservation, the ledger carves it out of `budgets.review_max_tokens`
  before discovery is split, so discovery cannot spend it. Every discussion-round
  session draws on it alone: concurrent reviewer positions split what remains
  evenly, and a reassessment takes what is left after them. The assessor
  reservation then covers only the initial assessment. Assessor and discussion
  allowances together must leave discovery capacity.
- `overrun: fallback` answers a measured overrun with the last complete stage. An
  assessor overrun keeps the anchor-validated findings unassessed; a discussion
  overrun (a position or a reassessment) keeps the assessment from before that
  round. Only an admitted session that stopped for its budget with complete
  accounting qualifies, and every other session in that step must have completed.
  A failed, malformed or refused session, or incomplete or unknown accounting,
  still voids the review.
- A fallback is recorded as degraded and is never an approval. Status is
  `partial`; `verdict.json`, `panel.json` or `debate.json` carry a `degraded`
  record naming the phase, round, allowance, grant, actual usage, overrun and
  fallback stage. Blocking findings still request changes, unresolved potentially
  blocking claims still escalate under `unresolved_semantic_assessment`, and
  otherwise the verdict escalates under `phase_overrun_fallback`. Replay rebuilds
  the fallback from the retained outcomes without running a model.
- With any of these settings, one participant's overshoot past its own grant no
  longer shrinks a later reserved grant: each grant is bounded by its own share of
  the ceiling, not by what others overspent. Every grant still fits the ceiling's
  partition, but total actual usage can exceed `review_max_tokens` by overshoot
  already incurred, as after-turn enforcement always allowed.
- Discussion grants are shared by every round. Positions take an even share of
  what remains and a reassessment takes the rest, so a reassessment or a later
  round can find nothing left and is refused admission. With
  `findings.discussion.overrun: fallback` and complete accounting, that refusal also
  falls back to the assessment before the refused round; the round is recorded with
  `admission: refused` and a degraded record with zero grant and usage. Replay
  checks the refusal against the recorded allowance usage, or, when grants are
  reused, against the reviewers' and assessor's spent allocations. Without the
  fallback policy the review is void, as before.
- `result.json` and the CLI envelope carry the same `degraded` record. The reusable
  Action accepts an escalation under `phase_overrun_fallback` only with that record,
  and accepts escalations under `unresolved_semantic_assessment`.
- Under the fallback policy an overrun assessor's or reassessor's output is never
  kept: its assessment file records no assessments.
- `findings.assessment.overrun: fallback` requires `strategy: panel` or `debate`.
  Iterative reviews re-derive verdicts from assessment state kept across pushes,
  so the setting is refused there.

Neither setting has been measured; evaluation comparison sets do not enable them.

## Replies on review threads (opt-in)

`replies.enabled: true` lets a reply on one of Scrutare's inline threads contest
that finding and be answered in the thread. It is accepted only with
`strategy: iterative`; any other strategy fails with
`replies.enabled: requires strategy iterative`. The repository must name
`strategy: iterative` itself: an App operator's `iterative` default does not
make such a file valid, so no repository is opted into reply-triggered reviews
by the operator ([App default strategy](app.md#default-strategy)). `replies.trust` selects who may
trigger a reassessment. The default section is omitted from canonical
configuration, so existing captured configurations and iterative histories are
unchanged. See [iterative review](iterative-review.md#replies-on-scrutare-threads-opt-in).


## Holds for drafts and required checks (opt-in)

Agent workflows push to drafts and to failing heads again and again, and each
review of them is spent on code that is about to change. Two settings hold such
a head without a review. Both are off by default, and the canonical
configuration records them only when set, so existing configurations, captured
runs and iterative histories are unchanged.

```yaml
github:
  review_drafts: false          # a draft gets no review until it is marked ready
  require_checks: [test, lint]  # App only: these check runs must pass first
  checks_timeout_seconds: 3600  # App only: the longest wait on a pending or missing check
```

**`review_drafts: false`.** A draft pull request is held, everywhere Scrutare
runs:

- The CLI reads the pull request before the route preflight and before any
  capture. A draft exits 5 with a `status: held` document and starts, claims,
  spends and posts nothing ([CLI exits](cli.md#output-and-exits)).
- The Action succeeds with the `held` output set to `draft` and no verdict
  ([Action contract](pipeline.md#contract)). Its workflow must list
  `ready_for_review` among the `pull_request` (or `pull_request_target`) types,
  which GitHub does not include by default, or a draft marked ready waits for
  its next push.
- The App records the job as `held` with reason `draft`. The `ready_for_review`
  event admits that head again and it is reviewed then ([App jobs](app.md#holds)).

`--replies-only` runs are never held: they reassess a head already reviewed.

**`require_checks`.** Names check runs (a workflow job's name, or a check an
app reports) that must all pass before the **App** reviews a head. A run passes
when it completed with `success`, `neutral` or `skipped`, as GitHub's required
status checks do; any other conclusion fails it. When several latest runs share
a name, every one must pass. A head whose named check failed is held and never
reviewed; re-running the check and passing it is a new result, which the next
completed check suite brings to the App. A head whose named check is still
running, or has not reported at all, is held and read again every five minutes,
and when `checks_timeout_seconds` have passed since it was first held it is held
as `checks_timed_out` instead of waiting further. Commit statuses (the older
status API) are not check runs and are not read. The App needs extra
permissions for this; see [App holds](app.md#holds).

The CLI and the Action ignore `require_checks` and `checks_timeout_seconds`: the
CLI has no queue to hold a head in, and a workflow orders its own jobs with
`needs:`.

## Push bursts (opt-in)

Agents often push several commits within a minute or two. The App already
keeps one queued push per pull request; two settings, read by the App only,
keep a burst from costing more than one review. Both are off by default and the
canonical configuration records them only when set.

```yaml
github:
  quiet_seconds: 90        # start a review only after 90 seconds without a newer push
  stop_superseded: true    # stop a running review when a newer push arrives
```

**`quiet_seconds`.** The worker starts a push's review only once that many
seconds have passed since the push was admitted. A push during the wait
supersedes the waiting job, and the new job waits its own full period, so a
burst of pushes inside the period produces one review, of the last head. A
performer API request and a reply are never delayed.

**`stop_superseded`.** While a push's review runs, the worker checks every two
seconds for a newer push of the same pull request. When one is queued and the
review has not begun posting, the worker stops it: it writes the job's stop
file, which the CLI is given in `SCRUTARE_STOP_FILE`, and interrupts the CLI as
it would at the job deadline. The CLI stops its sessions, keeps its run as an
interrupted run, posts nothing and exits 3 (superseded); on Python 3.10 the
interruption can reach the CLI outside the review and exit 130 instead, which
the worker treats the same when nothing was sent. The job is recorded
`superseded`, naming the newer job, with `delivery: not_sent` and the run's
[`timing`](#review-timing), which carries the tokens the stopped sessions
spent; each session's own record keeps its usage, as an interrupted session's
does. The newer head is then reviewed. A review that began posting is never
stopped: it finishes, and the newer head is reviewed after it. If an
interruption lands just as a POST starts, the CLI reports an interruption
(130) and the job is `interrupted`, with `delivery` read from the journal as
always. A stop never counts against `rounds.max`: under `strategy: iterative`
the round it reserved is given back and its findings pool, which is saved only
at the end of a review, is untouched. Any other interruption still keeps its
round. Recovery and [replay](replay.md) handle a stopped run as they handle an
interrupted one.

A pull request pushed to faster than its reviews finish can be stopped again
and again, each stopped review spending what it spent before the stop. Use
`quiet_seconds` with `stop_superseded`, so a burst is waited out rather than
started and stopped.

The CLI and the Action ignore both settings: a CLI call reviews when it is
run, and a workflow can queue or cancel its own runs with `concurrency`.

## Protocol correction turn (opt-in)

`findings: {evidence: v2, protocol_correction: true}` offers a discovery reviewer,
evidence assessor or focused discussion perspective one tool-free resumed turn when
its entire answer is refused only for deterministic protocol defects. Like citation
correction, it requires OpenAI rails. It is off by default. When both correction
settings are on, protocol correction owns the single opportunity; the two never chain.
Ordinary legacy pool-selection/chair and anchor-only sessions retain their existing policy.

The defect inventory names field paths and exact requirements: missing/unknown fields,
wrong types (including booleans used as integers), enums, empty required strings,
non-positive lines, malformed paths/revisions/hashes, reversed or out-of-capture citation
ranges, captured revision/path/hash mismatches, missing required evidence and unknown,
missing or duplicate immutable candidate IDs. Every accessible field is checked, including
those hidden by an earlier parser refusal. Corrupt or inconsistent native evidence,
provider failure, output caps, exhausted budgets and changed/unreadable captured inputs
are ineligible; they retain their existing failure handling. No semantic judgement is retried.

The model returns a **complete replacement answer**, under the original answer schema,
using only the session's captured inputs. The engine never drops a finding, clamps a
line or removes/inserts a candidate ID. Both original and replacement are retained;
the replacement must pass the unchanged parser, immutable candidate coverage, citation
and evidence checks. A refused replacement fails the session with no second correction.
This broader setting is separate from the citation-only contract, which is unchanged.

The resumed process has `--tools none`, `--max-turns 1`, the same budget, model, cap and
structured-output mode, and only the remaining session timeout. Usage is cumulative in
the original lease and shared ledger. A turn can still overrun its after-turn budget;
existing overrun handling remains authoritative. The correction's stream retains its
own constraint/cap evidence.

Each eligible session records `protocol_correction: {offered, defects, outcome, exit_code}`
in `result.json`, with the same outcome vocabulary as citation correction: `corrected`,
`refused`, `no_answer`, `failed`, or null when unoffered. Offered attempts keep
`protocol-correction.json` (original refusal, complete defect inventory, exact prompt,
prompt hash and argv), `protocol-correction.schema.json`, `correction.stdout.jsonl`,
`correction.stderr.txt`, and `correction-session.json`. The original `session.json` and
`stdout.jsonl` remain untouched. Assessment/discussion consume the replacement only
after an accepted outcome. The producer provenance inventory covers all retained files.
Replay independently reconstructs the caller pool, defect inventory, prompt, schema,
arguments, two native streams, corrected findings and cumulative usage.
