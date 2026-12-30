"""A repair binds source references once. It cannot replace a model's claim."""
import json
from dataclasses import replace

import pytest
from test_failure_paths import data, decide, decode
from test_installed_failure_path import CONFIG

from scrutare.config import ConfigError, parse_config
from scrutare.findings.models import FindingError

REPAIR = CONFIG.replace(b"cited_reads: true", b"cited_reads: true, trace_correction: true")
FIX = {"id": "f1s2", "citation": 1, "line": 2, "statement": "return 1 / count"}
STRICT = REPAIR.replace(b"require_failure_path: true",
                        b"require_failure_path: true, require_statement_quotes: true")


def test_checked_examples_need_paired_review_and_exact_source_support():
    data = parse_config(STRICT).to_dict()
    assert "require_verified_examples" not in data["verdict"]
    data["verdict"]["require_verified_examples"] = True
    with pytest.raises(ConfigError, match="compare_behavior"):
        parse_config(json.dumps(data))
    data["inspection"]["compare_behavior"] = True
    assert parse_config(json.dumps(data)).to_dict() == data
    for change in (dict(require_statement_quotes=False), dict(require_verified_examples=1)):
        with pytest.raises(ConfigError, match="require_verified_examples"):
            parse_config(json.dumps({**data, "verdict": data["verdict"] | change}))


def test_trace_correction_clock_is_opt_in_and_bounded():
    key = "trace_correction_timeout_seconds"
    cfg = parse_config(REPAIR)
    assert key not in cfg.to_dict()["findings"]
    data = cfg.to_dict()
    data["findings"][key] = 90
    assert parse_config(json.dumps(data)).to_dict() == data
    for value in (True, "1", 0, -2, 10**50, float("inf"), float("nan")):
        with pytest.raises(ConfigError, match=key):
            replace(cfg.findings, trace_correction_timeout_seconds=value)
    with pytest.raises(ConfigError, match=key):
        replace(parse_config(CONFIG).findings, trace_correction_timeout_seconds=30)


@pytest.mark.parametrize("setting", [
    "match_deleted_lines", "match_blank_lines", "match_off_patch_lines", "match_reanchored_lines",
    "match_corrected_lines",
])
def test_anchor_matching_requires_local_matching_and_strict_quotes(setting):
    raw = STRICT.replace(b"trace_correction: true", b"trace_correction: true, "
                         b"match_trace_lines: true, " + setting.encode() + b": true")
    cfg = parse_config(raw)
    assert getattr(cfg.findings, setting)
    assert parse_config(json.dumps(cfg.to_dict())) == cfg
    assert setting not in parse_config(STRICT).to_dict()["findings"]
    for invalid in (raw.replace(setting.encode() + b": true", setting.encode() + b": 1"),
                    raw.replace(b"match_trace_lines: true", b"match_trace_lines: false"),
                    raw.replace(b", require_statement_quotes: true", b"")):
        with pytest.raises(ConfigError, match=setting):
            parse_config(invalid)


