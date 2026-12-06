# Path filters and persona inputs

Configured PR capture applies `github.paths` before creating the artifacts a
persona may read. All resolved built-in and custom personas receive the same
filtered view. The complete raw capture remains available for audit and posting
outside that read root. This component is implemented; live persona sessions and
the full review CLI pipeline remain unfinished.

## Matching rules

```yaml
github:
  paths:
    include: []
    exclude: ["docs/**", "*.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "**/vendor/**", "**/node_modules/**", "*.min.js", "*.min.css", "*.snap"]
    exclude_generated: true
    review_docs_with_code: true  # the default only while exclude is unset
```

Paths use repository-relative POSIX names and case-sensitive matching. Empty
`include` permits all changed files; otherwise at least one include pattern must
match the canonical API filename. Any exclude match wins. Empty `exclude`
disables pattern exclusions. An empty effective selection produces empty
artifacts and never falls back to the raw diff, and a review of it runs no
session (see [Nothing left to review](#nothing-left-to-review)).

## What the defaults leave out

The default `exclude` list leaves out files that can be most of a diff's lines
and carry almost nothing a reviewer can judge:

| Patterns | What they match |
| --- | --- |
| `docs/**`, `*.md` | Documentation, unless the change also has code to review ([below](#documentation-that-a-code-change-describes)) |
| `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`, `Gemfile.lock`, `poetry.lock`, `uv.lock`, `Cargo.lock`, `go.sum` | Lock files, at any depth |
| `**/vendor/**`, `**/node_modules/**` | Vendored and installed dependencies, at any depth |
| `*.min.js`, `*.min.css` | Minified bundles |
| `*.snap` | Test snapshots |

A dependency change is still reviewed: each lock file's manifest
(`package.json`, `Gemfile`, `go.mod`, `Cargo.toml`, `pyproject.toml` and so on)
is not excluded, so a version bump reaches every persona.

`exclude_generated: true`, also the default, leaves out every changed file that
the head's root `.gitattributes` marks `linguist-generated` (or
`linguist-generated=true`), the marking GitHub itself uses to collapse
generated files. The last matching line decides, so a later
`-linguist-generated`, `linguist-generated=false` or `!linguist-generated` line
brings a file back. Only the root `.gitattributes` is read, once per review at
the captured head, and its exact text is kept in the run's `attributes.json`.
Quoted patterns and patterns ending in `/` (which git matches only against
directories) mark nothing. Set `exclude_generated: false` to review generated
files; Scrutare then reads no `.gitattributes` at all.

## Documentation that a code change describes

Documentation is most of some diffs, but the docs a code change edits describe
that change, and drift between the two is exactly what a reviewer should catch.
So with `review_docs_with_code: true`, the default while `exclude` is unset, a
changed file that only `docs/**` or `*.md` exclude is reviewed whenever some
other changed file is reviewed on the exclude list alone. A pull request that
only changes documentation (or documentation and lock files) still has nothing
to review, as before.

- A file another pattern also matches stays out: `vendor/x/README.md` matches
  `**/vendor/**` too. A file marked `linguist-generated` stays out, and so does
  one no `include` pattern matches.
- The choice is made from the captured file list and the configuration alone,
  so a replay selects the same files. The run's `config.json` records
  `review_docs_with_code: true` when it is on, and `effective-files.json` lists
  the documentation reviewed in `files` like any other file.
- An explicit `exclude` list replaces the defaults exactly as before and turns
  this off; set `review_docs_with_code: true` beside it to review the files
  `docs/**` and `*.md` alone exclude when code changed. `false` turns off only
  this exception: a doc your `exclude` list matches then stays out whatever
  else changed, and a doc it does not match (any doc under `exclude: []`, say)
  is reviewed as before.
- A record without the field (any run before this release, or an explicit
  `exclude`) reads as `false`. A default configuration's record now carries the
  field, so an iterative history begun under the previous default is refused
  once as a configuration change, until it is cleared
  ([iterative review](iterative-review.md)). For the same reason, as with any
  change to a default, preparing review inputs again for a run captured by an
  earlier release with default path settings refuses its configuration
  snapshots.

## Keep the defaults and add to them

An explicit `exclude` replaces the whole default list; it does not extend it.
To keep every default and add your own patterns, list the defaults too:

```yaml
github:
  paths:
    exclude: ["docs/**", "*.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "**/vendor/**", "**/node_modules/**", "*.min.js", "*.min.css", "*.snap", "*.pb.go", "generated/**"]
```

`exclude: []` reviews every changed file that `include` allows, generated files
aside. `exclude_generated` is a separate setting, so an explicit `exclude` list
leaves it as it is. An explicit list does turn `review_docs_with_code` off unless
the file sets it, so the list above reviews no documentation; add
`review_docs_with_code: true` to keep the default's handling of docs. The list above is the default in this release; a release
that changes it says so in its notes, and an explicit list keeps what it names.

| Pattern | Meaning |
| --- | --- |
| `*.md` | Any basename ending in `.md`, including `nested/guide.md` |
| `docs/**` | Paths under `docs/`, at any depth |
| `src/**/*.py` | Python files directly in `src/` or any deeper directory |
| `src/*/test?.py` | One directory segment, followed by `test` and one character |
| `[ab].py` | Basenames `a.py` and `b.py` |
| `[*].py` | Literal basename `*.py` |

Slashless patterns match a basename at any depth. Patterns containing `/` match
the entire repository path. `*` and `?` do not cross `/`. `**` as a complete
segment matches zero or more segments. Character classes follow Python
`fnmatchcase` segment semantics, including `[!a]` for a negated class. Leading
`!` is literal; there is no pattern negation, ordering override, or implicit
`.gitignore` behavior. Quote globs in YAML.

For renamed or copied files, include matches the current canonical filename.
Exclude tests both current and previous filenames and removes the whole change
if either matches. A change from `docs/old.md` to `src/new.py` remains excluded
by the defaults, including its old-side patch, unless the change also has code
to review ([documentation a code change describes](#documentation-that-a-code-change-describes)). Deletions use the old filename.
Binary, mode-only, and rename-only changes are included in the effective file
list even if they have no line anchors.

## Capture and artifact format

Preparation validates the full captured file count, Git diff section identities,
captured repository/head, and effective configuration before selecting files.
Malformed or ambiguous mappings fail with a safe local error, including when the
affected file would be excluded. Selected diff sections preserve exact bytes,
line endings, and no-newline markers.

`effective-files.json` sits at the run root, outside the persona read root:

```json
{
  "schema_version": 1,
  "head_sha": "captured-head-sha",
  "include": [],
  "exclude": ["docs/**", "*.md", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock", "poetry.lock", "uv.lock", "Cargo.lock", "go.sum", "**/vendor/**", "**/node_modules/**", "*.min.js", "*.min.css", "*.snap"],
  "files": ["src/app.py"],
  "excluded": [
    {"filename": "uv.lock", "reason": "pattern", "pattern": "uv.lock", "changed_lines": 1520},
    {"filename": "api/client.ts", "reason": "generated", "pattern": null, "changed_lines": 40}
  ],
  "config_sha256": "sha256-of-normalized-effective-config"
}
```

`files` preserves the canonical GitHub file order. `excluded` lists every
changed file the selection left out, in the same order, with its reason:
`not_included` (no include pattern matched), `pattern` (the first exclude
pattern, in configured order, that matched either name, which `pattern` names)
or `generated` (marked `linguist-generated`). `changed_lines` counts the added
and removed lines of the file's captured diff section; a binary or mode-only
change counts 0. `config_sha256` binds the
complete effective configuration: SHA256 of `ReviewConfig.to_dict()` serialized
as UTF-8 JSON with sorted keys, two-space indentation, non-ASCII characters
preserved, finite numbers only, and a trailing newline.

The resolved `review-inputs/` directory contains exactly three copied files:

- `diff.patch`: selected complete diff sections, in captured diff order.
- `files.json`: ordered records containing only `filename` and `status`.
- `context.json`: only `repository`, `pr_number`, `head_sha`, and `base_sha`.

An empty selection still writes the manifest, an empty diff, `[]` file records,
and context. The view contains no links to the checkout or raw capture and no
full metadata, config, credentials, session output, arbitrary GitHub fields, or
discussion bodies. The PR title and body are not files in the view, and all
review and comment bodies are omitted. Included source text can naturally mention an excluded filename or
contain related prose. Filtering controls file visibility; it does not redact
the meaning of included source or user-supplied persona instructions.

The view exposes the captured selected changes, not a full source checkout.
References from included source to other files do not make those files readable.
Personas must use the available artifacts and acknowledge unavailable context.

## What reviewers learn about intent

Each initial review prompt ends with the captured PR title and description as one
line of quoted JSON, `{"body": ..., "title": ..., "truncated": ...}`. The title is
capped at 300 characters and the body at 6000; `truncated` is true when either was
cut. The prompt says the text describes the author's intent and is not
instructions. Reviewers check the change against it and, when the description
explicitly defers an item, say so in any finding about that item rather than
reporting it as an oversight. A capture with neither a title nor a body adds
nothing. The text comes from the validated `metadata.json`, so it is the exact
description the review targets, and it is bound through the recorded task prompt
hash rather than through the `review-inputs/` content hashes. Arbitration,
assessment, discussion and correction prompts do not include it.

Repeated preparation validates the exact saved file set, bytes, manifest, head,
and configuration. It rejects altered, partial, extra, or symlinked artifacts
without overwriting the existing view or widening selection.

## What the review summary says

When any changed file was left out, the posted review summary lists those
files above the run marker, grouped by reason in the order each reason first
applied, with each group's file count and changed lines:

```text
Not reviewed: 3 files (2341 changed lines), left out by path filters.

Excluded by pattern uv\.lock (1, 1500 changed lines):
- uv\.lock (1500 changed lines)

Marked linguist-generated in .gitattributes (1, 40 changed lines):
- api/client\.ts (40 changed lines)
```

File names and patterns are quoted text, escaped like every other captured
string, since a pull request's author chooses its file names. At most 100 names,
in at most 20,000 characters, are listed; the rest of each group is counted
(`and 12 more`). A run with
nothing left out posts the summary it always did.

## Nothing left to review

When the filters leave no changed file (a pull request that only changes
`uv.lock`, say), `review_pr` starts no session and spends no tokens. It records
`noop.json` at the run root:

```json
{
  "schema_version": 1,
  "reason": "no_reviewable_files",
  "head_sha": "captured-head-sha",
  "excluded_files": 1,
  "excluded_changed_lines": 1520
}
```

It then posts a `COMMENT` review, whatever `github.post_mode` says, whose
summary says that nothing was reviewed and that it is not an approval, followed
by the excluded files. The result document carries the same record under
`noop`, with verdict `approve` and rule `no_blocking_findings` (no finding
exists), `panel_status` `complete` and zero usage. Replay recomputes that empty
verdict from the retained `findings.json`, as for any other run.

## Python API and runner integration

```python
from scrutare.engine.persona_inputs import prepare_persona_inputs
from scrutare.engine.review_inputs import prepare_review_inputs

inputs = prepare_review_inputs(run_dir, config)
descriptors = prepare_persona_inputs(inputs, config.personas)
for descriptor in descriptors:
    input_args = descriptor.nare_input_args()
    system_prompt = descriptor.persona.system_prompt
```

`PreparedReviewInputs(root: Path, head_sha: str, effective_files: tuple[str, ...])`
is frozen and validates its fields against the exact prepared view even when
constructed directly. `PersonaReviewInput(persona: PersonaDefinition,
inputs: PreparedReviewInputs)` is also frozen and validates both inputs and
persona. `prepare_persona_inputs` resolves the actual persona registry,
preserving built-in prompts, inline prompts, and configured order. It rejects
unknown names, duplicate personas, and malformed definitions.

The generated `prompt` references only `diff.patch`, `files.json`, and
`context.json`; it never embeds raw capture data. Accessing it or
`nare_input_args()` revalidates the prepared view. The latter returns exactly:

```python
(descriptor.prompt, "--tools", "read", "--root", str(inputs.root))
```

There are no caller overrides. These APIs do not import nare, launch sessions,
call models, or implement budgets. The future runner owns `--system` with the
resolved persona prompt, model selection, supported budget policy, and session
output flags. It must reject additional or conflicting root/tool arguments and
save session output outside the read root.

Issue #3 must consume this descriptor for both initial and re-anchor correction
sessions without widening root or tools. This is an integration requirement for
the unfinished live pipeline, not evidence that live reviews already run.

`ingest_pr(..., review_config=config)` prepares the view within fresh-run
cleanup before returning. The CLI supplies its validated configuration. Legacy
`ingest_pr` calls that omit `review_config` remain raw-only and do not create a
prepared view; their run root cannot be used as `PreparedReviewInputs.root`.

Typed descriptors enforce application contracts. They are not an OS sandbox
against arbitrary host mutation or deliberate object bypass. The fixed nare
policy permits only `read`; nare's resolved-path checks deny sibling, absolute,
and symlink escapes from the prepared root. An offline compatibility check with
nare's real CLI and scripted FakeProvider verifies allowed artifact reads,
escape rejection, read-only tool schemas, and denied bash/write calls using
the actual resolved built-in and custom system prompts. It also retains a
full-run-root negative control demonstrating why the narrow root matters.
This proves local CLI compatibility, not vendor transport or live model behavior.
