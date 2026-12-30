"""Drive the native session, read checks, source matches, preview and replay offline."""
import asyncio
import json
from hashlib import sha256

import pytest
from test_contract_context import RAW
from test_nare_cli_integration import installed as installed
from test_nare_cli_integration import offline_runtime, text, tool
from test_post_review import REF, SHA
from test_review_run import service
from test_targeted_review import Project

from scrutare.config import parse_config
from scrutare.engine.repository_context import _artifact
from scrutare.replay import replay_run

SOURCE = """function display(row) {
  const title = row.title;
  return title.toUpperCase();
}
"""
CONFIG = RAW.replace(
    b"model: default-model", b"model: offline-model, provider: openai, base_url: https://offline.invalid/v1"
).replace(b"evidence: v2", b"evidence: v2, citation_check: session, cited_reads: true")


@pytest.mark.parametrize("accurate,repair", [
    (True, None), (False, None), (True, "unneeded"), (False, "valid"), (False, "invalid"),
    (False, "decline"), (False, "malformed"), (False, "split"), (False, "decline_line"),
    (False, "timeout"), (True, "verify"), (False, "weak"), (True, "bad_example"),
])
def test_trace_is_verified_on_both_live_decode_and_replay(
        tmp_path, installed, accurate, repair, capsys):
    project = Project(SOURCE)
    project.content["api.md"] = b"display({}) returns an empty string when title is absent.\n"
    paths = ("src/page.js", "api.md")
    citations = [
        dict(side="head", revision=SHA, path=path, start_line=start, end_line=end,
             sha256=sha256(project.content[path]).hexdigest())
        for path, start, end in [(paths[0], 2, 3), (paths[1], 1, 1)]
    ]
    steps = [
        dict(citation=1, statement="const title = row.title;", effect="title is undefined"),
        dict(citation=1, statement="return title.toUpperCase();" if accurate else "return title;",
             effect="The method call raises TypeError"),
    ]
    evidence = dict(version=2, trigger="display({})", preconditions=[],
                    expected="Returns an empty string", observed="Throws a TypeError",
                    impact="The page fails to render", citations=citations, failure_path=steps)
    finding = dict(file=paths[0], line=3, side="RIGHT", category="correctness",
                   problem="Missing title crashes the page", reason="The API permits an empty row",
                   evidence=evidence)
    replies = [tool(), tool(args={"path": "sources.jsonl"}, call_id="index"),
               *(tool(args={"path": _artifact("head", path)}, call_id=f"source{i}")
                 for i, path in enumerate(paths)), text({"findings": [finding]})]
    raw = CONFIG
    verifying = repair in ("verify", "weak", "bad_example")
    if verifying:
        raw = raw.replace(b"require_failure_path: true", b"require_failure_path: true, "
                          b"require_statement_quotes: true, require_verified_examples: true")
        raw = raw.replace(b"targeted: true", b"targeted: true, compare_behavior: true")
        evidence.update(trigger='{"given":{"row":{}},"observe":"display"}',
                        expected="empty", observed="TypeError")
        if repair == "bad_example":
            evidence["trigger"] = '{"given":{}, "given":{"row":{}}, "observe":"display"}'
        replies[-1] = text({"findings": [finding]})
    elif repair:
        raw = CONFIG.replace(b"cited_reads: true", b"cited_reads: true, trace_correction: true")
        raw = raw.replace(b"targeted: true", b"targeted: true, short_paths: true")
        if repair in ("valid", "timeout"):
            seconds = b"0.5" if repair == "timeout" else b"30"
            raw = raw.replace(b"trace_correction: true", b"trace_correction: true, "
                              b"trace_correction_timeout_seconds: " + seconds)
        if repair in ("split", "decline_line"):
            raw = raw.replace(b"require_failure_path: true",
                              b"require_failure_path: true, require_statement_quotes: true")
            steps[1]["statement"] = "const title = row.title; return title.toUpperCase();"
        elif not accurate:
            steps[1]["citation"] = 0
        replies = [tool(args={"path": "review.txt"}),
                   tool(args={"path": "f002.txt"}, call_id="source"),
                   tool(args={"path": "f003.txt"}, call_id="contract"),
                   text({"findings": [finding]})]
    runtime = offline_runtime(tmp_path, installed, default={"replies": replies})
    if repair and not verifying:
        spec_file = tmp_path / "offline-spec.json"
        spec = json.loads(spec_file.read_text())
        fixed = dict(id="f1s2", citation=1, line=3, statement="return title.toUpperCase();")
        if repair == "invalid":
            fixed["line"] = 2
        response = {"repairs": [] if repair == "decline" else [fixed]}
        if repair in ("split", "decline_line"):
            response = {"lines": {"f1s2": 3 if repair == "split" else 0}}
        if repair == "malformed":
            response = {"findings": []}
        resumed = [text(response)]
        if repair == "malformed":
            # Nare asks for a summary at the turn cap. Never accept it as a second repair.
            resumed.append(text({"repairs": [fixed]}))
        spec["scenarios"] = [dict(
            purpose="review", attempt="attempt-0001", prompt_prefix="Repair only",
            scenario={"replies": resumed, "delay_seconds": 3 if repair == "timeout" else 0})]
        spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=project))
    root = result.run_dir
    strong = (accurate or repair in ("valid", "split")) and not verifying
    expected = "changes_requested" if strong else "escalated"
    assert result.verdict == expected
    row = json.loads((root / "verdict.json").read_bytes())["findings"][0]
    assert row["blocking"] is strong
    path = row["sources"][0]["evidence"]["failure_path"]
    assert [s["matched_line"] for s in path] == [2, 3 if accurate or strong else None]
    if repair == "split":
        assert path[1]["statement"] == "  return title.toUpperCase();"
        assert path[1]["effect"] == "The method call raises TypeError"
    if repair == "decline_line":
        assert path[1]["statement"] == steps[1]["statement"]
    replay = replay_run(root)
    assert replay.exit_code == 0 and replay.verdict.verdict == expected
    if verifying:
        _verify_example(root, tmp_path, capsys, repair)
        return
    attempt, = (root / "sessions").glob("*/attempt-0001")
    request = attempt / "trace-correction.json"
    if repair == "timeout":
        record = json.loads((attempt / "result.json").read_text())
        assert record["trace_correction"]["outcome"] == "timed_out"
        assert record["accounting_complete"] is False
        assert record["usage"]["total"] == 60
        assert record["status"] == "partial"
        assert record["findings"][0]["evidence"]["trigger"] == "display({})"
        saved = json.loads(request.read_bytes())
        assert saved["timeout_seconds"] == 0.5
        request.write_text(json.dumps(dict(saved, timeout_seconds=30)))
        assert replay_run(root).exit_code != 0
        request.write_text(json.dumps(saved))
        record["findings"][0]["evidence"]["trigger"] = "display({title: 0})"
        (attempt / "result.json").write_text(json.dumps(record))
        assert replay_run(root).exit_code != 0
        return
    if repair and not accurate:
        record = json.loads((attempt / "result.json").read_text())
        assert record["trace_correction"]["outcome"] == (
            "corrected" if strong else "retained")
        saved = json.loads(request.read_text())
        argv = saved["argv"]
        if repair in ("split", "decline_line"):
            assert '"f1s2":{"citation":1,"lines":[2,3]}' in saved["prompt"]
            assert "const title" not in saved["prompt"]
        assert argv[argv.index("--tools") + 1] == "none"
        assert argv[argv.index("--max-turns") + 1] == "1"
        assert "--check-command" not in argv
        calls = 2 if repair == "malformed" else 1
        assert record["usage"]["total"] == 15 * (4 + calls)
        assert len(json.loads((attempt / "offline-observations.resume.json")
                              .read_text())["calls"]) == calls
        before = request.read_bytes()
        if repair in ("split", "decline_line"):
            prompt_file = attempt / "trace-correction.prompt.txt"
            original_prompt = saved["prompt"]

            def change_prompt(prompt):
                prompt_file.write_text(prompt)
                request.write_text(json.dumps(dict(
                    saved, prompt=prompt, prompt_sha256=sha256(prompt.encode()).hexdigest())))

            # A consistent prompt and digest still cannot add an unverified choice.
            change_prompt(original_prompt.replace("[2,3]", "[1,2]"))
            assert replay_run(root).exit_code != 0
            prompt_file.write_text(original_prompt)
            request.write_bytes(before)
            schema_file = attempt / "trace-correction.schema.json"
            schema = json.loads(schema_file.read_bytes())
            assert schema["required"] == ["lines"]
            options = schema["properties"]["lines"]["properties"]["f1s2"]["enum"]
            assert set(options) == {0, 2, 3}
            options.append(4)
            schema_file.write_text(json.dumps(schema))
            assert replay_run(root).exit_code != 0
        else:
            request.write_bytes(before.replace(b"citation_index", b"unsupported"))
            assert replay_run(root).exit_code != 0
        request.write_bytes(before)
    else:
        assert not request.exists() and not (attempt / "correction.stdout.jsonl").exists()
    original = json.loads((root / "verdict.json").read_bytes())
    original["findings"][0]["sources"][0]["evidence"]["failure_path"][0]["matched_line"] = 3
    (root / "verdict.json").write_text(json.dumps(original))
    assert replay_run(root).exit_code != 0