@pytest.mark.parametrize("case, expected", [
    ("add", (2, 3)), ("delete", (2, 3)), ("already_matched", (2, 3)),
    ("context", (3,)), ("wrong_patch_text", (3,)), ("wrong_side", ()),
    ("distant", ()), ("missing_step", ()), ("ambiguous", ()), ("advisory", ()),
    ("bad_index", ()), ("weak_policy", ()), ("other_file", ()),
])
def test_suggest_only_changed_lines_that_support_the_whole_trace(tmp_path, case, expected):
    from hashlib import sha256

    from test_review_inputs import save_json

    from scrutare.findings.trace_correction import supported_reanchor_lines

    code = b"inspect(items)\ncount = len(items)\nreturn 1 / count\n"
    if case == "ambiguous":
        code += b"    count = len(items)\n"
    row = data()
    row["line"] = 23 if case == "distant" else 1
    ev = row["evidence"]
    ev["citations"][0].update(sha256=sha256(code).hexdigest(),
                              end_line=3 if case == "already_matched" else 1)
    if case == "missing_step":
        ev["failure_path"][0]["statement"] = "count = len(other)"
    if case == "bad_index":
        ev["failure_path"][0]["citation"] = 0
    if case == "advisory":
        row["category"] = "style"
    finding = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    hunk = "@@ -2 +2,2 @@\n-return 0\n+count = len(items)\n+return 1 / count\n"
    if case == "context":
        hunk = "@@ -2,2 +2,2 @@\n count = len(items)\n-return 0\n+return 1 / count\n"
    if case == "wrong_patch_text":
        hunk = hunk.replace("len(items)", "len(other)")
    if case in ("delete", "wrong_side"):
        hunk = "@@ -2,2 +2 @@\n-count = len(items)\n-return 1 / count\n+return 0\n"
    if case == "delete":
        manifest = json.loads((root / "repository-context.json").read_bytes())
        manifest["revisions"]["base"] = manifest["revisions"].pop("head")
        manifest["entries"][0]["side"] = "base"
        save_json(root / "repository-context.json", manifest)
        ref, = finding.evidence.citations
        base = replace(finding.evidence, citations=(replace(ref, side="base"),))
        finding = replace(finding, anchor=replace(finding.anchor, side="LEFT"), evidence=base)
    path = "b.py" if case == "other_file" else "a.py"
    (root / "diff.patch").write_text(
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n" + hunk)
    policy = parse_config(REPAIR if case == "weak_policy" else STRICT).verdict
    unrelated = replace(finding, anchor=replace(finding.anchor, file="unrelated.py"))
    options = supported_reanchor_lines((unrelated, finding), policy, root)
    assert options == ({finding: expected} if expected else {})


def test_recheck_cannot_move_the_comment_again_or_repair_unmoved_findings(tmp_path):
    from hashlib import sha256

    from scrutare.findings.anchors import parse_diff
    from scrutare.findings.trace_correction import match_trace_lines
    from scrutare.findings.verification import ReanchorCorrection, check_anchors, finish_reanchor

    code = b"count = len(items)\nlog(items)\nreturn 1 / count\n"
    row = data()
    row["line"] = 8
    row["evidence"]["citations"][0].update(sha256=sha256(code).hexdigest(), end_line=2)
    original = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    patch = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
             "@@ -1 +2,2 @@\n-return 0\n+log(items)\n+return 1 / count\n")
    (root / "diff.patch").write_text(patch)
    policy = parse_config(STRICT).verdict
    moved = replace(original, anchor=replace(original.anchor, line=2))
    other = replace(original, anchor=replace(original.anchor, line=3))
    assert match_trace_lines((moved,), policy, root)[0].anchor == other.anchor
    check = check_anchors((other, original), parse_diff(patch))
    correction = ReanchorCorrection(original, moved.anchor)
    result = finish_reanchor(check, [correction], trace_policy=policy, root=root)
    assert result.accepted == (other, moved)


@pytest.mark.parametrize("case", [
    "displaced", "matched", "disabled", "wrong_file", "other_side", "vague", "advisory",
    "ambiguous", "repeated", "distant", "uncited", "missing_step", "wide", "outside",
])
def test_off_patch_comment_needs_one_nearby_quote_from_its_citation(tmp_path, case):
    from hashlib import sha256

    from scrutare.findings.trace_correction import match_trace_lines
    from scrutare.findings.verdict import supported

    lines = ["log(items)", "count = len(items)", "return 1 / count"]
    if case in ("distant", "wide"):
        offset = 1 if case == "distant" else 3
        lines[offset:offset] = [""] * 21
    if case == "repeated":
        lines.append("  return 1 / count")
    code = ("\n".join(lines) + "\n").encode()
    row = data()
    row.update(line=1)
    ev = row["evidence"]
    end = {"matched": 3, "wide": len(lines), "uncited": 3}.get(case, 1)
    ev["citations"][0].update(sha256=sha256(code).hexdigest(), end_line=end,
                              start_line=2 if case == "uncited" else 1)
    if case == "missing_step":
        ev["failure_path"][0]["statement"] = "count = len(other)"
    if case == "advisory":
        row["category"] = "style"
    if case == "vague":
        ev["trigger"] = "unknown"
    original = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    number = lines.index("return 1 / count") + 1
    path = "b.py" if case == "wrong_file" else "a.py"
    hunk = f"@@ -1 +{number} @@\n-return 0\n+return 1 / count\n"
    if case == "ambiguous":
        hunk = "@@ -1 +2,2 @@\n-return 0\n+count = len(items)\n+return 1 / count\n"
    if case == "other_side":
        hunk = "@@ -3 +3 @@\n-return 1 / count\n+return 0\n"
    if case == "outside":
        hunk = "@@ -4 +4 @@\n-return 0\n+return 1 / count\n"
    (root / "diff.patch").write_text(
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n" + hunk)
    policy = parse_config(STRICT).verdict
    assert match_trace_lines((original,), policy, root) == (original,)
    fixed, = match_trace_lines((original,), policy, root, match_off_patch_lines=case != "disabled")
    if case in ("displaced", "matched"):
        assert supported(fixed, require_statement_quotes=True)
        assert fixed.anchor == replace(original.anchor, line=3)
        assert replace(fixed, evidence=original.evidence, anchor=original.anchor) == original
        assert fixed.evidence.citations[0] == original.evidence.citations[0]
        assert [s.matched_line for s in fixed.evidence.failure_path] == [2, 3]
        assert match_trace_lines((fixed,), policy, root, match_off_patch_lines=True) == (fixed,)
    else:
        assert fixed == original


@pytest.mark.parametrize("case", [
    "blank", "spaces", "disabled", "nonblank", "uncited", "ambiguous", "distant", "off_patch",
    "duplicate", "wrong_quote", "weak_policy",
])
def test_repaired_trace_may_use_one_adjacent_quoted_operation(tmp_path, case):
    from hashlib import sha256

    from scrutare.findings.trace_correction import apply_trace_correction, trace_defects

    lines = ["count = len(items)", {"spaces": "  ", "nonblank": "log(items)"}.get(case, "")]
    if case == "distant":
        lines.append("")
    lines.append("return 1 / count")
    code = ("\n".join(lines) + "\n").encode()
    if case == "duplicate":
        code += b"return 1 / count\n"
    row = data()
    ev = row["evidence"]
    ev["citations"][0].update(sha256=sha256(code).hexdigest(), end_line=len(lines),
                              start_line=3 if case == "uncited" else 1)
    ev["failure_path"][0]["statement"] = "count = len(other)"
    original = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    first = 1 if case == "ambiguous" else 2
    patch = lines[first - 1:2 if case == "off_patch" else None]
    (root / "diff.patch").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        f"@@ -1,0 +{first},{len(patch)} @@\n" + "".join(f"+{line}\n" for line in patch))
    defects = trace_defects((original,), parse_config(STRICT).verdict)
    assert [d.id for d in defects] == ["f1s1"]
    fix = dict(id="f1s1", citation=1, line=1,
               statement="bad" if case == "wrong_quote" else lines[0])

    def repair():
        return apply_trace_correction((original,), defects, {"repairs": [fix]}, root,
                                      require_statement_quotes=case != "weak_policy",
                                      match_blank_lines=case != "disabled")

    if case in ("blank", "spaces"):
        fixed, = repair()
        assert fixed.anchor == replace(original.anchor, line=3)
        assert fixed.evidence.citations[0] == original.evidence.citations[0]
        assert [step.matched_line for step in fixed.evidence.failure_path] == [1, 3]
    else:
        with pytest.raises(FindingError, match="path still unsupported"):
            repair()


