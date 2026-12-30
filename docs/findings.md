# Findings pipeline

`scrutare.findings` provides pure Python functions for parsing findings and
diffs, verifying anchors, finalizing one supplied correction round, and
deduplicating the survivors, then deriving a verdict from configured categories.
Its frozen data classes validate direct construction as well as wire input.
Derivation and serialization perform no I/O or model calls. The separate
`write_verdict` helper persists an artifact in an existing run directory.
Model sessions, collection, and posting remain later stages.
The design authority is [SPEC.md](SPEC.md).

## Input and attribution

Call `parse_finding(data, persona="security")` with a mapping containing only
these fields:

| Field | Accepted value |
| --- | --- |
| `file` | Nonempty repository-relative Git/POSIX path without empty, `.` or `..` components, a leading `/`, or NUL |
| `line` | Positive integer; booleans are rejected |
| `side` | Optional `LEFT` or `RIGHT`; defaults to `RIGHT` |
| `category` | One of `scrutare.config.CATEGORIES`: correctness, security, regression, style, consistency, docs |
| `problem` | Nonempty text describing the observation |
| `reason` | Nonempty text explaining its impact |

`problem` and `reason` must contain non-whitespace text and are preserved exactly.
The nonempty `persona` argument is caller-owned attribution, such as the name of
the session that produced the mapping. A model cannot supply `persona`, severity,
approval, or verdict fields. Unknown fields and malformed values raise
`FindingError` with field diagnostics that omit untrusted values.

## Diff sides and paths

`parse_diff(diff)` accepts unified Git patch bytes or text from the established
UTF-8 captured GitHub diff contract and returns a `frozenset[Anchor]`. Raw bytes
must be UTF-8, and Git-quoted filenames must decode as UTF-8. Malformed or
unsupported encodings raise `FindingError`. Only lines present in hunks are
anchors. `RIGHT` uses new-file line numbers for additions and context; `LEFT` uses old-file line numbers for
deletions and context. The side is part of anchor identity, so an added line
cannot validate a `LEFT` finding merely because its number matches.

Paths compare exactly after Git filename decoding. Use the new path on both
sides of modified or renamed files, and the old path for deleted files. Paths
follow Git/POSIX semantics: backslashes are filename characters, not directory
separators. Spaces, Unicode, and Git-quoted filename characters are retained.
Binary and metadata-only changes contribute no anchors; unchanged files do not
appear in the index. Invalid paths, malformed hunk counts, and unsupported
combined diffs raise `FindingError` rather than accepting uncertain anchors.

## One correction round

`check_anchors(findings, anchors)` captures the immutable index and caller order.
Its `accepted` tuple contains valid findings, and `reanchor_requests` contains
each distinct invalid original once. The caller can obtain replacement anchors
externally and supply `ReanchorCorrection(original, anchor)` values to
`finish_reanchor(check, corrections)`.

A correction changes only the anchor. Category, problem, reason, and persona
remain those of the original. Corrections must name requested originals and
there can be at most one per equal original; corrections for accepted or unknown
findings and repeated corrections raise `FindingError`. Equal duplicate input
occurrences share a correction but retain all their source occurrences.

`finish_reanchor` checks replacements against the captured index and returns a
terminal `VerificationResult`. Missing corrections drop with `missing_correction`;
still-invalid replacements drop with `invalid_correction`. `dropped` entries
carry the original finding and a fixed reason. There is no further request or
internal retry. The caller supplies the single correction round; these functions
do not invoke a model or callback.

## Lossless dedupe and artifact data

Pass `VerificationResult.accepted` to `dedupe_findings`. It groups only exact
anchors plus whitespace-normalized problem text (`" ".join(problem.split())`).
Case, punctuation, and wording remain significant. By default there is no fuzzy or
semantic merge; see concurring grouping below. Group order follows the first occurrence, the first problem text remains
unchanged, and every input finding remains in the group's `sources` tuple in
input order, including equal duplicates.

### Concurring grouping (panel)

