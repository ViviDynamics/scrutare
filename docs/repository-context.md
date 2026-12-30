# Immutable repository context

Repository context is opt-in. Findings remain anchored in selected diff hunks;
context include/exclude rules independently control source text available to reviewers.

```yaml
context:
  enabled: true
  related_paths: [src/caller.py, tests/test_caller.py]
  include: []
  exclude: [vendor/**, generated/**]
  max_file_bytes: 65536
  max_total_bytes: 1048576
  max_files: 128
  max_tree_requests: 256
```

`context.line_counts: true` (default `false`) is an opt-in aid for cited line ranges.
Reviewers read captured files as plain unnumbered text and must count lines to cite a
range, and a reviewer that cites one line past the end of a file has its whole
session refused (`line_range_outside_capture`). With the setting on, every manifest
entry carries `line_count` (the last citeable line of a captured file, `null` for an
omission) and the reviewer, assessor and discussion prompts state that `end_line`
may never exceed it. A final newline starts no further line, and only LF separates
lines. The citation validator is unchanged and still refuses any out-of-range
citation; preparation refuses a manifest whose `line_count` disagrees with the
captured bytes or with the setting. The setting does nothing while `context.enabled`
is false, although it is still saved with the configuration. The prompts mention
the bound only with `findings.evidence: v2`, the only mode in which reviewers
cite line ranges; with legacy evidence the manifest alone carries it. With the setting off, manifests, prompts and
saved configuration are byte-identical to earlier releases.

Changed file identities precede sorted explicit related paths. Each candidate is
considered at the captured base then head revision. Includes match repository-relative
paths; excludes win. Related paths are explicit files, not patterns or shell commands.
`github.paths` continues to select findings and comment anchors. A file excluded there
can still supply contextual evidence when context rules allow it. Empty findings
selection still means no findings.

The capture uses GitHub commit/tree/blob API reads at exact SHAs, with the base
repository and fork head repository kept separate. There is no branch, checkout,
clone, source execution, import, or traversal. Missing fork repository identity is
recorded as unavailable head content. Inaccessible objects or transport failures
abort capture instead of silently substituting another revision. The base revision
is GitHub's captured PR base SHA; it is not asserted to be the PR merge-base.

`repository-context/repository-context.json` records identities, selection reasons,
eligibility, hashes, sizes and omissions. Added and deleted sides are absent; renamed
files use the previous path at base and current path at head. Missing files, non-UTF-8
or NUL-containing binary files, symlinks, submodules, directories, excluded paths,
sensitive filenames, and oversized files have explicit omission states. Common secret
filenames (.env, private key files and credential directories at every depth) are excluded before
object content is read. Authentication and session artifacts never enter read roots.

Limits apply to total retained bytes and per-side retained files. Whole files are
omitted rather than presenting partial text as full content. Tree requests are cached
and bounded. Limit omissions set `truncated: true`; reviewers must treat omitted
content as unknown. This is a bounded evidence capture, not a complete repository.

The prepared read root contains an exact copy of the context manifest and its listed
flat text artifacts. Producer-generated artifact names hash the logical path, so
repository paths cannot escape or collide with control artifacts. Copies preserve
UTF-8 bytes and line endings and have no executable permissions. Preparation and
execution revalidate all files; unexpected entries and symlinks are refused. Initial
reviewers, anchor corrections, debate perspectives and chairs share this contract.
Provenance inventories the capture and copies; offline replay audits contextual
integrity without refetching source or invoking a model.

Iterative findings conservatively record every contextual entry as a dependency.
Changed content hashes, object identities or omission states force the original
finding's still-selected hunk to be reassessed, even when its patch is unchanged.
Revision changes alone do not trigger reassessment. The existing round/token limits
still apply; exhausted dependency reassessment escalates. Partial reassessment keeps
unsupported prior blocking findings and marks their dependencies `stale`. A same-head
retry can consume another bounded round; it cannot silently become a complete result.
The saved run records `stale_dependency_findings` and per-entry `dependency_status`.
Same-head capture integrity is checked even when fresh human comments request a rerun.
Child rounds retain the
same frozen source evidence while narrowing comment anchors to reviewed hunks.