def test_deleted_blocks_require_deleted_line_matching_and_round_trip_only_when_enabled():
    raw = STRICT.replace(b"trace_correction: true", b"trace_correction: true, "
                         b"match_trace_lines: true, match_deleted_lines: true, "
                         b"match_deleted_blocks: true")
    config = parse_config(raw)
    assert config.findings.match_deleted_blocks
    assert parse_config(json.dumps(config.to_dict())) == config
    assert "match_deleted_blocks" not in parse_config(STRICT).to_dict()["findings"]
    for invalid in (raw.replace(b"match_deleted_blocks: true", b"match_deleted_blocks: 1"),
                    raw.replace(b"match_deleted_lines: true", b"match_deleted_lines: false")):
        with pytest.raises(ConfigError, match="match_deleted_blocks"):
            parse_config(invalid)


@pytest.mark.parametrize("case", [
    "valid", "absent", "disabled", "weak_policy", "vague", "advisory", "other_file",
    "ambiguous", "no_match", "invalid_index", "structural", "duplicate", "reintroduced",
    "context", "split", "separate_hunks", "missing", "distant", "wide", "extra_citation",
])
def test_only_one_cited_operation_can_locate_a_deleted_block(tmp_path, case):
    from hashlib import sha256

    from test_review_inputs import save_json

    from scrutare.findings.evidence import validate_evidence
    from scrutare.findings.trace_correction import match_trace_lines
    from scrutare.findings.verdict import supported

    root = tmp_path / "review-inputs"
    source = decode(tmp_path, data())
    quote = "try:" if case == "structural" else "return 0"
    lines = ["if not items:", "    log(items)", "    " + quote]
    if case in ("distant", "wide"):
        lines[1:1] = [""] * 20
    before = "\n".join(lines) + "\n"
    if case == "duplicate":
        before += quote + "\n"
    (root / "before.txt").write_text(before)
    manifest = json.loads((root / "repository-context.json").read_text())
    manifest["revisions"]["base"] = {"sha": "b" * 40}
    sha = sha256(before.encode()).hexdigest()
    manifest["entries"].append(dict(manifest["entries"][0], side="base", revision="b" * 40,
                                     sha256=sha, artifact="before.txt"))
    save_json(root / "repository-context.json", manifest)
    patch = ["-" + line for line in lines]
    patch += ["+count = len(items)", "+return 1 / count"]
    if case == "reintroduced":
        patch[3] = "+" + quote
    if case == "context":
        patch[1] = " " + lines[1]
    if case == "split":
        patch.insert(2, "+log(items)")
    header = f"@@ -1,{len(lines)} +1,{3 if case in ('context', 'split') else 2} @@"
    if case == "separate_hunks":
        header = "@@ -1,2 +0,0 @@"
        patch.insert(2, "@@ -3 +1,2 @@")
    (root / "diff.patch").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n" +
        "\n".join([header, *patch]) + "\n")
    ev = source.evidence
    end = {"ambiguous": 3, "wide": 21, "no_match": 2}.get(case, 1)
    base = replace(ev.citations[0], side="base", revision="b" * 40, sha256=sha,
                   start_line=2 if case == "no_match" else 1, end_line=end)
    first, second = ev.failure_path
    trace = replace(ev, citations=(base, *ev.citations) if case == "extra_citation" else (base,),
                    trigger="unknown" if case == "vague" else ev.trigger,
                    failure_path=(replace(first, statement=lines[0]),
                                  replace(second, citation=2 if case == "invalid_index" else 1,
                                          statement="return 2" if case == "missing" else quote)))
    anchor = replace(source.anchor, file="b.py" if case == "other_file" else "a.py",
                     line=8 if case == "absent" else 2)
    original = validate_evidence(replace(source, anchor=anchor, evidence=trace,
                                         category="docs" if case == "advisory"
                                         else source.category), root)
    policy = parse_config(REPAIR if case == "weak_policy" else STRICT).verdict
    assert match_trace_lines((original,), policy, root, match_deleted_lines=True) == (original,)
    fixed, = match_trace_lines((original,), policy, root, match_deleted_lines=case != "disabled",
                               match_deleted_blocks=True)
    if case in ("valid", "absent"):
        assert fixed.anchor == replace(original.anchor, side="LEFT", line=1)
        assert supported(fixed, require_statement_quotes=True)
        assert replace(fixed, evidence=original.evidence, anchor=original.anchor) == original
        assert fixed.evidence.citations[0] == original.evidence.citations[0]
        assert [step.matched_line for step in fixed.evidence.failure_path] == [1, 3]
        assert [(s.statement, s.effect) for s in fixed.evidence.failure_path] == [
            (s.statement, s.effect) for s in trace.failure_path]
    else:
        assert fixed == original


