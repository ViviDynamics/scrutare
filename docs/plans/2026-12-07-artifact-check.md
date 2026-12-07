# Deterministic check for committed artifacts

Issue #195 (first part)

## Scope

In: a deterministic check, before the panel, that flags changed files that are
binary or whose path looks like generated output or runtime state (databases,
logs, coverage output, caches, environments, build output, operating system
metadata); `findings.artifacts.enabled` (default `true`) and
`findings.artifacts.allow` (default `[]`); one `consistency` finding per flagged
file, attributed to `check:artifacts` and anchored on line 1 of its head side;
the findings listed in the review body; `artifact-check.json` recorded in the run
and recomputed by replay; docs.

Out: cross-reference context for new names (the second part of #195, a separate
change); per-check blocking settings separate from the category policy; content
sniffing beyond the patch's own binary marker.

## Assumptions

- On by default. It spends no tokens, reads only the capture, and posts an
  advisory note, so it needs no measured promotion gate the way a model feature
  does. `enabled: false` restores the earlier review exactly.
- Advisory by default, through the existing category policy: a path rule cannot
  know intent (fixtures, images and fonts are binary and often intended), and a
  repository that wants these to block moves `consistency` into
  `verdict.blocking_categories`.
- Check findings are file level: a binary file has no diff line, and a whole-file
  observation does not belong on one line, so they are listed in the review body
  rather than posted inline. They are anchored on line 1, head side, so a
  labeled-defect scorer that matches a file and line finds them.
- They are kept apart from model findings (`Verdict.checks`): they carry no
  evidence contract, never enter `findings.json`, and never take part in anchor
  correction, assessment or dedupe. `verdict.json` lists them first in
  `findings`, so every reader of the verdict sees them.
- Every strategy installs its verdict from model findings; the dispatcher adds the
  check findings once and reinstalls `verdict.json`. Iterative adds them before it
  hashes the verdict for replies, so the hash names the posted verdict.
- The record holds the patterns used, so replay of an earlier run survives a
  later change to the default list.

## Tasks

- [x] 1. Configuration: `test_artifact_check.py::test_config_defaults_on_with_an_empty_allow_list_and_keeps_default_bytes`.
- [x] 2. Detection, allow list and finding shape: `test_flags_binaries_and_runtime_state_but_not_source_or_deletions`,
  `test_allow_list_exempts_intended_files`, `test_findings_are_file_level_consistency_findings_on_line_one`.
- [x] 3. Verdict keeps check findings apart: `test_a_check_finding_cannot_hide_among_model_findings`.
- [x] 4. Full review of a committed SQLite database, body listing, replay:
  `test_committed_database_is_flagged_posted_in_the_body_and_replays`,
  `test_check_findings_precede_model_findings`, `test_iterative_posts_and_records_the_same_verdict`.
- [x] 5. Blocking by policy, allow and off switch, a review of nothing:
  `test_consistency_as_blocking_requests_changes`, `test_allowed_or_disabled_checks_flag_nothing`,
  `test_a_review_of_nothing_still_lists_a_flagged_file`.
- [x] 6. Replay reports an edited record: `test_replay_reports_an_edited_record`.
- [x] 7. Docs: `docs/findings.md#artifact-check`, `docs/config.md`, `docs/replay.md`.