def _verify_example(root, tmp_path, capsys, mode):
    from scrutare.interfaces.cli import main

    capsys.readouterr()
    original = (root / "verdict.json").read_bytes()
    export = ["regression", "examples", str(root)]
    assert main(export) == 0
    packet = json.loads(capsys.readouterr().out)
    assert "TypeError" not in json.dumps(packet) and "empty" not in json.dumps(packet)
    base, head = tmp_path / "base.json", tmp_path / "head.json"
    cmd = ["regression", "verify-examples", str(root), "--base", str(base), "--head", str(head)]

    def observe(path, side, value):
        rows = {t["id"]: value for t in packet["tests"]}
        path.write_text(json.dumps({"revision": packet[side], "observations": rows}))

    if mode == "bad_example":
        assert packet["tests"] == []
    else:
        example, = packet["tests"]
        assert example["given"] == {"row": {}} and example["observe"] == "display"
    for before, after, status in [
        ("empty", "TypeError", "confirmed"), ("empty", "empty", "unchanged"),
        ("invalid", "TypeError", "mismatch"), ("empty", "other", "mismatch"),
        (None, "TypeError", "inconclusive"), ("empty", {"blocked_by": "schema"}, "unreachable"),
    ]:
        observe(base, "base", before)
        observe(head, "head", after)
        blocks = mode == "verify" and status == "confirmed"
        assert main(cmd) == (1 if blocks else 2)
        result = json.loads(capsys.readouterr().out)
        assert result["verdict"] == ("changes_requested" if blocks else "escalated")
        row, = result["examples"]
        assert row["status"] == ("invalid_example" if mode == "bad_example" else status)
        assert row["blocking"] is blocks
    observe(head, "base", "TypeError")
    assert main(cmd) == 2 and capsys.readouterr().out == ""
    head.write_text(json.dumps({"revision": packet["head"], "observations": {"stale": "x"}}))
    assert main(cmd) == 2 and capsys.readouterr().out == ""
    assert (root / "verdict.json").read_bytes() == original
    (root / "verdict.json").write_bytes(b"{}")
    assert main(export) == 2 and capsys.readouterr().out == ""