`dedupe_findings(findings, grouping="concurring_v5")` also merges one claim that
independent personas raised in their own words. The panel strategy uses it; debate,
iterative and the focused discussion keep exact grouping. Two findings concur when
they share file and side, sit at most `CONCURRING_LINE_WINDOW` (3) lines apart, one
problem's words contain the other's, the added words include no negation (`not`,
`no`, `never`, `without`, `missing` and similar), and the Jaccard similarity reaches
`CONCURRING_SIMILARITY` (0.6). Words are lowercased, common stopwords dropped, and a
few plural or tense endings trimmed; a hyphenated word counts as its parts, so
"operator-default" reads as "operator default". Equal anchors with equal normalized
problems always concur. The rule is deliberately strict: a missed merge costs one extra
comment, a wrong merge would hide a defect. Containment means one swapped word keeps
two claims apart on anchors a few lines apart: "null check on the user lookup" and
"null check on the order lookup", or "liveness probe" and "readiness probe" stay
separate findings.

On an identical anchor (same file, side and line) containment is not required:
two personas describing the same code paraphrase each other, so a Jaccard
similarity of at least `PARAPHRASE_SIMILARITY` (0.75) merges on its own, provided
neither problem has a negation the other lacks and the two are not opposed (see
below). Negations are read before endings are trimmed (so `unless` counts), on this
path and the containment path alike. "Reject null operator defaults when
the captured strategy is absent" and "Reject null operator-default metadata when
strategy is absent" on the same line merge. The threshold is where one swapped word
among seven content words lands, so one swapped word among six (0.71) still keeps
"null check on the user lookup result" and "... order lookup result" apart on the
same line. The trade-off: a longer claim that differs in one word, such as "retry
count is never reset after a successful request" against "retry delay ...", does
merge on an identical anchor. The posted comment still shows each source's own
wording, so neither claim is hidden. Anchors a few lines apart keep the containment
rule.

A claim and its opposite usually differ by one antonym rather than a negation word,
so similarity alone would merge them. Under `concurring_v3` two problems never concur,
on either path, when:

- one has a negation the other lacks: `not`, `no`, `never`, `without`, `nor`,
  `unless`, `neither`, `none`, `nobody`, `nothing`, `nowhere`, `absent`, `missing`,
  `lacks` and `fails` (with their other endings, so `misses` and `failed` count), and a
  standalone `non`, so the hyphenated "non-nullable" against "nullable" counts;
- both name numbers and the numbers differ, sign included ("30 seconds" against
  "300 seconds", or `-1` against `1`);
- the words one has and the other lacks form a known polarity pair: before/after,
  low/high, min/max, minimum/maximum, enable/disable, allow/deny, add/remove,
  open/close, start/stop, all/none, either/neither, encode/decode, read/write,
  first/last, more/less, greater/less and similar (`_POLARITY_PAIRS`), matched with
  their regular endings (so allows/denied and started/stopped count) and the
  irregular forms in `_IRREGULAR` (written, hidden, forbidden, shown, began);
- one word is the other behind a negating prefix: escaped/unescaped, valid/invalid,
  secure/insecure, allowed/disallowed, used/unused (`un`, `dis`, `non`, `in`, `im`,
  `ir`, `il`, each only on a word long enough that "inline" against "line" does not
  count).

Contractions are read as their words, with or without the apostrophe, so `can't`,
`cant` and `cannot` all read as "can not", and `doesnt` as "does not". "Lock is
released before the write completes" and "... after ..." on the same line, or "None
of the callers handle the error" and "All of the callers ...", stay separate findings.
The guard only blocks merges, so its cost is an occasional extra comment.

The current rule also compares the sequence of comparison operators before
merging similar wording. For example, `count < limit` and `count >= limit`
stay separate even with identical anchors or shared citations. This guard
also separates a claim written with a symbol from one written out in words.

#### Evidence-linked anchors