@pytest.mark.parametrize("case", [
    "deleted", "base_only", "valid_right", "context", "repeated_base", "repeated_patch",
    "wrong_line", "wrong_file", "wrong_quote", "wrong_side", "structural", "weak_path",
    "uncited", "advisory", "vague", "disabled",
])
def test_only_a_unique_cited_deletion_can_change_side(tmp_path, case):
    from hashlib import sha256

    from test_failure_paths import CODE
    from test_review_inputs import save_json

    from scrutare.findings.evidence import validate_evidence
    from scrutare.findings.trace_correction import match_trace_lines
    from scrutare.findings.verdict import supported

    root = tmp_path / "review-inputs"
    source = decode(tmp_path, data())
    quote = "try:" if case == "structural" else "return 0"
    before = f"count = len(items)\nif not count:\n    {quote}\nreturn 1 / count\n"
    if case == "repeated_base":
        before += "return 0\n"
    (root / "before.txt").write_text(before)
    manifest = json.loads((root / "repository-context.json").read_text())
    manifest["revisions"]["base"] = {"sha": "b" * 40}
    sha = sha256(before.encode()).hexdigest()
    manifest["entries"].append(dict(manifest["entries"][0], side="base", revision="b" * 40,
                                     sha256=sha, artifact="before.txt"))
    save_json(root / "repository-context.json", manifest)
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
            f"@@ -2,2 +1,0 @@\n-if not count:\n-    {quote}\n")
    if case == "valid_right":
        diff = diff.replace("+1,0", "+3,1") + "+log(items)\n"
    if case == "repeated_patch":
        diff = diff.replace("+1,0", "+1,1") + "+return 0\n"
    if case == "wrong_quote":
        diff = diff.replace("return 0", "return 1")
    if case == "context":
        diff = diff.replace("+1,0", "+1,1").replace("-    return", "     return")
    (root / "diff.patch").write_text(diff)
    evidence = source.evidence
    head, = evidence.citations
    base = replace(head, side="base", revision="b" * 40, sha256=sha, end_line=3)
    first, second = evidence.failure_path
    second = replace(second, citation=2, statement=quote, effect="The guard returned zero")
    if case == "weak_path":
        first = replace(first, statement="count = len(other)")
    if case == "uncited":
        second = replace(second, citation=1, statement=CODE.decode().splitlines()[1])
    if case == "base_only":
        head = base
    trace = replace(evidence, citations=(head, base), failure_path=(first, second))
    finding = replace(source, anchor=replace(source.anchor, line=3), evidence=trace)
    if case == "advisory":
        finding = replace(finding, category="docs")
    if case == "vague":
        finding = replace(finding, evidence=replace(finding.evidence, trigger="unknown"))
    if case == "wrong_line":
        finding = replace(finding, anchor=replace(finding.anchor, line=4))
    if case == "wrong_file":
        finding = replace(finding, anchor=replace(finding.anchor, file="b.py"))
    if case == "wrong_side":
        finding = replace(finding, anchor=replace(finding.anchor, side="LEFT", line=1))
    original = validate_evidence(finding, root)
    policy = parse_config(STRICT).verdict
    assert match_trace_lines((original,), policy, root) == (original,)
    fixed, = match_trace_lines((original,), policy, root, match_deleted_lines=case != "disabled")
    if case in ("deleted", "base_only"):
        assert fixed == replace(original, anchor=replace(original.anchor, side="LEFT"))
        assert supported(fixed, require_statement_quotes=True)
        assert match_trace_lines((fixed,), policy, root, match_deleted_lines=True) == (fixed,)
    else:
        assert fixed == original


