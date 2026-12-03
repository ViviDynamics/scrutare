# Hold reviews for draft pull requests and failing heads

Issue #111

## Scope

In: `github.review_drafts` (default `true`): set to `false`, a draft pull request
gets no review from the CLI, the Action or the App, and `ready_for_review` brings
the first review of the current head. `github.require_checks` (default `[]`) with
`github.checks_timeout_seconds` (default 3600): the App reviews a head only when
every named check run passed, never reviews a head whose named check failed, and
admits a held head again when a `check_suite` completes. A held App job is
recorded with status `held` and a reason. A pending or missing check is checked
again on a fixed interval and ends `checks_timed_out` at the timeout, so no hold
waits forever.

Out: `require_checks` in the CLI and the Action. The Action runs inside the
caller's workflow, which already orders jobs (`needs:`) and has no event to wake
it when a check completes; the CLI has no queue to hold a head in. Both ignore
the setting, and the docs say so. Commit statuses (the older status API) are not
check runs and are not read.

## Assumptions

- Both settings default off, as the issue's acceptance asks: without them every
  installation, workflow and CLI call behaves as before, and the recorded
  configuration keeps its bytes (the new fields are recorded only when set).
- A check run passes when it completed with `success`, `neutral` or `skipped`
  (what GitHub's required status checks accept). Any other conclusion fails it.
  Several latest runs under one name (two workflows with the same job name) must
  all pass.
- A failed head is held, never reviewed. Re-running its failed check is a new
  result: the `check_suite` completion admits the head again, and it is reviewed
  only if every named check now passes.
- Reading check runs needs the App's **Checks: read** permission and the
  **Check suite** event. The worker asks for a token with that permission only
  when `require_checks` is set, so existing installations need no change.
- Only webhook push jobs are held. A performer API request is an explicit ask and
  is never held; a reply job is a reassessment of a head already reviewed.
- A held job does not count against the admission cap, and a new push supersedes
  it like a queued one, so each pull request holds at most one waiting head.

## Tasks

- [x] 1. Configuration: `test_config.py` defaults off, parsing and refusals, and
  the recorded configuration unchanged by default.
- [x] 2. CLI draft hold (`status: held`, exit 5, no run): `test_cli.py`.
- [x] 3. Action reports a held draft (`held` output, no review): `test_action.py`.
- [x] 4. Job store: `held` status, revival by a later event, rechecks, supersede:
  `test_app.py`.
- [x] 5. Worker holds drafts and checks; `check_suite` admission; timeouts and
  missing checks: `test_app.py`, `test_app_worker.py`.
- [x] 6. Docs: `config.md`, `app.md`, `pipeline.md`, `cli.md`.