Personas often anchor one claim in different places: the helper that builds a
field in one file and the guard that skips it in another, a loop's closing brace
and the `if` one line below, or lines 83 and 88 of one function. Under
`concurring_v4` and `concurring_v5` two findings on the same side whose anchors are farther apart,
even in different files, also concur when their evidence links the anchors and
one problem's words contain the other's at `CONCURRING_SIMILARITY` (the
containment rule above, opposite-claim guard included). The looser paraphrase rule
stays for identical anchors only: a citation of an enclosing function would
otherwise let "null check on the user lookup result" at line 83 merge with "... order
lookup result" at line 110. Evidence links the anchors when, counting only v2
citations the mechanical check did not refute and that span fewer than
`LINKED_CITATION_SPAN` (40) lines:

- one finding cites a range that contains the other's anchor (same path, and a
  `head` citation for a `RIGHT` anchor or a `base` citation for a `LEFT` one); or
- every citation of each finding overlaps a citation of the other (same path and
  side). One overlapping pair is not enough, and a finding with a citation too long
  to link never links this way, since that citation is evidence the other lacks.

Citing the same file in disjoint places is no link, so the same wording in two
functions stays two findings when their citations stay inside each function. Nor is
a shared helper: two call sites that both cite the helper they call, each also
citing its own lines (in the same file or another), stay two findings. The span limit counts both endpoints, so a
citation of lines 1 to 40 links nothing. Dedupe does not know file lengths, so a
citation of an entire file shorter than 40 lines still links: two claims in such a
file can merge when one's words contain the other's, and the posted comment then
shows each source's wording and line. Paths compare as written, so a `base`
citation of a renamed file's old path does not link a `LEFT` anchor on its new path.

Grouping is a heuristic. A paraphrase on another line can stay separate even
when the evidence links it. Findings without v2 evidence cannot use evidence
links. Every pair in a group must concur, directly or through linked evidence.

The best-evidenced source leads the group and supplies the posted anchor. Every
source keeps its wording, and a source anchored elsewhere shows its line, and its
file when that differs, in the posted comment.

`grouping="concurring_v4"` omits the comparison operator check.
`grouping="concurring_v3"` also omits evidence links,
`grouping="concurring_v2"` also lacks the opposite-claim guard and reads
contractions as written, and `grouping="concurring"` also lacks the identical-anchor
path. All four stay so that replay of a verdict recorded with them regroups exactly
as it was grouped.

Grouping uses complete linkage: a finding joins the first group whose every member
it concurs with, so a chain of small steps cannot merge two different claims. The
best-evidenced source (the most captured citations, the earliest on a tie) supplies
the group's anchor and problem. Sources stay in input order. Every source is still kept, so `personas` names
every concurring persona and any blocking source still blocks. Grouping the
flattened sources again reproduces the groups exactly, which is what lets replay
recompute them. Pass the same rule to the verdict, so it records
`"grouping": "concurring_v5"` (absent for exact grouping, so earlier verdicts keep
their bytes) and replay regroups the same way:

```python
groups = dedupe_findings(result.accepted, grouping="concurring_v5")
verdict = derive_verdict(groups, config.verdict, grouping="concurring_v5")
```

The posted comment adds a `Raised by` line when more than one persona concurs and
shows each source's own wording and line when they differ, and `Findings: N`
counts the group once.

`MergedFinding(anchor, problem, sources, grouping="exact")` is frozen and validates
a nonempty tuple of findings with matching anchors and normalized problems; with
`grouping="concurring"`, `"concurring_v2"` or `"concurring_v3"` each source must instead concur with the
group's anchor and problem under that rule. With `"concurring_v4"` or `"concurring_v5"` each source must
concur with the lead source, the one whose anchor and problem the group carries. Replay parses recorded groups with the grouping their verdict records, so
an exact artifact keeps the strict check. Its `categories`
tuple includes every source category in `CATEGORIES` order; `personas` and
`reasons` contain unique exact values in first-seen order. An advisory duplicate
cannot erase a correctness, security, or regression category. Dedupe does not
choose a category winner or compute a verdict.

`to_dict()` returns fresh JSON-compatible artifact data with `file`, `line`,
`side`, `problem`, `categories`, `personas`, `reasons`, and `sources`. Each source
contains its own `file`, `line`, `side`, `category`, `problem`, `reason`, and
caller-owned `persona`. These are output artifact fields, not accepted model
wire fields. Lists and source dictionaries are recreated on every call, so a
caller can prepare a future artifact without mutating the merged finding.

