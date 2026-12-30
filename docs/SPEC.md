# scrutare specification

Status: design. Approved through discovery on 2026-10-03.

## 1. Goal

Scrutare is a standalone code review meta harness. It reviews a pull request
as a panel of reviewer agents, converges their findings into one verdict, and
posts the verdict on the pull request with inline comments. If the panel
cannot converge within its bound, it escalates to human reviewers instead of
approving.

Scrutare is a nare-based harness: every model call goes through
[nare](https://github.com/ViviDynamics/nare), the same rule qare holds. It
fills the reviewer performer role for
[conductor](https://github.com/ViviDynamics/conductor) and
[coordinare](https://github.com/ViviDynamics/coordinare), and works as a
standalone reviewer for any repository, in the shape of a GitHub App plus the
qare-style programmatic surface (CLI, GitHub Action, MCP server).

### Non-goals

- Scrutare does not write code, fix findings, or boot applications. It
  reviews, posts, and escalates. Repair is the implementer's job, QA is
  [qare](https://github.com/ViviDynamics/qare)'s job.
- Scrutare does not orchestrate boards or cards. It reviews one pull request
  per run.
- The verdict is never model-declared. A model cannot approve a PR; code
  derives the verdict from code-verified findings.

## 2. Architecture

Approach: one nare session per perspective, orchestrated by code.

The engine runs one nare session per persona in parallel, each with the
persona's system prompt (`--system`), a read-only tool policy, a token budget,
and the persona's model rail (`--provider`, `--base-url`, `--model`). Sessions
emit typed JSONL; the engine collects findings, verifies anchors, dedupes,
applies the configured convergence strategy, derives the verdict by rule, and
posts one review.

Why this shape: the three convergence strategies are real code paths rather
than prompt behavior, the verdict rule is auditable in code, and it mirrors
the family pattern of a harness orchestrating nare sessions (qare orchestrates
boots and proofs; scrutare orchestrates perspectives).

### Repository layout

```
scrutare/
  src/scrutare/
    engine/        orchestrator: strategy runner, session fan-out, budgets
    personas/      persona registry + built-in persona system prompts
    findings/      anchor verification, dedupe, verdict deriver (pure code)
    poster/        GitHub review posting, inline comment anchoring
    interfaces/    cli.py, action entrypoint, mcp server, (m4: app webhook)
  docs/            SPEC.md, config reference, writing-personas.md
  .agents/skills/  PR-review skills (diff survey, anchored findings, severity)
  action.yaml      reusable GitHub Action
```

### Engine flow (one review run)

1. Fetch the pull request: diff, changed files, head SHA, prior reviews and
   comments, into a run directory.
2. Fan out: one nare session per persona in parallel, read-only, budget
   capped, emitting typed JSONL findings.
3. Verify: code drops any finding whose file and line anchor does not exist
   in the diff, asking once for re-anchored findings (the conductor spec 169
   rule).
4. Converge: apply the configured strategy.
5. Derive the verdict by rule: any blocking finding requests changes, none
   approves. Findings are never model-declared.
6. Post one review with inline comments anchored to diff lines, a short
   summary, and persona attribution on each comment, noting the head SHA the
   run reviewed.
7. Persist `findings.json`, `verdict.json`, and the session files.

## 3. Convergence strategies

`strategy` is a top-level config setting. All three are first-class behaviors
of the application; the implementer of a repository chooses.

- **panel** (milestone 1): the perspectives review independently, in one
  round. Code dedupes findings and derives the verdict. The cheap default.
- **iterative** (milestone 2): the findings pool persists across pushes. Each
  new push is re-reviewed for what is new or contested, within the round
  bound, so an author pushing fixes is re-reviewed rather than re-litigated.
- **debate** (milestone 3): the perspectives see each other's findings, and a
  chair session (senior developer) arbitrates disputes, dedupes, downgrades
  nitpicks, and accepts the final finding set. A deadlock that outlasts the
  bound escalates.

Each strategy has its own round bound before escalation; `rounds.max` is the
default.

## 4. Personas

The built-in persona set ships as registry entries: senior developer, junior
developer, security, and devops, matching the perspectives the panel is
expected to cover, plus any further perspectives worth mirroring. Personas
are data, not code: built-ins ship in the same format as inline config
overrides, a custom persona is a name and a system prompt (carried to nare via
`--system`), and adding a perspective is a config diff.

## 5. Config surface

One YAML file, `scrutare.yaml`, committed to the reviewed repo or passed by
flag:

```yaml
strategy: panel            # panel | iterative | debate
rounds:
  max: 3

personas:                  # built-ins by name, or inline definitions
  - senior-dev
  - junior-dev
  - security
  - devops

budgets:
  per_persona_tokens: 100000
  review_max_tokens: 500000

models:
  default:                 # review-wide default rail
    provider: anthropic    # anthropic | openai (openai covers LiteLLM, vLLM,
                           # llama.cpp, Ollama)
    base_url: null
    model: <model>
  overrides:               # per-persona, wins over default
    security:
      provider: openai
      base_url: https://litellm.internal/v1
      model: <model>

verdict:
  blocking_categories: [correctness, security, regression]
  advisory_categories: [style, consistency, docs]   # never blocks

github:
  post_mode: comment       # default advisory delivery, use review for approvals and blocks
  human_reviewers: []      # escalation targets
  paths:
    include: []
    exclude: ["docs/**", "*.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "**/vendor/**", "**/node_modules/**", "*.min.js", "*.min.css", "*.snap"]
    exclude_generated: true   # also leave out files .gitattributes marks linguist-generated
```

Design choices:

- Finding categories are a fixed set, with a code-enforced mapping to
  blocking and advisory, so the verdict rule stays auditable. Personas cannot
  invent a category that flips the verdict.
- Budgets govern invocation admission and nare's reported after-turn token
  thresholds. The engine allocates ordered persona quotas whose total stays
  within the whole-review allowance and reserves grants before concurrency.
  Reported usage is the sum of disjoint input, output, cache-read and cache-write
  counters. Artifacts preserve allocations, actual usage, confidence and
  overshoot without clipping. Exhausted or uncertain allowance closes admission
  to later persona, retry, re-anchor or round invocations. Already admitted
  invocations may finish internal turns and overshoot their allocations and the
  review allowance. These limits provide no hard spending ceiling or complete
  provider billing claim.
- Path filters exclude files from review entirely.

## 6. Verdict, anchoring, and posting

- Structured findings name a file and line the persona saw, a category from
  the fixed set, the problem, and why it blocks. Code drops any finding that
  points at nothing, asking once for re-anchored findings.
- The verdict is derived by rule from the surviving findings: any blocking
  finding means `changes_requested`, none means `approve`.
- One review per run: inline comments anchored to diff lines, persona
  attribution, a summary, and the head SHA the run reviewed.
- The default `post_mode: comment` sends an advisory review. Only an explicit
  `post_mode: review` can approve or request changes on GitHub.

## 7. Escalation

When the strategy's rounds are exhausted without convergence:

- The harness never approves. It posts a comment summarizing the unresolved
  findings, requests review from `github.human_reviewers`, and @-mentions
  them, the conductor break-case pattern.
- The run's verdict is `escalated`, distinct from `approved` and
  `changes_requested`, so callers can branch on it.
- An opt-in phase overrun fallback (assessor or discussion round past its grant)
  keeps the last complete stage, records the overrun as degraded and never
  approves: without a blocking finding it escalates (`phase_overrun_fallback`).

## 8. Failure paths

- For the M1 panel, any failed or unadmitted initial persona, uncertain
  accounting, or unavailable validated initial findings document fails the run
  with artifacts and no verdict. A valid partial document counts, including an
  explicitly empty findings array. Missing initial output cannot become an empty
  review. The panel does not retry initial sessions.
- Findings unanchorable after one re-anchor opportunity are dropped, and the
  verdict is derived from the survivors only. The panel groups requests by the
  original persona and admits at most one fresh correction invocation per persona
  against the same live budget. Denied corrections or a known budget-stopped
  correction without output leave requests missing and drop their originals,
  retaining valid initial evidence. Valid partial correction documents count.
  Failed, protocol-invalid, or uncertain correction execution fails the panel
  without a verdict. Corrections may change only anchors.
- The panel performs one convergence pass regardless of positive `rounds.max`.
  Correction is part of that pass. Blocking findings, failures, and budget stops
  do not create exhaustion or escalation. It installs exclusive `findings.json`
  and `panel.json` before exact `verdict.json` bytes, preserving prior evidence.
  Installation is per artifact, so a publication failure can leave partial
  evidence without a verdict. A fresh captured run is required to retry.
- A nare budget stop or reported usage strictly above the invocation allocation
  marks the persona partial, even if nare reports `done` with exit 0. Valid
  candidate findings remain available and artifacts record actual usage and
  overshoot. A successful `done` exactly at its threshold may remain complete,
  while admission to further invocations stays closed. Missing or corrupt
  accounting fails safely and closes admission; it cannot imply an empty review.
- The pull request closes or merges mid-run: abort, discard, post nothing.
- A force-push during a run: the run reviewed the captured head SHA and says
  so. The iterative strategy owns re-review on new pushes.
- A human review lands mid-run: the MVP posts anyway. Refinement deferred
  (conductor already learned this as specs 127 and 128).

## 9. Replay and audit

`scrutare replay <dir>` recomputes the verdict from the run's stored
artifacts, in code alone, with no model and no network, and says whether it
is byte-identical with the verdict the run posted. This is qare's audit
pattern: anyone can re-check a published verdict after the fact.

For an escalated replay, the stored `verdict.exhaustion` is permitted only as
a supplemental recorded assertion. Code validates its completed round bound,
nonconvergence, and agreement with captured strategy and round limit, then
independently recomputes findings, classification, verdict and rule using the
captured source evidence and policy. It does not use the saved verdict or rule
as the candidate answer. The escalated result is conditional on the validated
assertion; missing or conflicting exhaustion evidence cannot become approval.

Saved-byte identity and locally recorded posted-verdict identity are separate
comparisons. A validated original posted digest binding the saved
exhaustion-bearing bytes supports `recorded_assertion`; otherwise the basis is
`unverified_recorded_assertion`. Neither establishes genuine execution or
nonconvergence. Local unsigned artifacts and receipts prove internal recorded
consistency, not remote delivery or protection against a coherent history
rewrite. See the [replay guide](replay.md) for evidence requirements and exits.

## 10. Interfaces and milestones

- **M1 (MVP)**: engine, persona registry, panel strategy, findings pipeline,
  verdict deriver, poster, CLI, config, path filters, replay, escalation,
  failure paths, reusable GitHub Action. Releases publish a wheel and a
  container image; the version is stamped into artifacts.
  The producer version uses unprefixed CalVer, authored in the package's
  `__init__.py`. A versioned `artifacts.json` manifest records a quiescent run
  snapshot as sorted relative POSIX paths with SHA-256 digests and byte sizes.
  The manifest excludes itself, `.posting.lock`, and `.scrutare-*.tmp` or
  `.posting-*.tmp` staging files. Directories are traversed, while symlinks and
  nonregular entries are refused. Installation is private and exclusive.
  Raw captures and configuration bytes, bare findings arrays, and canonical
  schema-1 Verdict bytes retain their formats. Replay result envelopes identify
  the executing package version without changing recomputed Verdict bytes.
  Legacy runs need no manifest, and replay does not verify manifest integrity.
  A snapshot of a failed run does not assert successful execution or posting;
  the manifest proves neither authenticity nor remote delivery.
- **M2**: iterative strategy; MCP server mirroring qare's surface.
- **M3**: debate strategy with the chair session.
- **M4**: GitHub App front door: a webhook listener for `pull_request`
  events, its own review identity, deployed to the cluster, with
  conductor/coordinare integrating through the App or its API. Replies on
  Scrutare's own inline threads contest the finding and are answered in the
  thread under the opt-in [`replies` setting](iterative-review.md#replies-on-scrutare-threads-opt-in).
  General chat-style replies to PR comments (CodeRabbit parity) follow the App.

## 11. Nare dependency policy

Every capability scrutare needs from nare is tested against nare's actual CLI
at design time. Initial persona sessions require the external nare executable
at version 2026.10.0 or newer and contract 1. Scrutare stays compatible with
Python 3.10; nare runs in its separately installed interpreter and environment.
The M1 needs are met by flags including `--system`, `--tools`, `--root`,
`--provider`, `--base-url`, `--model`, `--schema`, `--budget-tokens`,
`--max-turns`, `--session`, `--resume`, and typed JSONL usage/results.
`--budget-tokens` bounds cumulative reported tokens after turns;
`--max-tokens` controls one response's output and cannot substitute for it.
Initial fan-out has no resume adapter or retry loop. Actual installed CLI
tests replace only the vendor factory with an offline transport, retaining
the real parser, loop, tools, schema, accounting and persistence. Both CI Python
lanes install a pinned external runtime and run this proof without credentials
or live model calls. See [session-fanout.md](session-fanout.md).
A capability nare
lacks is filed as an issue on nare's repository, and the dependent scrutare
feature is marked blocked by it, in the issue body and on the board. Scrutare
does not work around nare gaps silently.

## 12. Risks

1. Cost: N personas times rounds multiplies tokens. Budgets are config,
   diffs are chunked per file, and `panel` is the cheap default.
2. Review loops fighting the implementer: bounded rounds, then escalation to
   humans, never unbounded.
3. Hallucinated anchors: code-verified anchoring with one retry, then drop.
4. Secrets in prompts: PR text feeds model prompts. SECURITY.md exists from
   day one, and the checkout holds no credentials beyond what the review
   needs.
5. GitHub rate limits and review identity: the App token strategy lands in
   M4; the Action uses `GITHUB_TOKEN` until then.
