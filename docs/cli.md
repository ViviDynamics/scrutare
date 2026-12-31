# Review CLI

`scrutare review` captures a PR, executes the panel through a separate nare
process, and by default posts one captured-head GitHub review. `python -m scrutare` provides
the same interface.

## Install and set up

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

For manual setup, install the GitHub CLI and authorize access to read the PR and submit a review. Configure `ANTHROPIC_API_KEY` for Anthropic or `OPENAI_API_KEY` for an authenticated OpenAI-compatible endpoint in your shell or secret manager. If the target endpoint accepts unauthenticated requests, follow its configuration.

For example, in the target checkout with an existing configuration:

```sh
cli="${XDG_DATA_HOME:-$HOME/.local/share}/scrutare/bin/scrutare"
"$cli" setup --pr https://github.com/owner/repo/pull/12
```

For a new file, append `--model MODEL --provider anthropic` or `--model MODEL --provider openai`, using your model identifier. Supply `--base-url` for a compatible endpoint. Setup validates the YAML locally, preserves existing bytes, and prints a quoted command for the selected PR and paired runtime. Running that command calls the model and submits the review.

For GitHub Actions, generate the literal version-pinned line from the installed release and paste it into the [caller workflow](pipeline.md):

```sh
version=$("$cli" --version)
printf '      - uses: ViviDynamics/scrutare@%s\n' "${version#scrutare }"
```

## Review


```sh
scrutare review --pr https://github.com/owner/repo/pull/12 \
  --config scrutare.yaml --nare-executable /absolute/path/to/nare
scrutare review --pr 12
```

A numeric PR uses `gh repo view` in the current checkout. Full GitHub URLs do not
need repository inference. `gh` needs read access for a preview and review-write
access for posting. In standalone mode `--config` defaults to `scrutare.yaml`,
must be an accessible regular file, and requires `models.default.model`.
The run retains its exact bytes. See the [configuration reference](config.md).

With [`--org-config PATH`](organization-config.md), the PR selects a private
catalog entry. Pass `--config PATH` to add a project file as the final layer.
Omitting it uses only the catalog. A numeric PR then needs repository lookup
before configuration and runtime checks. Use a full URL to avoid that lookup.

`--nare-executable` is an operational option, not a YAML setting. It defaults to
`nare` on PATH and can select a separate environment with its own interpreter.
The tested runtime is nare 2026.12.23; the engine requires at least 2026.10.0 and
contract 1 (releases before 2026.10.7), contract 2 (before 2026.11.33),
contract 3 (before 2026.11.135) or contract 4. The `panel`, [iterative](iterative-review.md), and
[debate](debate.md) strategies execute reviews. A missing runtime is rejected
before capture or model calls. Runtime version
and protocol inspection remain engine checks. Built-in personas and custom
systems receive the filtered read-only root described in
[session fan-out](session-fanout.md).