## Verdict derivation and persistence

Call `derive_verdict(merged, config.verdict)` with deduplicated, verified
survivors and a `VerdictSettings` policy. This API accepts verified survivors;
it does not verify anchors or reanchor findings itself. It snapshots the input
in a frozen `Verdict`, retaining every merged group and source in caller order.
Models cannot supply a verdict or classification policy.

Any source category in `blocking_categories` makes the verdict
`changes_requested`, with rule `any_blocking_finding`. Otherwise the verdict is
`approve`, with rule `no_blocking_findings`, including when no findings survive.
Advisory-only groups remain in the artifact and never block. A merged advisory
source cannot erase a blocking source.

By default, correctness, security, and regression block; style, consistency,
and docs are advisory. The configured blocking and advisory categories must
partition exactly `scrutare.config.CATEGORIES`, without overlap or missing
categories. `VerdictSettings` validates this for programmatic construction as
well as loaded configuration. Reclassification follows the supplied policy,
so the same verified evidence can produce a different verdict. The
[replay CLI](replay.md) recomputes from captured source evidence and policy.

`Verdict.to_dict()` returns fresh artifact data with these fields:

| Field | Value |
| --- | --- |
| `schema_version` | `1` |
| `verdict` | `approve` or `changes_requested` |
| `rule` | `no_blocking_findings` or `any_blocking_finding` |
| `config` | The effective `blocking_categories` and `advisory_categories` lists |
| `findings` | Every merged group's existing artifact fields, plus `blocking` and `blocking_categories` |

Each group's `blocking_categories` contains its source categories that block
under the effective policy. Categories use `CATEGORIES` order; source order
and all persona, category, reason, original problem, anchor, and side evidence
are preserved. `Verdict.to_bytes()` serializes the same data as UTF-8 JSON with
sorted keys, two-space indentation, and a trailing newline.

`write_verdict(run_dir: Path, verdict: Verdict) -> Path` writes those canonical
bytes to `run_dir / "verdict.json"`. It requires an existing run directory and
validates and encodes the typed verdict before starting filesystem operations.
A complete temporary sibling replaces the destination atomically. Repeat
writes are byte-identical; changed evidence or policy replaces the old artifact.
The helper leaves unrelated run artifacts in place and performs no network,
subprocess, or model calls. It does not create a new run.

Invalid input, encoding errors, missing directories, and filesystem failures
raise `VerdictArtifactError`, a `ValueError` with safe, actionable diagnostics
that omit finding text, paths, and underlying error details. Failed writes or
replacements preserve any prior `verdict.json` and remove the temporary sibling.
If filesystem permissions also prevent temporary-file cleanup, the error
identifies that cleanup failure.

## Artifact check

Before the panel, a deterministic check reads the captured file list and patch
and flags each added, modified, renamed or copied file that is binary (its patch
says `Binary files ... differ` or holds a binary patch) or whose path looks like
generated output or runtime state: databases (`*.db`, `*.sqlite`, `*.sqlite3`)
and their `-journal`, `-wal` and `-shm` files, logs (`*.log`), coverage output
(`.coverage`, `.coverage.*`, `coverage.xml`, `lcov.info`, `htmlcov/`,
`.nyc_output/`), bytecode and tool caches (`__pycache__/`, `*.pyc`, `*.pyo`,
`.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`), environments and installed
dependencies (`.tox/`, `.venv/`, `node_modules/`), build output (`build/`,
`dist/`, `*.egg-info/`) and operating system metadata (`.DS_Store`,
`Thumbs.db`). The full list is `RUNTIME_PATTERNS` in
`scrutare.engine.artifact_check`. A name ending in `/` is a directory: it matches
a file somewhere beneath a directory of that name, never a file with that name,
so a script called `bin/build` is not flagged. A source file (`*.py`, `*.go`,
`*.ts`, `*.sh` and similar) under a `build/` or `dist/` directory is not taken for
build output either. A deleted file is never flagged, nor is a file the head's
root `.gitattributes` marks `linguist-generated` (generated output the repository
commits on purpose; read only while `github.paths.exclude_generated` is on, as
for path filters). The check reads every changed path, including those path
filters leave out, runs no model and spends no tokens.