class OneChangedLine(Project):
    def get_diff(self, ref):
        return ("diff --git a/src/page.js b/src/page.js\n--- a/src/page.js\n+++ b/src/page.js\n"
                "@@ -3 +3 @@\n-  return title;\n+  return title.toUpperCase();\n")


@pytest.mark.parametrize("case", ["missing", "invalid", "advisory", "corrected", "legacy",
                                  "other_blocker", "recovered"])
def test_unplaced_blockers_and_local_recovery_in_panel_and_replay(tmp_path, installed, case):
    from test_session_wrapup import blocker

    from scrutare.replay import ReplayError

    answer = blocker()
    row = answer["findings"][0]
    row["line"] = 2  # Captured source, outside the only hunk.
    if case == "advisory":
        row["category"] = "style"
    if case == "other_blocker":
        answer["findings"].append(blocker()["findings"][0])
    raw = CONFIG
    if case != "legacy":
        raw = raw.replace(b"require_anchor_evidence: true",
                          b"require_anchor_evidence: true, escalate_dropped_blockers: true")
    if case == "recovered":
        row["evidence"]["citations"][0]["end_line"] = 2
        raw = raw.replace(b"cited_reads: true", b"cited_reads: true, trace_correction: true, "
                          b"match_trace_lines: true, match_off_patch_lines: true")
        raw = raw.replace(b"require_failure_path: true",
                          b"require_failure_path: true, require_statement_quotes: true")
    runtime = offline_runtime(tmp_path, installed, default={"replies": [
        tool(args={"path": _artifact("head", "src/page.js")}), text(answer)]})
    spec_file = tmp_path / "offline-spec.json"
    spec = json.loads(spec_file.read_text())
    correction = dict(request_id="r0001", file="src/page.js", side="RIGHT",
                      line=3 if case == "corrected" else 2)
    replies = [] if case == "missing" else [correction]
    spec["scenarios"] = [dict(purpose="reanchor", attempt="attempt-0002",
                              prompt_prefix="Correct only the anchors",
                              scenario={"replies": [text({"corrections": replies})]})]
    spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=OneChangedLine(SOURCE)))
    root = result.run_dir
    verdict = json.loads((root / "verdict.json").read_bytes())
    expected = ("approve" if case in ("advisory", "legacy") else
                "escalated" if case in ("invalid", "missing") else "changes_requested")
    assert result.verdict == expected
    assert replay_run(root).exit_code == 0
    preview = json.loads((root / "result.json").read_bytes())["preview"]
    if case == "recovered":
        assert not list(root.glob("sessions/*/attempt-0002"))
        assert not list(root.glob("sessions/*/attempt-*/trace-correction.json"))
        assert verdict["findings"][0]["line"] == 3
    if case in ("invalid", "missing", "other_blocker"):
        assert verdict["dropped_blockers"] == 1
        assert "outside the patch" in preview["body"]
        if case != "other_blocker":
            assert verdict["rule"] == "insufficient_evidence"
            assert not preview["comments"] and not verdict["findings"]
        panel = json.loads((root / "panel.json").read_bytes())
        panel["verification"]["dropped"] = []
        (root / "panel.json").write_text(json.dumps(panel))
        with pytest.raises(ReplayError, match="anchor"):
            replay_run(root)
    else:
        assert "dropped_blockers" not in verdict