These mechanisms do not establish review accuracy. Compare contextual and diff-only
R1 evaluation jobs with equal models, settings and token limits before promotion.

For offline evaluation, `RepositorySnapshot` accepts explicit mappings from
(repository, revision label) to repository-relative paths and frozen bytes. It
constructs real blob/tree object hashes and implements the same bounded object
reads. `capture_repository_context(..., source=client.provenance())` records
`corpus_snapshot` source provenance and a snapshot inventory hash. Synthetic corpus
revision labels do not prove hosted commit authenticity. The evaluator loads source
outside the model root and must keep adjudication labels separate. Hosted captures
record `github` source provenance. The production preparation/strategy interfaces
are the same for both sources.

## Tests and API contracts

Set `context.tests_and_contracts: true` with `context.enabled: true` to look
for supporting files in the exact head revision. The default is off.
Scrutare considers these files after the normal capture. The same context
filters and limits apply. Additional files cannot become comment targets.

* For a selected source like `packages/cart/src/order.py`, the package
  root is the directory before `src`. Without a `src` component, the
  repository root is used. Scrutare checks the source directory and
  conventional package directories such as `test`, `tests`, their `unit`
  subdirectories and `__tests__`. It selects up to six tests across the
  review, preferring exact stem matches like `test_order.py` or
  `order.spec.ts` over shared filename tokens of five or more characters.
* For `packages/<name>/src/` the remaining slots can include tests in other
  packages under `test`, `tests` or `__tests__`. The test stem must match
  the source stem or start with it followed by a dot, dash or underscore.
  For example, `sync-command.test.ts` can cover `sync.ts`. This lookup skips
  stems shorter than four characters and common entry points such as
  `index`, `main` and `__init__`. These files appear as `sibling_test` in
  the manifest and `related_test` in the index. The suggested lines give
  priority to four-word phrases shared with removed lines containing quotes.
* Up to two contracts can be selected from the package or repository
  root and their `docs` and `api` directories. Recognized names include
  `API.md`, `contract.md`, `contracts.md`, `SPEC.md` and OpenAPI or Swagger
  files with a JSON or YAML extension.

Discovery checks at most 24 directories within the shared tree request
budget. It skips links and submodules. Use `context.related_paths` for
other layouts or to guarantee a file is considered earlier at both revisions.
The [targeted example](../examples/self-hosted-targeted.yaml) allows larger
documents by raising the per-file cap to 256 KiB for all files.

Look for `related_test` and `api_contract` in the manifest or compact source
index. The index suggests up to six line numbers in `matches` based on
identifiers shared with the patch for that task. These hints do not count
as reads. Verify the behavior in the captured source. An absent match can
also mean that discovery missed a file or exhausted its budget.

## Cross-reference context for new names

`context.cross_reference` is opt-in (default off) and requires `context.enabled`,
because it searches the same pinned head tree:

```yaml
context:
  enabled: true
  cross_reference:
    enabled: true
    max_names: 12          # new names taken from added lines
    max_files: 6           # unchanged files excerpted, in total
    max_scan_files: 200    # head blobs read while searching
    max_scan_bytes: 4194304
    max_excerpt_lines: 30  # lines quoted per excerpted file
```

A change that adds an environment variable, a configuration key, a packaged file
or a command-line flag is often incomplete in a file it did not touch: a module
that builds child environments from an allowlist, a release script that stages an
older file pattern, a schema list or a documentation table. The diff cannot show
that file, so reviewers are given it.

