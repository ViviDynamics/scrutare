# Check project behavior on two revisions

Write down the behavior your project requires. Scrutare can test your
examples offline and ask a model for additional inputs. A trusted fixture
measures both revisions independently. Your rules determine which results
pass. The comparison cannot approve, post, or change the original review.

## Try a read-only fixture

The [example contract](../examples/regression/aliases.contract.json) checks
that an existing alias keeps its value across a change to a project with
an `aliases.json` string map at its root. Its
[observer](../examples/regression/observe.py) reads that file directly from
local Git objects at each commit. It never checks out the change or runs
repository code. Use a trusted copy of the observer outside the PR.

Start with a review directory that already has prepared inputs. Set
`RUN` to its path and `REPO` to a local repository containing both commits.
Run these commands from the Scrutare checkout with Scrutare on PATH.
Use trusted copies of the contract and fixture from outside the proposed
change. The baseline requires no credentials or model.

```sh
umask 077
work="$(mktemp -d)"
fixture=examples/regression
rules="$fixture/aliases.contract.json"
scrutare regression baseline "$RUN" --contract "$rules" > "$work/plan.json"
scrutare regression inputs "$work/plan.json" --contract "$rules" > "$work/inputs.json"
python3 "$fixture/observe.py" "$REPO" base < "$work/inputs.json" > "$work/base.json"
python3 "$fixture/observe.py" "$REPO" head < "$work/inputs.json" > "$work/head.json"
scrutare regression compare "$work/plan.json" --contract "$rules" \
  --base "$work/base.json" --head "$work/head.json"
```

To add model-generated inputs, replace the `baseline` command with the
following command, then run `inputs`, both observations and `compare` again.
Keep the same trusted rules throughout. A stale contract or an edited
assertion invalidates the plan.

```sh
scrutare regression propose "$RUN" --contract "$rules" \
  --config "$CONFIG" > "$work/plan.json"
```

Set `CONFIG` to a trusted model configuration. Only `propose` can use a model.
For a small all-Boolean contract it returns the offline plan without a
preflight or model call. Otherwise it uses `models.default` from the explicit
configuration, including its provider and endpoint. Choose that file
yourself. A captured PR must never choose the destination for your
credentials. The command uses the configured preflight checks on that
route, then a separate tool-free Nare session with a one-turn limit.
It requires prompt-file support and capacity mode off. Supply
`--nare-executable` if needed.

The session uses the configured timeout and the smaller of 32,000 tokens
and the configured persona and review budgets. It is additional work
outside the original review budget. The plan records its reported token
usage. An empty patch, patch larger than 128 KiB, incomplete response,
or invalid test plan fails the command. A failed proposal exits 2 with
empty stdout. Check stderr for the failed stage, such as configuration,
capture, contract, preflight, runtime, session evidence or model response.
These diagnostics omit the patch, credentials and model text. Keep the
files private.

## Verify a reviewer's failure example

For a targeted review with `inspection.compare_behavior` and
`verdict.require_statement_quotes` enabled, set
`verdict.require_verified_examples: true` before reviewing. Use a trusted
config and `review --no-post`. This leaves potential model blockers for
human review until an independent observer measures the example. Deterministic
checks still apply. Existing captures keep their original policy.

The reviewer supplies a JSON object in the trigger string. For the alias
fixture a trigger could be `{"given":{"key":"home"},"observe":"value"}`.
The observation label can contain up to 64 printable characters, including
spaces and dots. The observer must recognize the exact label.
The reviewer must give the exact base value in `expected` and exact head value
in `observed`. Both are strings. To measure the original example, use a
trusted observer that understands this specific input, output and any
preconditions. Never execute the trigger or use it to choose commands,
files or programs. For an unsupported input, return `null` for that ID.
If an earlier guard prevents reaching the operation, return an object such
as `{"blocked_by":"validation"}`. Do not fill in missing input fields.