RECHECK = CONFIG.replace(
    b"cited_reads: true", b"cited_reads: true, trace_correction: true, match_trace_lines: true, "
    b"match_reanchored_lines: true"
).replace(b"require_failure_path: true",
          b"require_failure_path: true, require_statement_quotes: true")


def test_recheck_requires_panel():
    from scrutare.config import ConfigError

    with pytest.raises(ConfigError, match="match_reanchored_lines"):
        parse_config(RECHECK.replace(b", targeted: true", b"") + b"strategy: iterative\n")


class TwoChangedLines(Project):
    def get_diff(self, ref):
        return ("diff --git a/src/page.js b/src/page.js\n--- a/src/page.js\n+++ b/src/page.js\n"
                "@@ -2 +2,2 @@\n-  return row.title;\n+  const title = row.title;\n"
                "+  return title.toUpperCase();\n")


@pytest.mark.parametrize("case", ["repair", "opt_out", "ambiguous", "choices", "decline"])
def test_panel_rechecks_only_unique_quotes_after_reanchoring(tmp_path, installed, case):
    from test_session_wrapup import blocker

    from scrutare.replay import ReplayError

    source = SOURCE + ("  const title = row.title;\n" if case == "ambiguous" else "")
    answer = blocker()
    row = answer["findings"][0]
    row["line"] = 1
    row["evidence"]["citations"][0].update(
        start_line=1, end_line=1, sha256=sha256(source.encode()).hexdigest())
    raw = RECHECK.replace(b", match_reanchored_lines: true", b"") if case == "opt_out" else RECHECK
    multiple = case in ("choices", "decline")
    if multiple:
        raw = raw.replace(b"match_trace_lines: true",
                          b"match_trace_lines: true, match_off_patch_lines: true")
        raw = raw.replace(b"require_anchor_evidence: true",
                          b"require_anchor_evidence: true, escalate_dropped_blockers: true")
    runtime = offline_runtime(tmp_path, installed, default={"replies": [
        tool(args={"path": _artifact("head", "src/page.js")}), text(answer)]})
    spec_file = tmp_path / "offline-spec.json"
    spec = json.loads(spec_file.read_text())
    correction = dict(request_id="r0001", file="src/page.js", side="RIGHT", line=3)
    corrections = [] if case == "decline" else [correction]
    spec["scenarios"] = [
        dict(purpose="review", attempt="attempt-0001", prompt_prefix="Repair only",
             scenario={"replies": [text({"repairs": []})]}),
        dict(purpose="reanchor", attempt="attempt-0002", prompt_prefix="Correct only the anchors",
             scenario={"replies": [text({"corrections": corrections})]})]
    spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime,
        capture_client=TwoChangedLines(source) if multiple else OneChangedLine(source)))
    root = result.run_dir
    first, second = sorted(root.glob("sessions/*/attempt-*"))
    assert second.name == "attempt-0002"
    invocation = json.loads((second / "invocation.json").read_bytes())
    argv = invocation["argv"]
    prompt = ((second / "task-prompt.txt").read_text() if "--prompt-file" in argv else argv[2])
    task, _ = json.JSONDecoder().raw_decode(prompt.split("\n", 1)[1])
    request, = task["requests"]
    assert request["request_id"] == "r0001" and request["original"]["line"] == 1
    if multiple:
        assert request["supported_lines"] == [2, 3]
    elif case == "repair":
        assert request["supported_lines"] == [3]
    else:
        assert "supported_lines" not in request
    original = json.loads((first / "result.json").read_bytes())["findings"][0]
    assert original["line"] == 1
    assert all(step["matched_line"] is None for step in original["evidence"]["failure_path"])
    if case == "decline":
        verdict = json.loads((root / "verdict.json").read_bytes())
        assert result.verdict == "escalated" and verdict["dropped_blockers"] == 1
        assert not verdict["findings"] and replay_run(root).exit_code == 0
        return
    fixed = case in ("repair", "choices")
    assert result.verdict == ("changes_requested" if fixed else "escalated")
    finding, = json.loads((root / "verdict.json").read_bytes())["findings"]
    assert finding["line"] == 3 and finding["blocking"] is fixed
    trace = finding["sources"][0]["evidence"]["failure_path"]
    assert [s["matched_line"] for s in trace] == ([2, 3] if fixed else [None, None])
    assert replay_run(root).exit_code == 0
    if fixed:
        panel = json.loads((root / "panel.json").read_bytes())
        panel["verification"]["accepted"][0]["evidence"] = original["evidence"]
        (root / "panel.json").write_text(json.dumps(panel))
        with pytest.raises(ReplayError, match="anchor"):
            replay_run(root)


