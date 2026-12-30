# scrutare under QARE

scrutare is a code review harness: a CLI, a Python API and a GitHub App server
(`scrutare-app`). QARE boots the App server alone, from `compose.qa.yaml`, with
settings that are throwaway values for that stack.

## What the stack serves

The App server listens on the port QARE publishes:

- `GET /healthz` answers 200 with `{"status": "ok"}` while the worker thread is alive.
- `POST /webhook` admits a GitHub webhook. A body whose `X-Hub-Signature-256`
  header does not match it under the webhook secret is refused with 401 and
  `{"error": "invalid webhook signature"}`. The secret in this stack is
  `qa-webhook-secret`; a check that needs a valid signature computes
  `sha256=` and the hex HMAC-SHA256 of the exact body with that secret.
- `GET /api/jobs/<id>` and `POST /api/reviews` need `Authorization: Bearer qa-api-token`,
  and answer 401 without it.
- Any other path answers 404 with `{"error": "route not found"}`.

Prefer an http check for anything the API answers, and the `app` or `pytest`
suite for behaviour the tests cover. `tests/test_app.py` holds the App
server's tests; name a test file or `file::test` as the `pytest` suite's filter.

## Login

There is no browser sign-in. The API authenticates by bearer token and webhooks
by signature, both above.

## Egress

The stack makes no outbound call. The reconcile loop that asks GitHub for
missed webhooks is off, the one listed installation and model origin are
placeholders, and no review is ever queued, so the worker never starts a run
that would reach GitHub or a model.

The GitHub-hosted execute job uses QARE's VM with `execute-vm: block`.
APT first queries the SRV record for `_http._tcp.deb.debian.org`. The VM
resolver records that lookup and returns an empty answer. APT downloads
from `deb.debian.org`, and uv uses `pypi.org` and `files.pythonhosted.org`.
Those are the four names in the build's network record.

QARE imports public images before boot without registry credentials. The QA
build takes the pure Python nare package from a digest-pinned QARE Core image.
It checks the installed wheel's recorded SHA-256 against the release asset,
then repacks the package without the original installer's local files.
The QA build installs it in a fresh Python 3.14 environment with the hashed
dependencies in `.qa/nare-requirements.txt` and checks the version against
`nare.pin`. Scrutare itself builds from this checkout.

The [bump script](../scripts/bump-nare.py) updates the build image and exports
the dependencies from nare's locked commit. The QARE workflow version selects
the runner separately. Updating the QA build image leaves the workflow and
nightly suites unchanged.

## Standing checks on main

Three suites run nightly (`13 5 * * *` UTC) and on manual dispatch
of the QARE workflow on main.

- `webhook-admission` checks that a signed delivery queues one durable job
  even on redelivery. A missing or invalid signature queues no job.
- `draft-reviews` pushes three draft revisions. Marking the draft ready twice
  must produce one review of the last revision, with none while in draft.
- `required-checks` checks that a failed revision stays on hold, including
  after another check event. The next eligible revision gets one review.

The last two suites run the worker against a temporary job store, simulated
GitHub events and a local review recorder. Their JUnit reports include review
counts and whether the worker selected the expected revision.

The ledger selects these suites without a planner. See the workflow's
evidence for the result. QARE records passes on `qa-assets` and updates
one issue per finding until recovery. Change criteria through a
reviewed ledger import.

Only scheduled and manual runs on the default branch can publish findings
and passes. The workflow has no push trigger. It excludes PRs to or from
this repository's `qa-assets` branch. Other PRs run with the main lane
disabled, including PRs from a fork with a branch of the same name.

On PRs, QARE plans up to three criteria together and verifies each
separately. Nare reserves 32,768 of the 262,144 context tokens for reasoning
and the answer. A PR with at least 10,000 additions or 10,000 deletions
reserves 24,576 instead, leaving more room for the verifier's JSON diff.
Line counts approximate prompt size. A very large diff can still leave
criteria unverified.

The planner and verifier omit the generated `.qa/nare-requirements.txt`
alongside QARE's default lockfile exclusions. The full diff stays in the QA
inputs and the build still checks the hashes. The nightly ledger selects
its suite directly.

Use a distinct check for each behavior in the QA stack.

- `suite:webhook-admission` exercises signed delivery, redelivery and
  signature rejection in isolated job stores. Its JUnit report names the
  missing and invalid signature cases separately. Each sends a webhook over
  HTTP, checks for a 401 and finds no queued job. The signed redelivery
  case reopens the store and claims exactly one job.
- The `pytest` filter `tests/test_qare_build.py::test_nightly_and_manual_main_run_webhook_admission_in_qa_and_exclude_qa_assets`
  checks the schedule, manual dispatch, branch restrictions, publication
  settings and the named suite's command in the Compose service. Its JUnit
  report includes the schedule, suite name and branch guard.
- The `pytest` filter `tests/test_qare_build.py::test_rehearse_webhook_suite_from_active_ledger_before_live_findings_and_passes`
  resolves the active ledger entry, runs its exact cases against temporary job
  stores and reports the configured command, pass count and signature rejections
  in JUnit. It makes no GitHub writes. The report also checks the order
  of the original rehearsal, the publisher's dry run and the first PR
  commit with live settings. See the [activation plan](../docs/plans/2026-12-23-webhook-admission.md#rehearsal-before-activation).
