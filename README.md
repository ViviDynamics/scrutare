<p align="center">
  <img src="docs/brand/scrutare-editor.png" width="240" alt="The Scrutare editor, an older gentleman in a green eyeshade scrutinizing a manuscript with a pencil poised">
</p>

# scrutare

A code review agent harness: many perspectives, one verdict, decided by code.

scrutare reviews a pull request the way a review team does. A panel of
reviewer agents, each a [nare](https://github.com/ViviDynamics/nare) session
with its own perspective (senior developer, junior developer, security,
devops), surveys the diff and the surrounding code read-only, and reports
structured findings. Code verifies that every finding is anchored to the diff,
derives the verdict by rule, and produces replayable review artifacts. The
CLI can preview a review locally or post it against the captured commit.
The default panel runs one pass and flags incomplete coverage.

## Try a review without posting

From this source checkout, use a full PR URL for any repository you can read.
Configure GitHub CLI, your model credentials and the [paired nare runtime](docs/cli.md#review).
For an OpenAI-compatible endpoint, copy the [self-hosted pilot](examples/self-hosted-pilot.yaml)
to a private location and replace the example URL and model.

```sh
uv run --locked scrutare config show --config "$HOME/scrutare-pilot.yaml"
uv run --locked scrutare review --no-post --pr https://github.com/owner/repo/pull/12 \
  --config "$HOME/scrutare-pilot.yaml" --nare-executable /absolute/path/to/nare
```

Only the first command is offline. The second reads GitHub and runs the configured
model. It writes no reviews, replies or reviewer requests. Read `preview.body`,
`preview.comments` and `incomplete_coverage` in the result. Keep the output and
run directory private. See [previewing a review](docs/cli.md#preview-a-review)
and the [pilot guide](docs/self-hosted.md#try-one-repository).

For several repositories, use a private [organization catalog](docs/organization-config.md)
to share defaults, tune individual projects and restrict model routes and budgets.
Inspect the [example](examples/organizations.yaml) offline with
`uv run --locked scrutare config show --org-config examples/organizations.yaml --repository example-org/library`.

For one reviewer and a shorter deadline, use the
[focused example](examples/self-hosted-focused.yaml) with the same preview command.
It assigns large changes in file batches and requires a citation at the reported
line before a model finding can count as a blocker. The reviewer starts with a
compact index and reads relevant ranges from the captured sources.

For a narrower experiment, try the
[targeted example](examples/self-hosted-targeted.yaml). It checks for lost
shell failures and double HTML escaping. It also looks for related tests and
API contracts and requires a model blocker to trace an example input through
at least two lines of captured code. The reviewer opens the index and patch
together and can [repair a misquoted step](docs/config.md#failure-paths)
once. [See the limits](docs/config.md#targeted-review) before interpreting
a clean result.

**GitHub delivery is advisory by default.** Without `--no-post`, Scrutare posts
a comment review. To let it approve or request changes on GitHub, explicitly set
`github.post_mode: review`. If you're upgrading a configuration that omitted
this setting, check any automation that relies on the GitHub review event.

Already have a saved run? [Compare inline comment settings offline](docs/replay.md#preview-a-saved-review)
with `scrutare replay /path/to/run --preview blocking`.

## Integrations

scrutare sits beside [nare](https://github.com/ViviDynamics/nare),
[qare](https://github.com/ViviDynamics/qare), and
[coordinare](https://github.com/ViviDynamics/coordinare) in the Coordinare
project family: an orchestrator calls nare to develop, scrutare to review, and
qare to QA. The engine is standalone, with a complete review CLI and Python API. A reusable
[GitHub Action](docs/action-acceptance.md) and [stdio MCP server](docs/mcp.md)
expose the same engine to automation. Conductor/coordinare reviewer integration
remains planned.

## Three ways to converge

`strategy` is a top-level config setting. All three strategies are implemented
on `main`, with panel as the default:

- **panel** (milestone 1): the perspectives review independently, in one
  wave. Code verifies anchors, offers one bounded correction opportunity per
  persona, dedupes findings, and derives the verdict by rule.
- **[iterative](docs/iterative-review.md)**: the findings pool persists,
  and each new push is reviewed for what is new or contested, until the bound
  is reached. With the opt-in `replies` setting, a maintainer's reply on a
  finding's thread is reassessed and answered in that thread.
- **[debate](docs/debate.md)**: the perspectives see each
  other's findings and a chair session arbitrates disputes, downgrades nitpicks,
  and accepts the final finding set.

Code derives the verdict from the findings and coverage, independently of the
GitHub event. Incomplete panel coverage with no blockers escalates for human
review. If every model session fails during discovery, a verified file warning
can still reach the summary with an incomplete coverage notice.

## Model choice per perspective

One model is better at architecture, another at security, and the config says
so. A review-wide default provider, base URL, and model apply to every
persona, and any persona overrides any of the three:

```yaml
models:
  default:
    provider: anthropic
    model: <model>
  overrides:
    security:
      provider: openai
      base_url: https://litellm.internal/v1
      model: <security-tuned-model>
```

## Status

Scrutare implements panel and iterative review, bounded debate with a chair,
and CLI, Python API, GitHub Action and MCP interfaces. Successful main CI
automatically tags and publishes releases; see [GitHub releases](https://github.com/ViviDynamics/scrutare/releases)
and [release automation](docs/releases.md#release-contract).

This source checkout integrates nare 2026.12.23 and machine contract 4. Published
Scrutare releases through 2026.10.47 require their older Nare pins; follow the
instructions at the matching release tag or the [source installation guide](docs/releases.md#wheel).
Review-quality enhancements remain opt-in pending the measured promotion gate
in [#51](https://github.com/ViviDynamics/scrutare/issues/51).
The [GitHub App service](docs/app.md) is
implemented on `main` as `scrutare-app`; issue
[#18](https://github.com/ViviDynamics/scrutare/issues/18) stays open until it is
deployed and has reviewed real pull requests under the App identity.

PR ingestion, YAML configuration validation, the persona registry, and the pure
findings pipeline, code-derived verdicts, and durable Python poster API are
implemented. Capture prepares filtered artifacts and the public per-persona
input API fixes each persona's read root and read-only tool policy. The
[path filters guide](docs/path-filters.md) describes this boundary. The
[findings guide](docs/findings.md) covers
validated input, diff anchors, one supplied correction round, and lossless
dedupe. The [posting guide](docs/posting.md) covers captured-head reviews,
durable receipts, bounded retries and uncertain-delivery recovery. The
[escalation guide](docs/escalation.md) covers code-derived exhaustion, COMMENT
summaries and durable human review requests through the Python API. The
[replay guide](docs/replay.md) covers offline verdict recomputation and separate
saved and locally recorded posted comparisons. The Python
[strategy API](docs/panel.md), `scrutare.engine.strategy.run_review`, dispatches
panel, iterative, or debate review through an external nare executable, verifies and
corrects anchors against filtered inputs, dedupes, and writes findings, panel
evidence and a code-derived verdict. See the [panel rules](docs/panel.md) for
which partial results count. Corrections share the initial wave's remaining reported token
allowance. Limits apply after turns and can overshoot. The CLI posts the resulting review and records delivery; Python panel callers
choose when to post. The lower-level
[session fan-out API](docs/session-fanout.md) remains available for candidate
findings. The [review CLI](docs/cli.md) captures, runs the selected strategy and posts one review.
[Release packaging](docs/releases.md) builds a wheel and a non-root image from
the same package version.
The design and milestone order are in
[docs/SPEC.md](docs/SPEC.md).

## Install and review a pull request

On macOS or Linux with Git and curl, run this from any directory:

```sh
curl -fsSL https://github.com/ViviDynamics/scrutare/releases/latest/download/install.sh | sh
```

The installer prints the executable path and both release versions. It reuses uv or installs a private copy, provisions Python 3.14, and pairs the release wheel with the Nare runtime pinned by that release.

**Copy this prompt into your coding agent in the checkout you want reviewed.**

```text
Set up the latest released Scrutare CLI in this checkout. Run:
curl -fsSL https://github.com/ViviDynamics/scrutare/releases/latest/download/install.sh | sh

Use the executable path it prints. Reuse existing GitHub and provider
configuration. Run gh auth status --hostname github.com with its output
suppressed. Check only whether the selected provider's credential variable is
set. Keep credentials out of chat, files and logs. Ask me to configure missing
access privately.

Ask only for missing inputs: the full PR URL and, for a new configuration, the
provider, model and any custom endpoint. Run setup --pr with the chosen URL.
Preserve an existing scrutare.yaml. For a new file, pass --model and
--provider, plus --base-url for a custom endpoint. Quote each argument.

Print the exact review command setup returns. Stop before posting. If I request
GitHub Actions, show the literal uses line pinned to the installed version.
```

Install the GitHub CLI separately and supply the selected rail's provider credential through its environment. The [CLI guide](docs/cli.md) includes the local check and the release-pinned Action setup.

The printed review command posts the verdict. A numeric PR passed directly to
`scrutare review` resolves the repository through `gh repo view` from the current checkout. The command reads
configuration once before GitHub access, captures a coherent PR, runs the selected strategy,
and posts the verdict against the captured head. Success prints the exact JSON
saved in the run's `result.json`, after recording delivery and `artifacts.json`.
A delivered changes-requested verdict still exits 0. Failure exits 1 with no
success document; usage errors exit 2 and interruption exits 130.

The published pinned container includes gh, git and the separate nare runtime:

```sh
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -e GH_TOKEN -e ANTHROPIC_API_KEY -v "$PWD:/work" \
  ghcr.io/vividynamics/scrutare:2026.10.2 review --pr 12
```

This forwards credentials already supplied for an authorized run. Choose the
credential variable matching your configured provider. The image defaults to
UID/GID 10001; the example uses your host identity so mounted run artifacts stay
writable. See [releases](docs/releases.md) for local source installation and container details.

The default panel verifies anchors, allows one correction opportunity and derives
the verdict in code. A run with `incomplete_coverage` can report blockers or
escalate. It cannot approve. Token limits apply after turns and can
overshoot. Check `panel_status`, coverage and accounting evidence even on a
successful approval. On `main`, iterative and debate use their own convergence
bounds and escalate unresolved review work. Review does not manufacture
escalation from a failed session or a token budget stop.

Every run retains raw capture and configuration bytes, a filtered three-file
reviewer root, sessions, findings, verdict and delivery evidence when available.
Default filters exclude documentation, lock files, vendored dependencies, minified
bundles, snapshots and files `.gitattributes` marks `linguist-generated`; the review
summary lists what was left out, and a change with nothing left to review runs no
session. The manifest inventories a
quiescent local snapshot; it does not authenticate artifacts or prove remote
delivery. Replay continues to use canonical findings, policy and verdict bytes.
See [CLI usage](docs/cli.md), [configuration](docs/config.md),
[path filters](docs/path-filters.md) and [persona authoring](docs/writing-personas.md).

To set review priorities by area, use the
[Scrutare priorities skill](.agents/skills/scrutare-priorities/SKILL.md).
It asks what can go wrong, drafts [specialist rules](docs/specialist-routing.md)
and previews which reviewers would join a change without calling a model.

To review on a self-hosted OpenAI-compatible model (vLLM behind LiteLLM, for
example), start from the versioned `self-hosted@1` profile in the
[self-hosted guide](docs/self-hosted.md). No self-hosted model has passed the
[#51](https://github.com/ViviDynamics/scrutare/issues/51) gate yet; the guide says what is and is not qualified.

## Audit a saved verdict offline

```sh
scrutare replay "/path/to/run artifacts"
python -m scrutare replay "/path/to/run artifacts"
```

Replay needs stored `findings.json`, effective `config.json`, and `verdict.json`,
without authentication, network, models or current-directory configuration.
It reads artifacts without changing them and prints one JSON result with
separate saved and locally recorded posted identity. Exit codes are 0 for
identity, 1 for differences and 2 for incomplete or invalid evidence. An
ingestion-only run lacks the verdict evidence needed for replay. Saved identity
alone does not confirm posting; recorded exhaustion does not prove strategy
execution. See the [replay guide](docs/replay.md) for target availability,
request delivery status, evidence formats and the trust boundary.

## Draft acceptance criteria with QARE

In Codex, Claude Code or OpenCode, ask your agent to use
[qare-author](.agents/skills/qare-author/SKILL.md). For example,

> Use qare-author to draft criteria for a repeated webhook delivery.
> Show what each check could prove and ask about any missing decisions.
> Leave the draft here for review.

The skill reads this project's QA profile and looks for relevant tests.
Review the exact wording and destination before saving. Criteria from
issues the PR closes take precedence over its description.

## Development checks

CI checks Python 3.10 and 3.14. Use the same commands locally:

```sh
uv sync --locked --extra dev
uv run --locked --extra dev pytest
uv run --locked --extra dev ruff check .
uv run --locked --extra dev mypy src scripts/check-release.py scripts/auto-release.py scripts/bump-nare.py
uv build --wheel
```

CI also installs nare 2026.12.23 in a separate Python 3.14 environment pinned
to its public release commit (both recorded in `nare.pin`) and locked dependencies. Each matrix job runs
offline tests through that installed CLI. To include the same proof locally,
set `SCRUTARE_TEST_NARE_EXECUTABLE` to the absolute path of the separately
installed release's `nare` executable before running pytest. An absent setting
skips this supplemental suite locally; a configured but unusable runtime fails.
The suite makes no live model calls and strips provider credentials.

The full preflight table, including a wheel installation check, is in
[.agents/test-commands.md](.agents/test-commands.md). `repo.env.example`
contains shared Vivi Dynamics workflow settings. Copy it to local `repo.env`
for the workflow tools. Authentication uses already configured, authorized `gh`
access; keep login commands and credentials outside the example. Scrutare runtime selection uses `--nare-executable`; provider credentials belong
to the selected model rail.

## Licensing

scrutare is source-available under the [Elastic License 2.0](LICENSE), the
same license as the rest of the Coordinare family. You may run, modify, and
self-host it, including commercially. You may not offer it to third parties as
a hosted or managed service.

Agent harnesses can request the same full review through the
[stdio MCP server](docs/mcp.md), installed as `scrutare-mcp`.