def test_statement_policy_requires_a_path_and_survives_replay(tmp_path):
    from scrutare.findings import dedupe_findings, derive_verdict
    from scrutare.replay.artifacts import parse_policy, parse_saved_verdict

    config = parse_config(STRICT)
    assert config.verdict.require_statement_quotes
    assert parse_config(json.dumps(config.to_dict())) == config
    assert parse_policy(config.to_dict()).settings == config.verdict
    assert "require_statement_quotes" not in parse_config(REPAIR).verdict.record()
    flag = b"require_statement_quotes"
    for invalid in (STRICT.replace(flag + b": true", flag + b": 1"),
                    STRICT.replace(b"require_failure_path: true", b"require_failure_path: false")):
        with pytest.raises(ConfigError, match="require_statement_quotes"):
            parse_config(invalid)
    verdict = derive_verdict(dedupe_findings((decode(tmp_path, data()),)), config.verdict)
    assert verdict.verdict == "changes_requested"
    assert parse_saved_verdict(verdict.to_bytes(), evidence_version=2).raw == verdict.to_bytes()


@pytest.mark.parametrize("operation", [
    "if (!ready) return;", "return fallback()", "except: recover()", "else if (locked) {",
    "#count = items.length;", "try: send()", "/* cache */ commit();", "return '--';",
])
def test_statement_filter_preserves_real_operations(operation):
    from scrutare.findings.verdict import statement_quote

    assert statement_quote(operation)


@pytest.mark.parametrize("header", [
    "try:", "try:  # cleanup", "} else {", "finally {", "except:", "catch (err) {",
    "// the result was saved", "# count becomes zero", "/* cleanup */",
])
def test_structural_quotes_cannot_support_a_blocker_or_a_repair(tmp_path, header):
    from hashlib import sha256

    from scrutare.findings import dedupe_findings, derive_verdict
    from scrutare.findings.trace_correction import apply_trace_correction, trace_defects

    policy = parse_config(STRICT).verdict
    code = (header + "\nreturn 1 / count\ncount = len(items)\n").encode()
    row = data()
    row["evidence"]["citations"][0]["sha256"] = sha256(code).hexdigest()
    row["evidence"]["failure_path"][0]["statement"] = header
    finding = decode(tmp_path, row, code)
    assert decide(finding).verdict == "changes_requested"  # previous recorded policy
    assert derive_verdict(dedupe_findings((finding,)), policy).rule == "insufficient_evidence"
    defects = trace_defects((finding,), policy)
    assert [(d.step, d.reason) for d in defects] == [(1, "structural_statement")]
    repair = dict(id="f1s1", citation=1, line=1, statement=header)
    with pytest.raises(FindingError, match="unsupported"):
        apply_trace_correction((finding,), defects, {"repairs": [repair]},
                               tmp_path / "review-inputs", require_statement_quotes=True)


@pytest.mark.parametrize("miss", [False, True])
def test_sole_quoted_patch_line_can_replace_a_different_cited_branch(tmp_path, miss):
    from hashlib import sha256

    from scrutare.findings.trace_correction import match_trace_lines

    code = b"count = len(items)\nif debug: log(count)\nreturn 1 / count\n"
    row = data()
    ev = row["evidence"]
    ref = ev["citations"][0]
    ref.update(sha256=sha256(code).hexdigest(), end_line=1)
    ev["citations"].extend([dict(ref, start_line=n, end_line=n) for n in (2, 1 if miss else 3)])
    ev["failure_path"][1]["citation"] = 3
    finding = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    (root / "diff.patch").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -2 +2,2 @@\n-return 1\n+if debug: log(count)\n+return 1 / count\n")
    assert match_trace_lines((finding,), parse_config(REPAIR).verdict, root) == (finding,)
    fixed, = match_trace_lines((finding,), parse_config(STRICT).verdict, root)
    assert fixed.anchor == replace(finding.anchor, line=3)
    assert fixed.evidence.citations[:3] == finding.evidence.citations
    assert [s.matched_line for s in fixed.evidence.failure_path] == [1, 3]
    assert decide(fixed).verdict == "changes_requested"