def test_unique_quote_can_move_a_misplaced_anchor_on_the_same_diff_side(tmp_path, installed):
    from test_session_wrapup import blocker

    answer = blocker()
    row = answer["findings"][0]
    row["line"] = 1
    evidence = row["evidence"]
    evidence["citations"][0].update(start_line=1, end_line=1)
    evidence["citations"].append(dict(evidence["citations"][0], start_line=2, end_line=2))
    evidence["failure_path"][0]["citation"] = 2
    raw = CONFIG.replace(b"cited_reads: true",
                         b"cited_reads: true, trace_correction: true, match_trace_lines: true")
    runtime = offline_runtime(tmp_path, installed, default={"replies": [
        tool(args={"path": _artifact("head", "src/page.js")}), text(answer)]})
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=Project(SOURCE)))
    attempt, = result.run_dir.glob("sessions/*/attempt-0001")
    record = json.loads((attempt / "result.json").read_bytes())
    assert result.verdict == "changes_requested"
    assert not record["trace_correction"]["offered"]
    assert record["findings"][0]["line"] == 3
    assert record["findings"][0]["side"] == "RIGHT"
    assert not (attempt / "trace-correction.json").exists()
    assert replay_run(result.run_dir).exit_code == 0
    record["findings"][0]["line"] = 2
    (attempt / "result.json").write_text(json.dumps(record))
    assert replay_run(result.run_dir).exit_code != 0


