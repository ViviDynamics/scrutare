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