@pytest.mark.parametrize("mode", ["two_candidates", "uncited", "distant", "repeated"])
def test_strict_matching_leaves_unsafe_anchor_moves_for_review(tmp_path, mode):
    from hashlib import sha256

    from scrutare.findings.trace_correction import match_trace_lines

    lines = ["count = len(items)", "log(items)", "return 1 / count"]
    if mode == "distant":
        lines[2:2] = ["audit()"] * 22
    if mode == "repeated":
        lines.append(lines[2])
    code = ("\n".join(lines) + "\n").encode()
    row = data()
    ev = row["evidence"]
    ref = ev["citations"][0]
    ref.update(sha256=sha256(code).hexdigest(), end_line=1 if mode == "uncited" else 2)
    line = lines.index("return 1 / count") + 1
    ev["citations"].append(dict(ref, start_line=line, end_line=line))
    ev["failure_path"][1]["citation"] = 2
    finding = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    start = 1 if mode == "two_candidates" else 2
    (root / "diff.patch").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        f"@@ -{start} +{start},{len(lines)-start+1} @@\n-return 1\n"
        + "".join(f"+{line}\n" for line in lines[start-1:]))
    assert match_trace_lines((finding,), parse_config(STRICT).verdict, root) == (finding,)


def test_repair_requires_checked_reads_and_failure_paths():
    assert "trace_correction" not in parse_config(CONFIG).to_dict()["findings"]
    config = parse_config(REPAIR)
    assert config.findings.trace_correction and parse_config(json.dumps(config.to_dict())) == config
    for invalid in (REPAIR.replace(b"trace_correction: true", b"trace_correction: 1"),
                    REPAIR.replace(b"cited_reads: true", b"cited_reads: false"),
                    REPAIR.replace(b"require_failure_path: true", b"require_failure_path: false"),
                    REPAIR.replace(b"provider: openai", b"provider: anthropic")):
        with pytest.raises(ConfigError, match="trace_correction"):
            parse_config(invalid)


def original(tmp_path):
    row = data()
    row["evidence"]["failure_path"][1].update(citation=0, statement="return 1 / size")
    return decode(tmp_path, row)


def test_one_based_repair_cannot_change_the_claim_or_effect(tmp_path):
    from scrutare.findings.trace_correction import apply_trace_correction, trace_defects

    config = parse_config(REPAIR)
    finding = original(tmp_path)
    assert decide(finding).verdict == "escalated"
    defects = trace_defects((finding,), config.verdict)
    assert [(d.id, d.reason, d.citations) for d in defects] == [("f1s2", "citation_index", 1)]
    repaired, = apply_trace_correction((finding,), defects, {"repairs": [FIX]},
                                       tmp_path / "review-inputs")
    assert decide(repaired).verdict == "changes_requested"
    assert repaired.evidence.failure_path[1].matched_line == 2
    assert repaired.evidence.failure_path[1].effect == finding.evidence.failure_path[1].effect
    assert replace(repaired, evidence=finding.evidence) == finding
    assert finding.evidence.failure_path[1].matched_line is None
    assert not trace_defects((repaired,), config.verdict)
    assert not trace_defects((replace(finding, category="docs"),), config.verdict)


@pytest.mark.parametrize("repairs", [
    [], [FIX, FIX], [dict(FIX, id="f1s1")], [dict(FIX, id="unknown")],
    [dict(FIX, citation=True)], [dict(FIX, citation=0)], [dict(FIX, citation=2)],
    [dict(FIX, effect="changed claim")], [dict(FIX, line=1)], [dict(FIX, line=300)],
    [dict(FIX, statement="return 1 / size")], [dict(FIX, line=False)],
])
def test_a_bad_repair_leaves_the_original_weak(tmp_path, repairs):
    from scrutare.findings.trace_correction import apply_trace_correction, trace_defects

    before = original(tmp_path)
    issues = trace_defects((before,), parse_config(REPAIR).verdict)
    with pytest.raises(FindingError):
        apply_trace_correction((before,), issues, {"repairs": repairs},
                               tmp_path / "review-inputs")
    assert decide(before).rule == "insufficient_evidence"