```sh
scrutare regression examples "$RUN" > "$work/examples.json"
python3 "$fixture/observe.py" "$REPO" base < "$work/examples.json" > "$work/before.json"
python3 "$fixture/observe.py" "$REPO" head < "$work/examples.json" > "$work/after.json"
scrutare regression verify-examples "$RUN" \
  --base "$work/before.json" --head "$work/after.json"
```

Each command replays the saved review. The export omits predictions and
binds each ID to the revision pair, patch and original finding. The observer
receives `given`, `observe`, `file` and `preconditions` per ID. Return the
same revision and observations format used by `regression compare`. Keep
the capture and both sets of observations private and under trusted control.
Scrutare validates their association but cannot attest how they were measured.

The separate result requests changes only for an existing deterministic
blocker or a supported model trace whose exact predictions both match and
whose outcomes differ. A confirmed example cannot rescue an unsupported
trace or an incomplete review. Malformed triggers stay in the report as
`invalid_example` and have no exported test. A mismatch, unchanged output,
unreachable operation or missing measurement cannot support a block. An
unverified potential blocker remains escalated. The command exits 0 for
approval, 1 for requested changes or 2 for escalation or invalid inputs.
Invalid inputs produce no report. Neither command posts or edits the review.

## Write a project contract

The following contract requires a check to run once after a successful
comment, even if an optional file write fails. A failed comment must
preserve its original error.

```json
{
  "version": 1,
  "fixture": {
    "description": "Simulate posting a comment and writing an optional file. Return check attempts as decimal text and the escaping error name or ok.",
    "inputs": {"comment_fails": "boolean", "write_fails": "boolean"},
    "observations": ["checks", "outcome"]
  },
  "rules": [
    {"id": "post-check", "when": {"comment_fails": false}, "observe": "checks", "one_of": ["1"]},
    {"id": "original-error", "when": {"comment_fails": true}, "observe": "outcome", "one_of": ["comment"]}
  ],
  "required_inputs": [
    {"comment_fails": false, "write_fails": true},
    {"comment_fails": true, "write_fails": true}
  ]
}
```

Each of the 1 to 16 rules needs a unique `id`, a `when` object, an
`observe` field from the fixture and exactly one assertion.

- `when` matches every listed field by exact typed equality. An empty
  object matches all inputs. Rules for the same observation must be
  disjoint. Different observations can be checked on the same input.
- `one_of` accepts 1 to 16 distinct strings on the head. Use this for a
  required result even when the base never met that requirement.
- `same_as_base: true` requires equality with the measured baseline.
  Use this only for behavior that must stay stable.

Use up to 16 distinct, complete `required_inputs`. Each must match a rule.
An empty list is allowed. The offline baseline needs at least one
required or automatically generated test. A plan with no applicable
assertions is rejected.

### Cover small Boolean combinations offline

With one to four inputs, all Boolean, Scrutare tries every combination.
For example, the contract above adds the two cases where the optional
write succeeds. Required inputs stay first. Only combinations that match
at least one rule add tests. No model is needed, including when the
required list is empty. An already saved version 2 plan still replays
with its original cases. Build a new plan to get the extra coverage.

For mixed inputs you can add a top-level `boolean_seed` to the contract.
For instance, if the fixture takes a string `message` and two Boolean
flags, set `"boolean_seed": {"message": "sample"}`. Scrutare varies both
flags with that message. Supply exactly the non-Boolean fields
with valid values. The seed must yield at least one applicable rule.
This option requires one to four Boolean fields and at least one other
field. Larger domains use the required examples and optional model proposals.

### Test empty strings and Unicode boundaries

When a fixture takes one string and zero to four Boolean flags, both
`baseline` and `propose` automatically try `""`, `"aé"` and `"a🙂"` with
every flag combination. The last two values keep an ASCII prefix before a
two-byte or four-byte UTF-8 character. A fixture can use a flag to stop
one byte short of the end and check whether the complete prefix survives.
An explicit Boolean seed runs first, after any required examples.