Each flagged file becomes one finding with the `consistency` category, attributed
to `check:artifacts` (not a persona name), anchored on line 1 of the head side of
that file. The finding is about the whole file, and a binary file has no diff line
to comment on, so the review body lists check findings ("Artifact check") instead
of posting them inline. `verdict.json` lists them first in `findings`, in path
order, with the usual `blocking` fields; `findings.json` keeps only the model
findings the strategy produced. The summary's `Findings:` count includes them.
The body lists at most 50 flagged files in at most 15,000 characters and counts
the rest, since an author chooses how many files a change commits; every one
stays in `verdict.json`.

If all discovery sessions stop without a usable answer, Scrutare can still
deliver the verified warnings from the capture. The result reports partial
coverage with `incomplete_coverage.none_finished: true`. No model findings
survive, and this result can never approve. With the default category policy
it escalates for human review. A failed check, an empty list of warnings or
a failure in a later model phase cannot trigger this fallback.

The check is advisory by default, because `consistency` is an advisory category.
A path rule cannot know intent: fixtures, images and fonts are binary and often
belong in the repository, and blocking a merge on a guess would make the check a
nuisance that teams turn off. An advisory finding still names the file on every
review. A repository that wants a committed database to block the merge moves
`consistency` into `verdict.blocking_categories` (which also makes model
consistency findings block). A file that is meant to be committed is listed in
`findings.artifacts.allow`; `findings.artifacts.enabled: false` turns the check
off.

When path filters leave every changed file out, no reviewer reads the change, but
the check still runs: an advisory flag is listed on the usual "Nothing to review"
comment, and a blocking one makes the review request changes (in `review` post
mode), with a body that says nothing was read and that the check flagged a
blocking file.
A replies-only run still posts that blocking review unless an earlier local run's
posting journal shows the same verdict delivered for the head (review text on
the pull request is never trusted for this); otherwise it posts nothing more.

Under the iterative strategy, a head reviewed before this check existed has a
saved verdict without check findings. If that head commits a flagged file, the
next run's verdict differs from the delivered one, so one more review is posted
for it. This happens once per such head, after upgrading.

[Evaluation](evaluation.md) runs keep `findings.artifacts` from the configuration
in every arm. A run record lists check findings under `checks`, apart from the
model findings under `findings`: the check is the same in every arm, so arms are
scored on model findings, and qualification compares `checks` followed by
`findings` with the saved verdict.

The check records `artifact-check.json` in the run directory: its settings, the
pattern list it used, the number of files checked, and each flagged file with its
status, whether it is binary, the pattern and kind it matched, and the finding
text. [Replay](replay.md) recomputes the flagged list from the captured
`files.json`, `diff.patch` and configuration with the recorded patterns (so a
later release with different default patterns still replays an earlier run),
reports `artifact_check_disagrees` when the record differs, and derives the
verdict from the model findings plus the recorded check findings. A run without
the record had no check.

## Runnable composition

From a checkout with development dependencies installed, run the following
shell block. The example supplies two corrections as caller data, demonstrates
both terminal drop reasons, then merges only the verified survivors. It derives
and persists a verdict in a caller-owned temporary run, then reclassifies the
same evidence and replaces the artifact:

```sh
uv run --locked --extra dev python - <<'PY'
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scrutare.config import VerdictSettings
from scrutare.findings import (
    Anchor,
    ReanchorCorrection,
    check_anchors,
    dedupe_findings,
    derive_verdict,
    finish_reanchor,
    parse_diff,
    parse_finding,
    write_verdict,
)

diff = """diff --git a/src/main.py b/src/main.py
--- a/src/main.py
+++ b/src/main.py
@@ -1,2 +1,2 @@
 def run():
-    return 0
+    return 1
"""
anchors = parse_diff(diff)
wire = {
    "file": "src/main.py",
    "line": 2,
    "category": "style",
    "problem": "Wrong result",
    "reason": "The return value is misleading",
}
advisory = parse_finding(wire, persona="junior-dev")
needs_correction = parse_finding(
    {**wire, "line": 99, "category": "correctness", "problem": "Wrong\tresult",
     "reason": "Existing callers require zero"},
    persona="senior-dev",
)
missing = parse_finding({**wire, "file": "unseen.py"}, persona="security")
still_invalid = parse_finding({**wire, "line": 100}, persona="devops")
check = check_anchors([advisory, needs_correction, missing, still_invalid], anchors)
assert len(check.reanchor_requests) == 3
result = finish_reanchor(check, [
    ReanchorCorrection(needs_correction, Anchor("src/main.py", 2)),
    ReanchorCorrection(still_invalid, Anchor("src/main.py", 101)),
])
assert tuple(drop.reason for drop in result.dropped) == (
    "missing_correction", "invalid_correction",
)
merged = dedupe_findings(result.accepted)
assert len(merged) == 1
assert merged[0].categories == ("correctness", "style")
assert merged[0].personas == ("junior-dev", "senior-dev")
assert len(merged[0].sources) == 2
artifact = json.loads(json.dumps(merged[0].to_dict()))
assert artifact["sources"][1]["problem"] == "Wrong\tresult"
print(f"accepted={len(result.accepted)} dropped={len(result.dropped)} merged={len(merged)}")
verdict = derive_verdict(merged, VerdictSettings())
assert verdict.verdict == "changes_requested"
assert verdict.rule == "any_blocking_finding"
reclassified = derive_verdict(merged, VerdictSettings(
    blocking_categories=("security", "regression"),
    advisory_categories=("correctness", "style", "consistency", "docs"),
))
assert reclassified.verdict == "approve"
assert reclassified.rule == "no_blocking_findings"
assert reclassified.findings == verdict.findings
with TemporaryDirectory() as directory:
    run_dir = Path(directory)  # An existing directory supplied by the caller.
    (run_dir / "diff.patch").write_text(diff, encoding="utf-8")
    destination = write_verdict(run_dir, verdict)
    assert destination.read_bytes() == verdict.to_bytes()
    assert write_verdict(run_dir, verdict).read_bytes() == verdict.to_bytes()
    write_verdict(run_dir, reclassified)
    saved = json.loads(destination.read_bytes())
    assert destination.read_bytes() == reclassified.to_bytes()
    assert saved["findings"][0]["personas"] == ["junior-dev", "senior-dev"]
    assert len(saved["findings"][0]["sources"]) == 2
    assert (run_dir / "diff.patch").read_text(encoding="utf-8") == diff
    assert sorted(path.name for path in run_dir.iterdir()) == ["diff.patch", "verdict.json"]
    print(f"artifact={destination.name} verdict={saved['verdict']} rule={saved['rule']}")
PY
```

Expected output:

```text
accepted=2 dropped=2 merged=1
artifact=verdict.json verdict=approve rule=no_blocking_findings
```

## Opt-in evidence version 2

Set `context.enabled: true` and `findings.evidence: v2` to require structured
model assertions (`trigger`, `preconditions`, `expected`, `observed`, `impact`)
and nonempty context citations in every initial finding. Legacy is the default;
its historical wire and artifact fields remain unchanged. Legacy observations
have no evidence assessment or retroactively assigned candidate ID.

Each citation supplies `side: base|head`, the captured 40-digit commit `revision`,
a logical repository `path`, inclusive positive `start_line`/`end_line`, and the
SHA256 of the entire captured UTF-8 file. The code checks these against the
prepared repository manifest and exact retained bytes. A successful check is
serialized as `validation: valid`, with `validation_reason: null`. This label
checks citation identity and range, **not the truth of the model's assertion**.
A missing, omitted, wrong-revision, wrong-hash or out-of-range citation fails the
session and cannot feed the verdict. Raw nare stdout/session evidence and a
`citation-validation.json` refusal remain available privately.

