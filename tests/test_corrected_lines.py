"""A correction may recover a unique quote and comment only from verified reads."""
from dataclasses import replace
from hashlib import sha256

import pytest
from test_failure_paths import data, decode
from test_trace_correction import STRICT

from scrutare.config import parse_config
from scrutare.findings.models import FindingError
from scrutare.findings.read_evidence import verified_reads
from scrutare.findings.trace_correction import apply_trace_correction, trace_defects
from scrutare.findings.verdict import supported

SOURCE = "note('é')\ncount = len(items)\nreturn 1 / count\n"
PATCH = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
         "@@ -1,3 +1,3 @@\n note('é')\n count = len(items)\n-return 0\n+return 1 / count\n")


def reads(source, mode=""):
    raw = source.encode()
    read = dict(path="source.txt", sha256=sha256(raw).hexdigest(), size=len(raw))
    span = dict(**read, tool="read", tool_use_id="a", lines={"first": 1, "last": 3},
                bytes={"start": 0, "end": len(SOURCE.encode())})
    event = dict(type="tool_use", text="read", tool_use_id="a", detail={"path": "source.txt"})
    if mode == "truncated":
        span["bytes"]["end"] -= 2
    elif mode == "missing_line":
        span["lines"]["last"] = 2
    elif mode == "wrong_id":
        event["tool_use_id"] = "b"
    elif mode == "wrong_path":
        event["detail"]["path"] = "other.txt"
    elif mode == "wrong_hash":
        span["sha256"] = "0" * 64
    elif mode == "bool":
        span["bytes"]["start"] = False
    elif mode == "wrong_size":
        read["size"] = span["size"] = len(raw) + 1
    elif mode == "wrong_artifact":
        event["detail"]["path"] = read["path"] = span["path"] = "other.txt"
    elif mode == "offset":
        event["detail"]["offset"] = 4
    elif mode == "limit":
        event["detail"]["limit"] = 2
    records = [event, {"type": "result", "reads": [] if mode == "no_receipt" else [read]}]
    return verified_reads(records, {"evidence": [span]})


@pytest.mark.parametrize("mode", [
    "both", "duplicate_quote", "duplicate_anchor", "two_changes", "wrong_patch",
    "other_hunk", "no_patch", "structural", "changed_side", "bad_number", "far_number",
    "truncated", "missing_line", "wrong_id", "wrong_path", "wrong_hash", "bool",
    "wrong_size", "wrong_artifact", "offset", "limit", "no_receipt", "not_strict",
    "off_patch", "off_patch_disabled", "off_patch_unrelated",
])
def test_recover_only_a_complete_read_and_unambiguous_changed_line(tmp_path, mode):
    source = SOURCE
    patch = PATCH
    if mode == "duplicate_quote":
        source += "  count = len(items)\n"
    elif mode == "duplicate_anchor":
        source += "return 1 / count\n"
    elif mode == "two_changes":
        patch = patch.replace(" count = len(items)", "-count = n\n+count = len(items)")
    elif mode == "wrong_patch":
        patch = patch.replace("+return 1 / count", "+return 0")
    elif mode == "other_hunk":
        patch = patch.split("@@")[0] + (
            "@@ -1 +1 @@\n-old\n+note('é')\n@@ -3 +3 @@\n-return 0\n+return 1 / count\n")
    elif mode == "no_patch":
        patch = patch.replace("a.py", "b.py")
    elif mode.startswith("off_patch"):
        patch = patch.split("@@")[0] + "@@ -3 +3 @@\n-return 0\n+return 1 / count\n"
    elif mode == "far_number":
        source += "\n" * 30
    row = data()
    row["line"] = 1
    ev = row["evidence"]
    ev["citations"][0].update(start_line=2 if mode == "off_patch_unrelated" else 1,
                              end_line=3, sha256=sha256(source.encode()).hexdigest())
    ev["failure_path"][0]["statement"] = "count = items.size"
    finding = decode(tmp_path, row, source.encode())
    if mode == "changed_side":
        finding = replace(finding, anchor=replace(finding.anchor, side="LEFT"))
    root = tmp_path / "review-inputs"
    (root / "diff.patch").write_text(patch)
    defects = trace_defects((finding,), parse_config(STRICT).verdict)
    fix = dict(id="f1s1", citation=1, line=1, statement="count = len(items)")
    if mode == "structural":
        fix["statement"] = "try:"
    elif mode == "bad_number":
        fix["line"] = False
    elif mode == "far_number":
        fix["line"] = 22

    def repair():
        return apply_trace_correction(
            (finding,), defects, {"repairs": [fix]}, root,
            require_statement_quotes=mode != "not_strict", reads=reads(source, mode),
            match_off_patch_lines=mode in ("off_patch", "off_patch_unrelated"))

    if mode not in ("both", "off_patch"):
        with pytest.raises(FindingError):
            repair()
        return
    fixed, = repair()
    assert fixed.anchor == replace(finding.anchor, line=3)
    assert fixed.evidence.citations[0] == finding.evidence.citations[0]
    assert [step.matched_line for step in fixed.evidence.failure_path] == [2, 3]
    assert [s.effect for s in fixed.evidence.failure_path] == [
        s.effect for s in finding.evidence.failure_path]
    assert fixed == replace(finding, anchor=fixed.anchor, evidence=fixed.evidence)
    assert supported(fixed, failure_path=True, require_statement_quotes=True)
