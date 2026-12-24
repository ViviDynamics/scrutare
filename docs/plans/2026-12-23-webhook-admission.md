# Standing check for webhook admission

Issue #217

## Scope

Run one focused suite on the default branch nightly and on demand. Keep
the pull request triggers and the current separation of credentials.
The check uses only isolated test data and services.

## Assumptions

- A reviewed active criterion names one unfiltered suite.
- Run the suite and inspect the proposed actions before enabling issue
  filing and recording passing revisions on the evidence branch.

## Tasks

- [x] Show that the missing suite and ledger leave the scenario uncovered.
- [x] Exercise the application behaviour in the isolated test environment.
- [x] Verify the ledger plan, schedule, manual trigger and existing PR triggers.
- [x] Rehearse the default branch run and check its findings.

## Rehearsal before activation

On 2026-12-24 at 00:52:32 UTC, the local QARE run finished checking the
proposed ledger and profile in the working tree based on `1454a113f8dc`.
The plan selected only `suite:webhook-admission`. The QA service passed
all four cases, covering signed delivery with redelivery and three rejected
signatures. At 00:53:05 UTC the publisher completed a dry run. It proposed
one pass record for webhook admission and no issue changes. It wrote
nothing to GitHub.

The change enabling live publication was committed to the feature branch
at 00:54:33 UTC in `5a60c09`. The pinned QARE 2026.12.57 repeated the check
on `272b929775ff` with the same plan and four passing cases. The dry run at
06:57 UTC again proposed one pass record and no issue changes.