To replace those defaults, add a top-level `string_cases` list to your
contract. For example, `"string_cases": ["", " ", "a€", "e\u0301"]` covers
empty text, whitespace, a three-byte suffix and a combining mark.
Use `"string_cases": []` when the observer accepts only specific strings.
This leaves required examples, the optional seed and model proposals intact.

Supply at most eight distinct strings. After deduplicating the seed, at
most 64 string and flag combinations are allowed before filtering by rule.
Each matching observation can add a test. An oversized grid fails before
any model call. Other input shapes need explicit examples. String plans
use version 4 unless you opt into patch literals. Saved plans keep their
original tests and IDs when read with their original contracts.

### Try values from changed lines

For an input such as a status code, add `"patch_literals": true` at the
top level of the trusted contract. Both `baseline` and `propose` look at
added and deleted lines in the selected patch. Deleting a mapping for
`"pending"`, for example, adds a check of how both revisions handle
`pending`. The same one-string and optional Boolean fields are required.

Scrutare takes the first eight distinct single- or double-quoted values
of 1–64 ASCII letters, digits or underscores in patch order. This is a
text search. It can pick up comments, skips unchanged context and file
headers, and never interprets escape sequences or runs code. Keep the
plan private and treat the extracted values as untrusted data.

The Boolean seed and configured or default strings go first. The extra
values fill remaining slots up to eight seeds and 64 combinations. A
project rule still decides which observations apply. Patch cases have
origin `enumerated`. Versions 5 and 6 bind the candidate list to the test
IDs. `compare --review` also extracts it again from the matching capture.

### Use the model for additional inputs

The model sees the fixture definition and filtered patch. The prompt
omits the rules, required examples, Boolean seed and string cases. It asks for up to six input
objects. Scrutare applies every matching rule and measures duplicate
inputs once per observation. Check `origin` in the report to distinguish
`required`, `enumerated`, `model`, `both` and `variation`. A model repeat of an
enumerated case keeps `enumerated`. A repeat of a required example gets
`both`. The plan retains the original `model_inputs` for inspection.
A required example remains in the plan
even if the model overlooks it. If generation fails, the offline
`baseline` command remains available.

### Vary one flag per model input

Add `"vary_model_flags": true` at the top level of a contract with one to
four Boolean fields and at least one other field. For each suggested input
Scrutare tries reversing each flag separately, keeping every other value
fixed. For example, a suggestion with `trim` and `compact` enabled also
tests the same data with just `trim` disabled and with just `compact`
disabled. The extra rows require no further model requests.

Scrutare keeps required examples, local combinations and direct proposals
first. In proposal order and then alphabetical flag order, it adds only
new inputs covered by a rule, stopping at 64 distinct inputs. If the
original rows already fill that budget they all remain. Each added input
gets origin `variation` and may produce several observations. A direct
proposal with no applicable rule still counts as unmatched. Variations
never seed more variations.

This option uses version 6 plans for both commands. The offline baseline
has no model inputs to vary. Replaying a saved plan uses the contract
and expansion rules that produced it. Existing contracts keep their
previous versions and test IDs.

## Define a fixture for another project

Use a JSON object with exactly three fields.

| Field | Meaning |
| --- | --- |
| `description` | Describe a supported operation and the exact text each observation returns. |
| `inputs` | Map up to 16 required field names to `string`, `boolean`, `integer`, or `strings` for a list of strings. |
| `observations` | List up to 16 names for values your fixture can measure. |

Field names start with a letter and contain ASCII letters, digits or
underscores. Rule IDs may also contain hyphens. Names are limited to 64
characters. Input strings are limited to 1,024 characters and cannot contain
NUL. Lists hold up to 16 such strings. Integers must be in the safe JSON
integer range. For binary data or large inputs, give the fixture switches
to construct the payload locally.

The observer receives `base` and `head` commit IDs and a `tests` array.
Each entry has only `id`, `given` and `observe`. Predictions are withheld.
Validate any additional constraints your application needs. Treat all
values as untrusted data. Never turn them into code, paths, URLs or shell
arguments. For code tests, run a fixed, trusted harness in an isolated
environment without credentials, network access or writable host mounts.

