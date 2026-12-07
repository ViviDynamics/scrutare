# Reusable GitHub Action

Scrutare [2026.10.2](https://github.com/ViviDynamics/scrutare/releases/tag/2026.10.2)
is published with the reusable Action, its fixed runtime pin and gated OpenAI
streaming. Its public wheel and GHCR image are verified. A
[focused hosted on-prem host review](https://github.com/ViviDynamics/scrutare/actions/runs/37459891906)
delivered [bot review 5427984625](https://github.com/ViviDynamics/scrutare/pull/35#pullrequestreview-5427984625)
in COMMENTED state; the
[hosted invalid-config run](https://github.com/ViviDynamics/scrutare/actions/runs/37462193493)
failed before capture or model work and retained uploaded diagnostics without a
new review. See the [dated acceptance record](action-acceptance.md) for exact
release identity, evidence and limits. These observed outcomes do not announce
issue 14 or M1 closure.

The immutable published `2026.10.1` hosted on-prem host attempt completed one turn
before Cloudflare HTTP 524. The successful streamed run does not establish that
slow first bytes or silent gaps cannot fail. Asset publication alone does not
establish hosted acceptance. The published `2026.10.0` has a wheel and image,
but no reusable Action.

Commit a reviewed `scrutare.yaml` to the PR's base branch first. Configure its
personas, provider rail, paths, and budgets using the existing
[configuration reference](config.md). The Action reads config bytes from the
captured base SHA, even if the PR edits the same file. Configuration introduced
only in the PR cannot configure that PR's review. A Linux runner needs Docker,
Python 3.10 or newer available as `python3`, and network access to GitHub, GHCR
and the configured provider. GitHub-hosted Ubuntu supplies the host tools.

This caller is exactly ten lines and requires no caller checkout:

```yaml
name: Scrutare
on: {pull_request: {types: [opened, reopened, synchronize, ready_for_review]}}
permissions: {contents: read, pull-requests: write}
jobs:
  review:
    runs-on: ubuntu-24.04
    steps:
      - uses: ViviDynamics/scrutare@2026.10.2
        env: {GH_TOKEN: '${{ github.token }}', OPENAI_API_KEY: '${{ secrets.OPENAI_API_KEY }}'}
        with: {config: scrutare.yaml}
```

The example uses the repository secret `OPENAI_API_KEY`. For an Anthropic rail,
replace that variable with `ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}`.
Provision the matching credential before admitting reviews.
New releases select the immutable image matching the Action's canonical
`YYYY.M.N` tag. Pin the desired release tag in `uses`; branch names and commit
SHAs cannot select an image and are refused by the new adapter. The historical
`2026.10.2` caller above retains its original fixed image.
The example triggers on `pull_request`, which reviews pull requests from
branches of the same repository. Fork `pull_request` runs get no repository
secrets, and the Action refuses them. GitHub restricts `pull_request_target` on
public repositories by default, so a public repository whose caller uses it gets
a `startup_failure` run on each push instead of a review. Where a repository's
policy allows it, `pull_request_target` can review forks: it runs the trusted
base workflow and can expose secrets to model-driven reviews of untrusted diffs.
Restrict admission to your approved contributors or an explicit
maintainer-controlled gate. Never add a checkout or execution of PR head code.
Accepted event actions are `opened`, `reopened`, `synchronize`, and
`ready_for_review`.

The Action uses `GITHUB_TOKEN` through `GH_TOKEN` and posts as `github-actions[bot]`;
a custom token changes the identity. Set `contents: read` and
`pull-requests: write`, and enable the repository or organization policy
**Allow GitHub Actions to create and approve pull requests** before approval
acceptance. Fork review policies still apply. The M4 GitHub App identity is not
implemented. Every model call goes through the separately pinned nare runtime.

## Contract

| Surface | Meaning |
| --- | --- |
| `with.config` | Relative config path, default `scrutare.yaml`, in the trusted base repository/SHA. No absolute paths, traversal, control characters or symlinks. |
| `GH_TOKEN` | Already authorized GitHub token, forwarded to gh inside the container. |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | Optional provider credentials matching the trusted config, forwarded only when present. |
| GitHub runner environment | Event file/name, repository, run ID/attempt, workspace, temp and output paths must be supplied by the runner. |
| `outputs.verdict` | `approve`, `changes_requested`, or `escalated`, emitted only after one successful posted CLI result is validated. |
| `outputs.head-sha` | Captured reviewed SHA from the CLI, which can differ from event head after a force-push. For a held draft, the head the CLI read. |
| `outputs.held` | `draft` when the configuration sets `github.review_drafts: false` and the pull request is a draft. The step succeeds with no review, no verdict and no run directory. Unset otherwise. |
| `outputs.run-dir` | Absolute runner-local run directory, useful only in this job; download the uploaded artifact for durable evidence. |

There are no command, engine, image, executable, model, budget, URL or identity
inputs. Runtime is fixed to `ghcr.io/vividynamics/scrutare:2026.10.2`. The internal
checkout and uploader are pinned to official v7.0.1 commits. Internal checkout
uses only the base repository and exact base SHA, without credential persistence,
submodules or LFS. The Action copies only the regular trusted config into a
separate read-only container mount and runs as the host UID/GID with `HOME=/tmp`.
The caller's source checkout and home are never container mounts.

A draft the configuration holds ([holds](config.md#holds-for-drafts-and-required-checks-opt-in))
is not an error: the CLI exits 5 with a validated `status: held` document and
the Action sets `held` and `head-sha` and succeeds. Mark the pull request ready
and the `ready_for_review` event, which the caller above already lists, reviews
it. The Action ignores `github.require_checks`; order the review after the
checks it should wait for with `needs:` in the same workflow.

One CLI review runs, with no wrapper retry. A posted `changes_requested` verdict
is a successful execution; branch protection should enforce the review itself.
A nonzero CLI exit fails the Action and emits no success outputs, even when a
saved verdict exists. Successful stdout must exactly match persisted `result.json`
and satisfy the pinned producer envelope. Upload success preserves an earlier
failure; upload failure also fails the Action. Failed preparation admits no
review, and without an owned evidence root no upload is attempted.

A refused input fails the step with a `scrutare action:` line that names the
input, environment variable or file that failed, never its value. A config path
missing from the base commit, which every pull request that introduces the
config hits, reports `<path> is not on the base branch at <sha>; configuration
is read from the base commit, so it applies once it is merged`. That case still
fails rather than passing: a mistyped `with.config` must not look like a
completed review. A caller that wants the rollout pull request to stay green can
mark the job `continue-on-error: true`.

A failed CLI run is reported in the job as well as in the evidence artifact,
because under `continue-on-error: true` the job still looks green. When the CLI
exits nonzero, the step log repeats its final stderr lines (at most 20 lines of
500 characters each, from the last 64 KiB, without Docker image pull progress),
and the Action emits a `Scrutare review failed` warning annotation naming the
error line: Docker's own `docker: Error` line when the container never started,
otherwise the exception of an uncaught traceback that follows the CLI's last
`scrutare:` line, otherwise that `scrutare:` line. When the 64 KiB tail holds
only part of one long line, none of it is repeated and the log says so. A failed run can follow a delivered or
uncertain POST, so unless the saved run proves otherwise (below) the annotation
does not claim nothing was posted; check the pull request before rerunning. When `GITHUB_STEP_SUMMARY` is set, the same
summary is appended to the job summary. The exit code is unchanged. Repeated
lines are prefixed so the runner cannot read them as workflow commands, and the
value of any credential in the environment (`GH_TOKEN`, `GITHUB_TOKEN`,
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or any variable whose name looks like a
token, key, secret or password) is replaced with `***`, including each line of a
multiline value. Only values of a credible length are redacted, and never a
value or line that is only punctuation: 4 characters for a password, secret,
credential or private variable, 6 for the four names above and other token or key
names, and 8 for a name that reads as a count or limit (`MAX_TOKENS`,
`TOKEN_LIMIT`) or an all-digit value under a token or key name. Without a floor a
placeholder key such as `EMPTY` or a `MAX_TOKENS=5` count would be blanked out
wherever it occurs and make the error unreadable. The tradeoff is deliberate: a
real credential shorter than its floor is shown. Real API keys and tokens are far
longer (GitHub tokens are 40 characters or more), so keep secrets of that kind.
Every line of a multiline credential, such as a PEM key or a JSON document, is
redacted down to 2 characters, so its short last line is too, but a line of
punctuation alone, such as a JSON brace, is not.
Overlapping values are redacted as one span, so no part of either survives.

When the latest saved run shows every persona failed with a provider error and
no run holds a `posting.json`, nothing was posted: the annotation is titled
`Scrutare review not posted` and names a model endpoint problem rather than a
review problem, for
example `all 4 personas failed: provider connection error; check the model
endpoint and key`. A connection that never opened, a 401 or 403, and a 5xx or
overloaded provider are named apart when every persona's nare result record
agrees; otherwise the report says `provider error`. A runtime without nare's
failure record is classified from its error text, where a status counts only in
an explicit status form such as `HTTP 502`, `HTTP Error 503`, `status code 502`,
`Error code: 401` or `Server error '502 Bad Gateway'`, so a count or limit is
never read as one. The diagnosis reads only
`panel.json` (or `fanout.json`) and each session's `stdout.jsonl` inside this
invocation's own `.scrutare/runs`, refusing symlinks and files owned by another
user, and it never repeats provider error text.

## Evidence, costs and posting recovery

A unique `scrutare-<run-id>-<attempt>-<invocation>` artifact retains only this
invocation's raw CLI stdout/stderr and working directory, including hidden
`.scrutare/runs`, sessions, accounting, captured config and posting evidence.
It excludes the config-source checkout, host home and authentication files.
Hidden files are explicitly included, missing files are an error, overwrite is
disabled, and retention is seven days, subject to repository limits. Artifacts
can contain sensitive source, prompts and private provider error detail. Restrict
repository/artifact access appropriately; do not assume an uploaded archive is
secret storage. Credentials passed through environment are not intentionally
saved, but provider output can echo private content. Manifests and unsigned local
receipts prove local consistency, not genuine remote delivery or provider billing.

Budgets are after-turn allowances, not hard spending ceilings. Already admitted
turns may overshoot. Actual usage and overshoot remain recorded without clipping.
OpenAI sessions enable nare `--stream` on validated runtimes 2026.10.4 or newer;
supported 2026.10.0 through 2026.10.3 keep buffered invocation, and Anthropic
invocation is unchanged. Progress is private capture, never candidate findings.
Interrupted streams or missing terminal usage fail without a verdict. Missing
initial findings or uncertain accounting fails the panel; initial sessions
are not retried. One anchor correction can consume remaining live allowance.

For repeated pushes, add job concurrency with a group keyed by repository and PR,
for example `scrutare-${{ github.repository }}-${{ github.event.pull_request.number }}`,
and set `cancel-in-progress: false`. GitHub can replace an older pending run, so
this is not an every-push queue. Avoid canceling a review during posting. The
adapter stops its named container on runner cancellation, but runner shutdown,
forced kill and a request already accepted by GitHub limit what cancellation can
prove. Evidence upload itself is also best effort during cancellation.

An uncertain POST is never automatically retried. Download the archive, inspect
`posting.json`, the exact review payload and captured SHA, then inspect remote
reviews as the recorded bot identity. Resolve whether delivery occurred before
starting any new review. A persistence failure after delivery still fails the
Action; a failed job alone does not prove no remote review exists. See
[posting](posting.md) and [CLI usage](cli.md).

## Hosted release acceptance

The [recorded release acceptance](action-acceptance.md) includes both audited
hosted outcomes. The workflow that ran them triggered on `pull_request_target`
and was removed in #164, after GitHub began restricting that event on public
repositories by default. A fresh hosted acceptance needs a new caller; the
[fixture procedure](../tests/fixtures/action-acceptance/README.md) still lists
the evidence to collect.