def test_correction_keeps_the_claim_and_replays_the_blank_line_move(tmp_path, installed):
    from test_session_wrapup import blocker

    source = SOURCE.replace("  const", "\n  const")
    answer = blocker()
    row = answer["findings"][0]
    row["line"] = 2
    ev = row["evidence"]
    ev["citations"][0].update(sha256=sha256(source.encode()).hexdigest(), end_line=4)
    fix = dict(id="f1s1", citation=1, line=3, statement=ev["failure_path"][0]["statement"])
    ev["failure_path"][0]["statement"] = "const title = data.title;"
    raw = CONFIG.replace(b"cited_reads: true", b"cited_reads: true, trace_correction: true, "
                         b"match_trace_lines: true, match_blank_lines: true")
    raw = raw.replace(b"require_failure_path: true",
                      b"require_failure_path: true, require_statement_quotes: true")
    runtime = offline_runtime(tmp_path, installed, default={"replies": [
        tool(args={"path": _artifact("head", "src/page.js")}), text(answer)]})
    spec_file = tmp_path / "offline-spec.json"
    spec = json.loads(spec_file.read_text())
    spec["scenarios"] = [dict(
        purpose="review", attempt="attempt-0001", prompt_prefix="Repair only",
        scenario={"replies": [text({"repairs": [fix]})]})]
    spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=Project(source)))
    attempt, = result.run_dir.glob("sessions/*/attempt-0001")
    record = json.loads((attempt / "result.json").read_bytes())
    assert record["trace_correction"]["outcome"] == "corrected"
    finding, = record["findings"]
    assert (finding["problem"], finding["side"], finding["line"]) == (row["problem"], "RIGHT", 3)
    assert result.verdict == "changes_requested"
    assert replay_run(result.run_dir).exit_code == 0
    finding["line"] = 4
    (attempt / "result.json").write_text(json.dumps(record))
    assert replay_run(result.run_dir).exit_code != 0