Return a JSON object containing `revision` and `observations`. Map each
test ID to a measured string, or to `null` when measurement was impossible.
When a prerequisite prevented the test from reaching its target, return
an object such as `{"blocked_by": "parse"}` instead. Use only that key
and a stage name of 1 to 64 ASCII letters, digits, underscores or hyphens
starting with a letter. For example, an observer checking an option after
parsing should first run the parser. If parsing fails, the option remains
untested. When checking the parser itself, a rejection is a measured result.
The observer is responsible for measuring the actual revision. IDs bind
each assertion to its fixture, patch digest and commit pair. They catch
accidental edits and mixed runs. They cannot authenticate a dishonest
observer.

## Read the comparison

Start with `observations`, which counts changed, unchanged and unmeasured
results. Each test includes the observation name and a `changed` field.
It is `true` when the measured values differ, `false` when they agree, and
`null` when either measurement was unavailable.

Check the status against the applicable assertion. In contract results
`one_of: null` indicates equality with the measured base.

| Status | Meaning |
| --- | --- |
| `regression` | The base passed and the head failed. |
| `violation` | The head failed an explicit project requirement and the base failed it too or was unmeasured. |
| `head_only` | Only the head passed. |
| `both_pass` | The assertion held on both revisions. |
| `unconfirmed` | Neither revision matched a model prediction in fixture-only mode. |
| `inconclusive` | A missing measurement prevented a conclusion. |
| `unreachable` | At least one revision stopped before the target. The comparison preserves the stage and counts the test as unmeasured even when both stopped at the same stage. A measured head violation of an explicit requirement still takes precedence. |

The comparison exits 1 for any regression or violation. Otherwise it
exits 2 for unconfirmed, inconclusive or unreachable tests, `unmatched` model inputs
or `uncovered_rules` with no applicable input. A complete passing comparison
exits 0. Use `--fail-on-change` only when every result must stay stable.
It makes any measured change exit 1, even an intentional change.

Invalid inputs, missing IDs, stale revision labels and runtime failures
exit 2 without a comparison. A successful comparison only describes these
tests.

Add `--review "$RUN"` to `regression compare` to include the saved review's
`verdict` and `rule` under `review`. This requires a finished review that
passes offline replay and matches the plan's base, head and filtered patch.
A mismatch exits 2. With a valid review, the comparison determines the exit
code. A regression still exits 1 even if the reviewer approved the change.
The command never alters the saved verdict or posts a comment.

## Inspect a conflicting approval

When the replayed verdict is `approve` and an assertion failed, the report
includes `approval_conflict` alongside `review`. Its `failed_tests` counts
every regression and violation. Its `examples` include one failing row
per rule and status, plus the exact `given` input from the plan. A
regression and an existing violation of the same rule appear separately.
For fixture-only predictions, examples are grouped by observation and
status and retain the model's `expected` value.

For example, suppose the reviewer approves an alias change. If the
project requires the alias to stay stable, the comparison exits 1.
Inspect `approval_conflict.examples[0]` for the key, its `before` and
`after` values, and the test `id` that ties them to the full results.

Scrutare picks the smallest failing input by byte length of its compact
UTF-8 JSON, keeping the first in plan order on ties. It never invents
smaller inputs or runs extra tests. Missing coverage or a change allowed
by the rules cannot create a conflict on its own, even when
`--fail-on-change` makes the comparison exit 1.

Keep this output private. Examples can contain project-supplied values.
Omit `--review` to compare without including these examples. When saving
reports for CI, preserve the comparison exit code before filtering JSON
for display.

## Explore predictions without project rules

For exploratory work, use `propose --fixture examples/regression/aliases.json`
in place of `propose --contract "$rules"` and omit `--contract` from `inputs`
and `compare`. The model proposes up to six assertions including the
expected values. A model can predict a bug it sees in the patch. Check
the intended behavior before treating a prediction as a requirement.
