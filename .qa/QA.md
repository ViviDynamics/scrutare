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

QARE imports the base images before boot. The QA image copies only the
installed nare environment from a published linux/amd64 Scrutare image
pinned by digest. It builds Scrutare from this checkout. When updating
`nare.pin`, choose an image that carries that release. A mismatch stops the build.

## Standing check on main

The `webhook-admission` suite runs nightly (`13 5 * * *` UTC) and on manual dispatch
of the QARE workflow on main. A valid signed pull request delivery queues one durable job even on redelivery. A missing or invalid webhook signature queues no job.

The ledger selects this suite without a planner. See the workflow's
evidence for the result. QARE records passes on `qa-assets` and updates
one issue per finding until recovery. Change the criterion through a
reviewed ledger import.

Pushes and pull requests targeting `qa-assets` cannot start this workflow.
To check the wiring separately from webhook behaviour, use these `pytest`
suite filters in the QA stack.

- `tests/test_qare_build.py::test_nightly_and_manual_main_runs_use_the_qa_stack_and_exclude_qa_assets`
  checks the caller, trigger restrictions and Compose service.
- `tests/test_qare_build.py::test_rehearse_webhook_suite_from_active_ledger_before_live_findings_and_passes`
  resolves the active ledger entry, runs its exact cases against temporary job
  stores and checks the publishing settings. It makes no GitHub writes.