def test_only_a_previously_cited_source_can_supply_an_exact_line(tmp_path):
    from scrutare.findings.trace_correction import apply_trace_correction, trace_defects

    row = data()
    row["evidence"]["citations"][0]["end_line"] = 1
    finding = decode(tmp_path, row)
    defects = trace_defects((finding,), parse_config(REPAIR).verdict)
    assert defects[0].reason == "unmatched_statement"
    repaired, = apply_trace_correction((finding,), defects, {"repairs": [FIX]},
                                       tmp_path / "review-inputs")
    assert repaired.evidence.citations[0] == finding.evidence.citations[0]
    assert repaired.evidence.citations[1] == replace(
        finding.evidence.citations[0], start_line=2, end_line=2)
    assert decide(repaired).verdict == "changes_requested"


@pytest.mark.parametrize("extra", [
    b"", b"if not count:\n    return 1 / count\n", b"if not count: return 1 / count\n",
])
def test_line_hints_identify_only_unique_matches_without_joining_evidence(tmp_path, extra):
    from hashlib import sha256

    from scrutare.findings.trace_correction import (
        trace_correction_prompt,
        trace_defects,
        trace_repair_request,
    )

    code = b"count = len(items)\nif not count:\n    return 1 / count\n" + extra
    row = data()
    ev = row["evidence"]
    ev["citations"][0].update(sha256=sha256(code).hexdigest(), start_line=2, end_line=2)
    ev["failure_path"][1]["statement"] = "if not count: return 1 / count"
    finding = decode(tmp_path, row, code)
    defects = trace_defects((finding,), parse_config(STRICT).verdict)
    root = tmp_path / "review-inputs"
    expected = {"f1s1": {"citation": 1, "lines": [1]}}
    if not extra:
        expected["f1s2"] = {"citation": 1, "lines": [2, 3]}
    # Both historical prompts keep their original free-text repair contract.
    for prompt in (trace_correction_prompt(defects),
                   trace_correction_prompt(defects, line_hints=expected)):
        repair = trace_repair_request(defects, (finding,), root, strict=True,
                                      recorded_prompt=prompt)
        assert repair.prompt == prompt and "return 1 / count" not in prompt
        assert repair.schema["required"] == ["repairs"]
        assert repair.references({"repairs": [FIX]}) == {"repairs": [FIX]}
    current = trace_repair_request(defects, (finding,), root, strict=True)
    assert current.schema["required"] == (["repairs"] if extra else ["lines"])
    assert decide(finding).rule == "insufficient_evidence"


def test_line_selection_binds_each_id_to_its_own_original_source_and_effect(tmp_path):
    from hashlib import sha256

    from scrutare.findings.trace_correction import (
        apply_trace_correction,
        trace_defects,
        trace_repair_request,
    )

    code = b"count = len(items)\nif not count:\n    return 1 / count\n"
    row = data()
    row["line"] = 3
    ev = row["evidence"]
    ev["citations"][0].update(sha256=sha256(code).hexdigest(), start_line=2, end_line=2)
    ev["failure_path"][1]["statement"] = "if not count: return 1 / count"
    finding = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    defects = trace_defects((finding,), parse_config(STRICT).verdict)
    repair = trace_repair_request(defects, (finding,), root, strict=True)
    assert "return 1 / count" not in repair.prompt
    assert "return 1 / count" not in json.dumps(repair.schema)
    answer = {"lines": {"f1s1": 1, "f1s2": 3}}
    fixed, = apply_trace_correction((finding,), defects, repair.references(answer), root,
                                    require_statement_quotes=True)
    first, second = fixed.evidence.failure_path
    assert (first.matched_line, second.matched_line) == (1, 3)
    assert second.statement == "    return 1 / count"
    assert second.effect == "Division raises" and fixed.anchor == finding.anchor
    assert decide(fixed).verdict == "changes_requested"
    for bad in [
        {"lines": {"f1s1": 1, "f1s2": 0}}, {"lines": {"f1s1": 3, "f1s2": 1}},
        {"lines": {"f1s1": True, "f1s2": 3}}, {"lines": {"f1s1": 1, "f1s2": 3.0}},
        {"lines": {"f1s2": 3}}, {"lines": dict(answer["lines"], f2s1=3)},
        dict(answer, statement="ignored"), {"repairs": [FIX]}, None,
    ]:
        with pytest.raises(FindingError):
            repair.references(bad)
    # A real line still cannot replace a missing anchor.
    with pytest.raises(FindingError, match="unsupported"):
        apply_trace_correction((finding,), defects,
                               repair.references({"lines": {"f1s1": 1, "f1s2": 2}}),
                               root, require_statement_quotes=True)


