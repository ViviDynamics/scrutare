# Debounce push bursts and stop reviews of superseded heads

Issue #112

## Scope

In: `github.quiet_seconds` (default 0): the App starts a push's review only once
the pull request has had no newer push for that long. `github.stop_superseded`
(default `false`): the App stops a running review when a newer push of the same
pull request is queued, before the review posts anything, records the job
`superseded` with the run's timing, and reviews the newer head. Under
`strategy: iterative` a stopped review gives back its round and leaves the
findings pool untouched. Recovery and replay treat a stopped run as an
interrupted one.

Out: the CLI and the Action. A CLI call reviews when it is run, and a workflow
already has `concurrency` to queue or cancel its own runs.

## Assumptions

- The issue asks for a quiet period defaulting to zero and for both behaviours
  to be configurable. The delivery note keeps new behaviour opt-in until #51,
  so stopping is off by default too.
- Both are repository settings, read by the worker from the default-branch
  configuration like every other setting. The quiet period is measured from the
  push's admission: a newer push supersedes the waiting job and restarts it.
- A stop is an interruption the CLI is told about: the worker writes the job's
  stop file (`SCRUTARE_STOP_FILE`) and sends SIGINT, as at the job deadline. The
  CLI then exits 3 (superseded) instead of 130, and the iterative history
  restores the snapshot taken just before its round was reserved, under the pull
  request's lock. Any other interruption keeps its round, as before.
- A review that began posting is never stopped, and a stop that lands as a POST
  starts is an interruption, so an uncertain delivery is never hidden.
- The usage a stopped review spent is the run's `timing` (session tokens) in the
  job record, plus each session's own record, as for an interrupted run.

## Tasks

- [x] 1. Configuration: `test_config.py` defaults off, parsing, refusals.
- [x] 2. Quiet period in the worker: `test_app.py` burst produces one review.
- [x] 3. CLI and iterative stop: `test_cli.py` exit 3, `test_iterative.py` no
  round consumed, no partial pool, plain interruption unchanged.
- [x] 4. Worker stop: watcher, `newer_push`, `WorkerProcess.interrupt`, recovery:
  `test_app.py`, `test_app_http.py`.
- [x] 5. Replay of a stopped run equals an interrupted one: `test_cli.py`.
- [x] 6. Docs: `config.md`, `app.md`, `cli.md`, threat model.