@pytest.mark.parametrize("mode", ["both", "quote_only", "anchor_only", "unread", "disabled"])
def test_repair_matches_read_lines_and_comment_together(tmp_path, installed, mode):
    from test_session_wrapup import blocker

    class ChangedReturn(Project):
        def get_diff(self, ref):
            return ("diff --git a/src/page.js b/src/page.js\n"
                    "--- a/src/page.js\n+++ b/src/page.js\n"
                    "@@ -1,4 +1,4 @@\n function display(row) {\n   const title = row.title;\n"
                    "-  return title;\n+  return title.toUpperCase();\n }\n")

    answer = blocker()
    row, = answer["findings"]
    row["line"] = 3 if mode == "quote_only" else 1
    step = row["evidence"]["failure_path"][0]
    fix = dict(id="f1s1", citation=1, line=2 if mode == "anchor_only" else 1,
               statement=step["statement"])
    step["statement"] = "const title = data.title;"
    raw = CONFIG.replace(b"cited_reads: true", b"cited_reads: true, trace_correction: true, "
                         b"match_trace_lines: true")
    if mode != "disabled":
        raw = raw.replace(b"match_trace_lines: true",
                          b"match_trace_lines: true, match_corrected_lines: true")
    raw = raw.replace(b"require_failure_path: true",
                      b"require_failure_path: true, require_statement_quotes: true")
    args = {"path": _artifact("head", "src/page.js"), "limit": 2 if mode == "unread" else 3}
    runtime = offline_runtime(tmp_path, installed, default={"replies": [
        tool(args=args), text(answer)]})
    spec_file = tmp_path / "offline-spec.json"
    spec = json.loads(spec_file.read_text())
    spec["scenarios"] = [dict(
        purpose="review", attempt="attempt-0001", prompt_prefix="Repair only",
        scenario={"replies": [text({"repairs": [fix]})]})]
    spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=ChangedReturn(SOURCE)))
    attempt, = result.run_dir.glob("sessions/*/attempt-0001")
    record = json.loads((attempt / "result.json").read_bytes())
    accepted = mode not in ("unread", "disabled")
    assert result.verdict == ("changes_requested" if accepted else "escalated")
    assert record["trace_correction"]["outcome"] == ("corrected" if accepted else "retained")
    assert replay_run(result.run_dir).exit_code == 0
    if not accepted:
        return
    finding, = record["findings"]
    assert (finding["problem"], finding["side"], finding["line"]) == (row["problem"], "RIGHT", 3)
    assert [s["matched_line"] for s in finding["evidence"]["failure_path"]] == [2, 3]
    if mode == "both":
        # Two different line numbers must not look equal after relocation.
        correction = attempt / "correction-session.json"
        before = correction.read_bytes()
        altered = json.loads(before)
        altered["output"]["repairs"][0]["line"] = 2
        correction.write_text(json.dumps(altered))
        assert replay_run(result.run_dir).exit_code != 0
        correction.write_bytes(before)
    # Replay must independently prove what the original reviewer saw.
    saved = attempt / "session.json"
    session = json.loads(saved.read_bytes())
    session["evidence"][0]["bytes"]["end"] = 1
    saved.write_text(json.dumps(session))
    assert replay_run(result.run_dir).exit_code != 0


@pytest.mark.parametrize("replace_header", [True, False])
def test_bare_header_must_be_repaired_by_an_operation_on_replay(
        tmp_path, installed, replace_header):
    from test_session_wrapup import blocker

    source = SOURCE.replace("  const", "  try {\n    const").replace(
        "\n}", "\n  } finally { finish(); }\n}")
    answer = blocker()
    row = answer["findings"][0]
    row["line"] = 4
    ev = row["evidence"]
    ev["citations"][0].update(sha256=sha256(source.encode()).hexdigest(), end_line=4)
    operation = ev["failure_path"][0]["statement"]
    ev["failure_path"][0]["statement"] = "try {"
    raw = CONFIG.replace(b"cited_reads: true",
                         b"cited_reads: true, trace_correction: true, match_trace_lines: true")
    raw = raw.replace(b"require_failure_path: true",
                      b"require_failure_path: true, require_statement_quotes: true")
    runtime = offline_runtime(tmp_path, installed, default={"replies": [
        tool(args={"path": _artifact("head", "src/page.js")}), text(answer)]})
    spec_file = tmp_path / "offline-spec.json"
    spec = json.loads(spec_file.read_text())
    fix = dict(id="f1s1", citation=1, line=3 if replace_header else 2,
               statement=operation if replace_header else "try {")
    spec["scenarios"] = [dict(
        purpose="review", attempt="attempt-0001", prompt_prefix="Repair only",
        scenario={"replies": [text({"repairs": [fix]})]})]
    spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=Project(source)))
    attempt, = result.run_dir.glob("sessions/*/attempt-0001")
    record = json.loads((attempt / "result.json").read_bytes())
    assert result.verdict == ("changes_requested" if replace_header else "escalated")
    assert record["trace_correction"]["outcome"] == (
        "corrected" if replace_header else "retained")
    assert replay_run(result.run_dir).exit_code == 0
    (result.run_dir / "config.yaml").write_bytes(CONFIG)
    assert replay_run(result.run_dir).exit_code != 0