@pytest.mark.parametrize("hunks,offered", [
    ("@@ -1 +1,2 @@\n count = len(items)\n+return 1 / count\n"
     "@@ -2,0 +4 @@\n+return 1 / count\n", True),
    ("@@ -1,2 +1,4 @@\n count = len(items)\n+return 1 / count\n # more\n"
     "+return 1 / count\n", False),
    ("@@ -1,2 +1,2 @@\n-count = 0\n+count = len(items)\n return 1 / count\n"
     "@@ -3,0 +4 @@\n+return 1 / count\n", False),
])
def test_a_duplicate_requires_one_change_in_the_original_hunk(tmp_path, hunks, offered):
    from hashlib import sha256

    from scrutare.findings.trace_correction import (
        apply_trace_correction,
        trace_defects,
        trace_repair_request,
    )

    code = b"count = len(items)\nreturn 1 / count\n# more\nreturn 1 / count\n"
    row = data()
    row["line"] = 1
    row["evidence"]["citations"][0].update(end_line=1, sha256=sha256(code).hexdigest())
    finding = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    (root / "diff.patch").write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n" + hunks)
    defects = trace_defects((finding,), parse_config(STRICT).verdict)
    request = trace_repair_request(defects, (finding,), root, strict=True)
    if not offered:
        assert request.schema["required"] == ["repairs"]
        return
    assert request.schema["required"] == ["lines"]
    with pytest.raises(FindingError):
        request.references({"lines": {"f1s2": 4}})
    fixed, = apply_trace_correction((finding,), defects, request.references({"lines": {"f1s2": 2}}),
                                    root, require_statement_quotes=True)
    assert fixed.anchor == finding.anchor
    assert fixed.evidence.failure_path[1].matched_line == 2


def test_no_repair_invites_an_invented_input_or_effect(tmp_path):
    from scrutare.findings.trace_correction import trace_defects

    finding = original(tmp_path)
    assert not trace_defects((replace(finding, evidence=replace(
        finding.evidence, trigger="unknown")),), parse_config(REPAIR).verdict)


def test_local_matching_is_opt_in_and_requires_checked_traces():
    assert "match_trace_lines" not in parse_config(REPAIR).to_dict()["findings"]
    enabled = REPAIR.replace(b"trace_correction: true",
                             b"trace_correction: true, match_trace_lines: true")
    cfg = parse_config(enabled)
    assert cfg.findings.match_trace_lines and parse_config(json.dumps(cfg.to_dict())) == cfg
    for invalid in (enabled.replace(b"trace_correction: true", b"trace_correction: false"),
                    enabled.replace(b"match_trace_lines: true", b"match_trace_lines: 1")):
        with pytest.raises(ConfigError, match="match_trace_lines"):
            parse_config(invalid)


def test_unique_match_fixes_only_the_misplaced_quote_and_preserves_the_claim(tmp_path):
    from test_failure_paths import DIFF

    from scrutare.findings.trace_correction import match_trace_lines

    row = data()
    row["evidence"]["citations"][0]["end_line"] = 1
    finding = decode(tmp_path, row)
    root = tmp_path / "review-inputs"
    (root / "diff.patch").write_text(DIFF)
    policy = parse_config(REPAIR).verdict
    assert decide(finding).verdict == "escalated"
    repaired, = match_trace_lines((finding,), policy, root)
    assert decide(repaired).verdict == "changes_requested"
    assert repaired.evidence.citations[0] == finding.evidence.citations[0]
    assert repaired.evidence.failure_path[1] == replace(
        finding.evidence.failure_path[1], matched_line=2, citation=2)
    assert replace(repaired, evidence=finding.evidence) == finding
    assert match_trace_lines((repaired,), policy, root) == (repaired,)


@pytest.mark.parametrize("mode", ["duplicate", "off_diff", "vague", "unknown", "ambiguous"])
def test_no_local_repair_for_an_ambiguous_or_unsupported_claim(tmp_path, mode):
    from hashlib import sha256

    from test_failure_paths import CODE, DIFF

    from scrutare.findings.trace_correction import match_trace_lines

    row = data()
    ev = row["evidence"]
    ev["citations"][0]["end_line"] = 1
    code = CODE
    patch = DIFF
    if mode == "duplicate":
        code += b"  return 1 / count\n"
    elif mode == "off_diff":
        patch = DIFF.replace("+1,2", "+1,1").replace("+return 1 / count\n", "")
    elif mode == "vague":
        ev["trigger"] = "unknown"
    elif mode == "unknown":
        ev["failure_path"][1]["statement"] = "return 1 / size"
    else:
        code = b"count = 0\n" + CODE
        row["line"] = 1
        patch = DIFF.replace("+1,2", "+1,3").replace("-return 1\n", "-return 1\n+count = 0\n")
    ev["citations"][0]["sha256"] = sha256(code).hexdigest()
    finding = decode(tmp_path, row, code)
    root = tmp_path / "review-inputs"
    (root / "diff.patch").write_text(patch)
    assert match_trace_lines((finding,), parse_config(REPAIR).verdict, root) == (finding,)