`--replies-only` is for callers triggered by a reply on a review thread rather
than a push. It requires `replies.enabled` and is refused otherwise before
capture. See
[replies on Scrutare threads](iterative-review.md#replies-on-scrutare-threads-opt-in).

## Preview a review

Use `--no-post` to evaluate a configuration on a real PR without writing to
GitHub. Normal capture, context reads and model usage still apply. This can
cost tokens. For a fully offline check of an existing run, use [replay](replay.md).

```sh
scrutare review --no-post --pr https://github.com/owner/repo/pull/12 \
  --config scrutare.yaml --nare-executable /absolute/path/to/nare
```

Pass `--expected-head SHA` to review a specific revision. If the captured
head differs, the command exits with code 3 before starting a reviewer or
delivering a result. This also applies to previews and changes with no
reviewable files, with or without `--whole-review-retry`.

On success, `status` is `preview`. The `preview` object contains the proposed
`commit_id`, `event`, `body` and inline `comments`. For a saved result, inspect
both coverage and comments with `jq`.

```sh
jq '{verdict, panel_status, incomplete_coverage, usage, preview}' /path/to/run/result.json
```

The preview has no delivery receipt or posting journal. It sends no thread
replies or reviewer requests, even for an escalation. You cannot combine it
with `--replies-only`. Each iterative preview uses isolated history and starts
at round one. A later command without `--no-post` starts a new review at the
then-current head and can produce different findings.

To compare the proposed threads without another model call, use
[`scrutare replay /path/to/run --preview blocking`](replay.md#preview-a-saved-review).

## Propose regression tests

Use [local regression tests](regression.md) to check a saved review against
project rules. `scrutare regression baseline` builds the required tests
and small combinations of flags and string boundaries offline. Use
[`patch_literals`](regression.md#try-values-from-changed-lines) to include
quoted values from changed lines. `propose --contract` skips the
model for up to four all-Boolean fields. For other contracts it asks
the default model for extra inputs. For mixed inputs,
[`vary_model_flags`](regression.md#vary-one-flag-per-model-input)
tries each Boolean setting in turn without a second model request.
`inputs` exports the cases for an independent fixture. `compare` checks its
measurements against the trusted rules. Add `--review RUN` to show a
matching, replayed review verdict alongside the comparison. When the
review approved a failing change, [`approval_conflict`](regression.md#inspect-a-conflicting-approval)
includes the smallest failing inputs and both observed results. Treat
that report as private fixture data. Only `propose` contacts a model.
These commands never post a review or change a verdict.

## Output and exits

| Exit | Meaning |
| --- | --- |
| 0 | The result and manifest were saved for a delivered review, a preview or an unchanged replies-only run. |
| 1 | Configuration, runtime, capture, execution, posting or required persistence failed. |
| 2 | Command-line usage error. |
| 3 | Superseded. The captured revision differed from `--expected-head`, the pull request head moved under `--whole-review-retry`, or the App stopped the review for a newer push (`SCRUTARE_STOP_FILE`, [push bursts](config.md#push-bursts-opt-in)) before it posted. Stdout is empty and the run is retained like an interrupted one. |
| 4 | The opt-in route preflight failed; nothing was started. Stdout is a `status: not_started` document with the `reason`. See [the configuration reference](config.md#route-preflight-opt-in). |
| 5 | `github.review_drafts` is `false` and the pull request is a draft; nothing was started, captured or posted. Stdout is a `status: held` document with `reason: draft` and the `head_sha` read. See [holds](config.md#holds-for-drafts-and-required-checks-opt-in). |
| 130 | Interrupted; owned session processes are cleaned up. |

Success writes exactly the UTF-8 bytes in `result.json` to stdout. The JSON
for a posted review includes schema/application versions, `status: posted`, absolute `run_dir`,
captured `head_sha`, code-derived `verdict` and `rule`, `panel_status`, reported
`usage`, `accounting_complete`, the review's `cost` (`{"usd", "source"}`, with
`source` `provider_reported` or `unknown`; see
[session-fanout.md](session-fanout.md#admission-and-accounting)), and the
validated review receipt. An applicable
reviewer-request receipt is included separately. Success is emitted only after
the result and manifest are installed. With `replies.enabled` the document also
has `replies`, one entry per threaded response this run delivered. A
`--replies-only` run whose head and verdict the pull request already shows posts
no review: it exits 0 with `status: unchanged` and no `review` field.

Failures leave stdout empty and explain the failure on stderr. Once capture has
completed, the diagnostic identifies its retained run. A later persistence
failure can follow confirmed posting; its diagnostic says delivery was confirmed.
An uncertain delivery has no success result. Inspect `posting.json` and the
[posting recovery contract](posting.md) before attempting another review.
Starting a fresh CLI review creates a new run and is not a recovery command for
an earlier uncertain POST.
See [failure paths](failure-paths.md) for coverage, lifecycle and delivery
diagnostics, and shell caller behavior. The [pipeline guide](pipeline.md)
describes the published `2026.10.2` reusable Action, trusted configuration,
uploaded evidence and audited hosted success and invalid-config failure. See the
[dated acceptance record](action-acceptance.md) for those observed outcomes and
their evidence limits.

## Coverage and evidence

The default panel runs one wave and at most one anchor correction per affected
persona. Code derives the verdict. The default `github.post_mode: comment`
sends an advisory COMMENT. Set `github.post_mode: review` explicitly for
GitHub approvals and change requests. Check `incomplete_coverage`
even on exit 0. The default panel can retain findings from a subset of reviewers
and recommend changes or escalate. `none_finished: true` means no persona answered.
The summary can still contain verified [file warnings](findings.md#artifact-check).
See [panel coverage](panel.md) for the exact rules and `panel.json` for dropped
anchors. Reported token thresholds
apply after turns, can overshoot, and are not complete provider billing.

Runs live under `.scrutare/runs/` in the working directory. They retain:

- Exact raw diff and configuration bytes, captured PR and discussion data,
  effective files, and the separate three-file `review-inputs/` root.
- Real nare sessions, streamed output and typed results under `sessions/`, plus
  `fanout.json` and `panel.json` with systems, rails, filtered roots and accounting.
- Bare `findings.json` and canonical schema-1 `verdict.json` when a verdict exists.
- `review-payload.json` and `posting.json` when posting is prepared.
- `result.json` on success, including the proposed payload for a preview.
- `artifacts.json`, a versioned inventory of sorted relative POSIX paths, SHA-256
  digests and byte sizes from the quiescent run.

The manifest excludes itself, `.posting.lock`, `.scrutare-*.tmp` and
`.posting-*.tmp` staging files. Symlinks and nonregular entries are refused.
Installation is exclusive and private. Failures can retain a diagnostic snapshot
without successful execution or delivery; artifact installation is not a
multi-file transaction. The manifest is unsigned local evidence, not proof of
authenticity, provider billing or remote delivery.

```sh
scrutare replay /absolute/path/to/run
```

Replay reads canonical findings, policy, verdict and recorded posting evidence
without model or network calls or artifact writes. Saved byte identity and
locally recorded posted identity are separate comparisons. Replay does not
validate the artifact manifest, and legacy runs need no manifest. Replay exits
0 for identity, 1 for differences, 2 for incomplete or invalid evidence. See
[replay](replay.md) for its trust boundary.

## Inspect a configuration

```sh
scrutare config show --config scrutare.yaml
```

`config show` resolves a configuration file exactly as `review` would and
prints one JSON document: `profile` (the `NAME@VERSION` the file names, or
`null`), `options` and `config`, the canonical configuration a review records
in `config.json`. Each entry of `options` is one field a
[profile](config.md#profiles) covers, on the default rail and on each override,
with its resolved `value` and `source`: `profile` when the profile filled it,
`file` when the file sets it, and `inactive` when the value does not apply to
the review's shape and the field keeps its default. Without a profile, `options`
is empty.

The command is read-only and offline: it starts no nare process, makes no
GitHub or model request and writes nothing. `--config` defaults to
`scrutare.yaml` in standalone mode. An unreadable or invalid file exits 1 with the configuration
error on stderr and nothing on stdout. See [self-hosted](self-hosted.md) for the
`self-hosted@1` profile.

To inspect inheritance offline, run
`scrutare config show --org-config "$catalog" --repository owner/repo`.
Include the same optional `--config` file as the live review. The additional
[`inheritance` record](organization-config.md#inspect-and-run) identifies each
field's source and the selected inputs' digest.