Names come from added lines of the diff reviewers read (after `github.paths`
filters and generated-file rules, so an excluded lock file adds no names), by
fixed rules. An environment variable is an
upper-case name with an underscore on an added line that reads or sets the
environment (`environ`, `getenv`, `export`, `ENV`, `$NAME`, a quoted name or a
`NAME=` assignment). A configuration key is a mapping key on an added line of a
YAML, TOML, JSON, INI or CFG file that already existed (a new file's keys are its
own schema), and only a specific key: not a common word such as `name`, `jobs`,
`steps`, `uses`, `with` or `path`, and compound (`_`, `-`, `.` or camel case) or
at least ten characters long. Siblings follow the same rule. A packaged file is a path on an added line of
`pyproject.toml`, `setup.cfg`, `setup.py` or `MANIFEST.in`, matched by its base
name without the extension. A command-line flag is a `--long-flag`. A name is new
when no removed or context line of the diff has it. Its siblings are the names of
the same kind nearest to it in the hunk that adds it, at most eight; a name
without siblings is dropped, since nothing would show where its kind is listed.
Names past `max_names` are counted, not kept, and no sibling list is built
for them. The names part of the record never exceeds 48 KiB: later names are counted
instead. A key that ends in a file extension (`config.minimal.yaml`) is a
packaged file, not a configuration key; a dotted key such as `http.backoff` is a
key. A file entry names the names it qualifies for with their kind
(`environment_variable:NODE_USE_ENV_PROXY`), since one spelling can be both an
environment name and a key.

The search lists the head tree with the tree reads context already uses, out of
the same `max_tree_requests` budget and cache: the capture reuses the trees the
search read, and the manifest's `tree_requests` counts both (the record's
`scan.tree_requests` counts the search's own). Directories that share one subtree
are read once, but every directory the search expands counts against the same
budget, and listing stops at 50,000 candidate files. It skips directories of dependencies, build output, caches
and version control, sensitive file names and `context.exclude`, honors
`context.include`, and reads unchanged text files of at most `max_file_bytes`.
Files that share a directory name with a changed file are read first, then
shallower files, then by path; reading stops at `max_scan_files` or
`max_scan_bytes`, and the record says it was truncated. A file qualifies for a
name when it mentions at least two of the name's siblings (one for a packaged
file, or every sibling when there are fewer) and never mentions the name. Files
are ranked by the number of siblings they mention, then by path, and at most
`max_files` are kept. Each keeps the lines that mention a sibling with two lines
either side, merged and cut at `max_excerpt_lines`, each line cut at 200
characters. The record never exceeds 96 KiB: the last-ranked files are dropped
first and counted as `scan.trimmed_files`.

The run records `cross-reference.json`: the settings, the head revision, the
names with their siblings, how many names the limit left out, the scan's counts
and status (`complete`, `truncated`, `no_names` or `unavailable` for a fork
without a head repository) and each excerpted file with its blob and content
hashes. The excerpted files join the context candidates with reason
`cross_reference`, so they are captured whole at both revisions (subject to the
usual limits) and reviewers may read and cite them. Preparation validates the
whole record before copying it into the read root: unknown keys anywhere are
refused; the settings and head revision must match the capture; the names are
recomputed from the reviewed diff; the scan's counts must fit the configured caps
and agree with its status; and each excerpted file's entry (the names it
qualifies for, the siblings found, the excerpt and whether it was cut) is
recomputed from the captured head content, in rank order. A record that disagrees
is refused. What the search read but did not keep cannot be recomputed offline;
the record keeps only its counts. When context limits leave an excerpted file
out, its entry cannot be recomputed, so the read root copy withholds the excerpt:
`excerpt` is empty and `excerpt_withheld` names the omission. An iterative round keeps the parent's
record with its context.

Reviewers are told to check whether each excerpted file must also handle the new
name and, if it must and does not, to report it anchored on the added line that
introduces the name, naming the unchanged file. A listed file is a lead, not
proof: many sibling lists rightly omit a new name. It is off by default because,
like the rest of repository context, it costs tokens and API reads and its
benefit is a hypothesis to measure before any default changes.
