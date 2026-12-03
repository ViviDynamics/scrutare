# Exclude generated, vendored and lock files by default

Issue #113

## Scope

In: a longer default `github.paths.exclude` (lock files, `**/vendor/**`,
`**/node_modules/**`, minified bundles, snapshots); a default-on
`github.paths.exclude_generated` that reads the head's root `.gitattributes` once
per review and leaves out `linguist-generated` files; every excluded file, its
reason and its changed-line count in `effective-files.json`; the posted summary
listing them grouped by reason; a review with no file left that runs no session,
records `noop.json` and posts a COMMENT that is not an approval; docs for keeping
the defaults while adding to them.

Out: nested `.gitattributes` files (only the root one is read); quoted
gitattributes patterns; a way to name the default list from configuration (an
explicit list replaces it, as it always has).

## Assumptions

- The issue's title and scope ask for new defaults, so the longer list and
  generated detection are on by default. The delivery note that new behavior
  stays opt-in until #51 covers review-quality features (context, procedures,
  routing); a filter that removes inputs is revertible by configuration:
  `exclude: ["docs/**", "*.md"]` and `exclude_generated: false` restore the old
  selection exactly.
- `vendor/**` and `node_modules/**` are written `**/vendor/**` and
  `**/node_modules/**`, since a slash pattern otherwise matches only at the root.
- A review of nothing keeps the code-derived verdict of no findings (`approve`,
  `no_blocking_findings`), so the CLI, Action and App result contracts are
  unchanged, but posts a COMMENT: nothing was read, so nothing is approved.
- The head's `.gitattributes` is read from the base repository, which holds
  every pull request's head commit.

## Tasks

- [x] 1. Default exclude list and `exclude_generated`: `test_config.py` default and
  replacement tests, `test_path_filters.py` defaults test.
- [x] 2. Exclusion reasons, changed-line counts and gitattributes rules:
  `test_path_filters.py` reason, rules and generated selection tests.
- [x] 3. Capture `.gitattributes` and record exclusions in the manifest:
  `test_ingestion.py` capture tests, `test_review_inputs.py` manifest tests.
- [x] 4. Summary lists excluded paths by reason; nothing-reviewed is a COMMENT:
  `test_review_payload.py` summary, escaping and no-op tests.
- [x] 5. A lock-only diff is a no-op review with no session, and replays:
  `test_review_run.py::test_lock_only_diff_is_a_noop_review`.
- [x] 6. Docs: `test_path_filters.py::test_docs_list_every_default_exclude_and_how_to_extend_them`.
