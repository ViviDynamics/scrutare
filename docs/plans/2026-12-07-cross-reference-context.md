# Cross-reference context for new names

Issue #195 (second part)

## Scope

In: opt-in `context.cross_reference` settings; deterministic extraction of new
environment variables, configuration keys, packaged files and command-line flags
from added diff lines, each with the sibling names in its hunk; a bounded search
of the pinned head tree for unchanged files that mention the siblings and not the
new name; `cross-reference.json` with names, scan counts and bounded excerpts;
excerpted files captured whole as repository-context candidates; the record in the
read root with a reviewer instruction; validation in preparation; docs.

Out: the committed-artifact check (first part, separate change); batching blob
reads (each read is one API call, so the scan cap stays modest); language-aware
parsing; a measured comparison, which belongs to the bench and #51.

## Assumptions

- Off by default and only with `context.enabled`: it spends tokens and API reads,
  and like the rest of repository context its quality benefit is to be measured
  before any default changes.
- Simple fixed rules are enough to start, as long as they are deterministic and
  inspectable; a name with no sibling in its hunk is dropped, since there is
  nothing to search for.
- The search reuses the repository context object reads (`get_commit`,
  `get_tree`, `get_blob`), so it works with a corpus snapshot as well as GitHub,
  and is bounded by `max_tree_requests`, `max_file_bytes` and its own caps.
- Excerpted files become context candidates, so under evidence v2 a reviewer can
  cite them; findings still anchor on diff lines, on the added line that
  introduces the name.
- Preparation can recompute the names from the diff and check excerpts against
  captured content, but not repeat the search (non-matching files are not kept);
  the record keeps the scan's counts instead.

## Tasks

- [x] 1. Settings: `test_cross_reference.py::test_settings_are_off_by_default_and_require_context`.
- [x] 2. Name extraction: `test_extracts_flags_and_configuration_keys_with_their_siblings`.
- [x] 3. Scenario: new force-included file vs a release script's older staging glob:
  `test_new_force_included_file_points_at_the_release_staging_glob`.
- [x] 4. Scenario: new environment variable vs two unchanged allowlist modules:
  `test_new_environment_variable_points_at_both_unchanged_allowlists`.
- [x] 5. Scenario: a committed SQLite database has no new name (the artifact check's
  case): `test_committed_database_has_no_new_name`.
- [x] 6. Bounds and validation: `test_bounds_cap_files_lines_and_scanning`,
  `test_preparation_refuses_an_edited_excerpt`.
- [x] 7. Panel and iterative read roots: `test_reviewers_read_the_record_in_every_strategy`.
- [x] 8. Docs: `docs/repository-context.md#cross-reference-context-for-new-names`.