`Finding.evidence` contains a frozen `EvidenceV2` with frozen `Citation` values;
`candidate_id` is assigned by the caller from the capture/session occurrence.
The model cannot supply either validation labels or initial candidate IDs.
Reanchoring changes only the diff comment anchor. Dedupe retains every source,
evidence record and ID. V2 debate output selects immutable IDs and categories;
it cannot rewrite citations or assertions. Iterative history schema 2 preserves
IDs and evidence, including distinct equal observations. A revision change
requires fresh citations and conservative re-review; if usable current citations
cannot be obtained, their original citations and blocking claims stay in the
history pool with `dependency_status: stale`. The review remains partial and
publishes no current verdict while another bounded attempt is available. At the
round limit, code produces an escalated verdict from current validated sources;
historical stale sources remain in `iterative.json`, outside current inline
findings. A complete reassessment can refresh or explicitly withdraw them.
Neither incomplete reassessment nor exhaustion silently approves the PR.

V2 verdicts use schema 2, including empty verdicts. Replay selects the evidence
contract from captured configuration, rechecks citations against captured bytes,
and rejects mixed legacy/v2 sources and incompatible verdict versions. Posting
renders quoted assertions and citations in the existing escaped comment body;
it adds no GitHub API fields. These checks establish integration and mechanical
validity, not measured improvements in review quality.

## Independent semantic assessment

`findings.assessment.enabled: true` adds an independent bounded session after
initial diff-anchor verification. It receives original v2 candidates as quoted,
untrusted claims and reads the same immutable captured code. It must cover each
caller-owned candidate ID exactly once with `supported`, `refuted`, or `unresolved`,
a nonempty reason, and supporting/counter citations. Code validates both citation
sets. Supported claims require supporting citations, refutation requires counter
citations, and unresolved claims must cite captured evidence identifying the gap.
The assessor cannot rewrite an allegation, report confidence, count votes, or
supply a PR verdict. **Model-based support is not formal proof.**

`assessment.json` retains original candidates, every assessment and disposition,
reasons, counterevidence, allocation and the native execution outcome. Raw session
records remain private. Refuted candidates are excluded; unresolved claims remain visible as quoted
findings for human review. Supported candidates, including a single minority source, survive regardless of subsequent chair votes
or category downgrades. Current assessment policy takes precedence over a vote.
The focused debate protocol is a separate feature; this stage does not claim that
an additional discussion improves review quality.

Complete unresolved potentially blocking claims produce `status: partial` and an
`escalated` verdict with `rule: unresolved_semantic_assessment` and the explicit
one-attempt assessment bound. Posting uses a COMMENT and the existing human
reviewer request mechanism. Unresolved advisory claims remain in retained
assessment evidence without blocking. Technical failure, incomplete accounting,
partial discovery/correction, missing coverage or partial assessor output withhold
a verdict rather than assert semantic uncertainty or approval.

With the opt-in `findings.assessment.overrun: fallback`, an assessor that ends
past its grant with complete accounting no longer voids the review. Its output is
not used; the anchor-validated candidates are kept unassessed, the status is
`partial`, and the verdict carries a `degraded` record. It is never an approval:
blocking candidates request changes and otherwise the verdict escalates under
`phase_overrun_fallback`. Replay accepts the fallback only from the recorded
`partial`/`budget` outcome at the configured allocation, with every
anchor-validated candidate retained. See
[configuration](config.md#phase-allowances-and-overrun-fallback-opt-in-unmeasured).

Opt-in iterative review conservatively reassesses all selected hunks on a new
revision. Same-head reuse preserves original assessments without spending new
model tokens; it cannot erase semantic uncertainty. Historical evidence on an
unassessed revision remains stale, with no current verdict while rounds remain,
and strategy exhaustion escalates at the bound. Stale citations remain historical
records and do not certify the current revision. Replay of such a stale record
refuses a clean current assessment comparison.

Replay reads the recorded policy, revalidates captured citation identities,
checks complete assessment accounting and original supported sources, and derives
semantic uncertainty from recorded dispositions. It executes no models or code
and establishes local artifact consistency, not semantic truth or authenticity.
Default legacy/v2 reviews have no assessment allocation or assessment artifacts.
Comparative precision, recall loss, minority retention and false-claim behavior
remain to be measured by the evaluation/promotion backlog before defaults change.
