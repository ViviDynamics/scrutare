"""A timed final answer may preserve findings, but never authorize approval."""
import asyncio
import json
from hashlib import sha256
from pathlib import Path

import pytest
from test_installed_failure_path import CONFIG, SOURCE
from test_nare_cli_integration import installed as installed
from test_nare_cli_integration import offline_runtime, text, tool
from test_post_review import REF, SHA
from test_review_run import service
from test_targeted_review import Project

from scrutare.config import ConfigError, parse_config
from scrutare.engine.repository_context import _artifact
from scrutare.engine.review import ReviewRunError
from scrutare.replay import replay_run


def profile(seconds):
    return CONFIG.replace(b"models: {", (
        f"models: {{session_timeout_seconds: 15, session_wrapup_seconds: {seconds}, "
    ).encode()).replace(
        b"provider: openai", b"provider: openai, structured_output: json_schema, "
        b"max_output_tokens: 8192"
    ).replace(b"cited_reads: true", b"cited_reads: true, trace_correction: true")


def test_deadline_requires_time_for_the_answer_and_is_absent_by_default():
    assert "session_wrapup_seconds" not in parse_config(CONFIG).to_dict()["models"]
    config = parse_config(profile(10))
    assert config.models.session_wrapup_seconds == 10
    assert config.models.wrapup_after(6) == 4
    assert config.models.wrapup_after(20) == 10
    assert parse_config(json.dumps(config.to_dict())) == config
    for bad in (0, -1, "false", ".nan", ".inf", "hello", 15, 16):
        with pytest.raises(ConfigError, match="session_wrapup_seconds"):
            parse_config(profile(bad))
    with pytest.raises(ConfigError, match="session_wrapup_seconds"):
        parse_config(CONFIG.replace(b"provider: openai", b"provider: anthropic").replace(
            b"models: {", b"models: {session_wrapup_seconds: 10, "))


def run_review(tmp_path, installed, raw, initial, final, *, project=None):
    runtime = offline_runtime(tmp_path, installed, default={
        "structured_output": True, "delay_seconds": 0.15, "replies": initial})
    spec_file = tmp_path / "offline-spec.json"
    spec = json.loads(spec_file.read_text())
    spec["scenarios"] = [dict(
        purpose="review", attempt="attempt-0001", prompt_prefix="Time to finish",
        scenario={"structured_output": True, "replies": [text(final)]})]
    spec_file.write_text(json.dumps(spec))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=project or Project(SOURCE)))
    attempt, = result.run_dir.glob("sessions/*/attempt-0001")
    return result, attempt, json.loads((attempt / "result.json").read_text())


EMPTY = {"findings": []}


def turn_profile(turns, *, time_limit=True):
    base = profile(12)
    if not time_limit:
        base = base.replace(b"session_wrapup_seconds: 12, ", b"")
    return base.replace(b"models: {", f"models: {{session_wrapup_turns: {turns}, ".encode())


def test_turn_limit_is_optional_and_only_for_supported_review_sessions():
    assert "session_wrapup_turns" not in parse_config(profile(10)).to_dict()["models"]
    cfg = parse_config(turn_profile(3, time_limit=False))
    assert cfg.models.session_wrapup_turns == 3
    assert parse_config(json.dumps(cfg.to_dict())) == cfg
    for invalid in ("false", -1, 0, "3.5", "'3'"):
        with pytest.raises(ConfigError, match="session_wrapup_turns"):
            parse_config(turn_profile(invalid))
    with pytest.raises(ConfigError, match="session_wrapup_turns"):
        parse_config(CONFIG.replace(b"provider: openai", b"provider: anthropic").replace(
            b"models: {", b"models: {session_wrapup_turns: 2, "))


@pytest.mark.parametrize("time_limit", [False, True])
def test_turn_boundary_preserves_only_a_validated_partial_answer(
        tmp_path, installed, time_limit):
    raw = turn_profile(2, time_limit=time_limit)
    first = tool(call_id="first", args={"path": _artifact("head", "src/page.js")})
    result, attempt, record = run_review(
        tmp_path, installed, raw, [first, tool(), text(EMPTY)], blocker())
    assert result.verdict == "changes_requested"
    assert record["status"] == "partial" and record["reason"] == "soft_deadline"
    assert not record["accounting_complete"] and record["usage"]["total"] == 45
    assert record["deadline"]["trigger"] == "turns"
    assert replay_run(result.run_dir).exit_code == 0
    path = attempt / "deadline.json"
    req = json.loads(path.read_bytes())
    path.write_text(json.dumps(dict(req, trigger="seconds")))
    assert replay_run(result.run_dir).exit_code != 0
    path.write_text(json.dumps(req))
    invocation = attempt / "invocation.json"
    iv = json.loads(invocation.read_bytes())
    invocation.write_text(json.dumps(dict(iv, session_wrapup_turns=3)))
    assert replay_run(result.run_dir).exit_code != 0


def test_turn_limit_counts_turns_instead_of_individual_reads(tmp_path, installed):
    first = tool(call_id="first")
    second = tool(call_id="second", args={"path": _artifact("head", "src/page.js")})
    first["content"].extend(second["content"])
    first["tool_calls"].extend(second["tool_calls"])
    result, attempt, record = run_review(
        tmp_path, installed, turn_profile(2), [first, text(EMPTY)], EMPTY)
    assert record["status"] == "complete" and result.verdict == "approve"
    assert not (attempt / "deadline.json").exists()
    assert replay_run(result.run_dir).exit_code == 0


def test_turn_handoff_without_evidence_cannot_approve(tmp_path, installed):
    result, _, record = run_review(
        tmp_path, installed, turn_profile(1), [tool(), text(EMPTY)], EMPTY)
    assert result.verdict == "escalated" and record["status"] == "partial"
    assert replay_run(result.run_dir).exit_code == 0


def test_timed_out_final_answer_replays_the_discovery_citation_check(
        tmp_path, installed, monkeypatch):
    from scrutare.engine import nare_session

    async def timeout(argv, stem, *args, **kwargs):
        assert stem == "deadline" and "--resume" in argv
        raise asyncio.TimeoutError

    monkeypatch.setattr(nare_session, "_resume", timeout)
    raw = profile(0.01).replace(b"inspection: {", b"inspection: {batch_lines: 50, ")
    result, attempt, record = run_review(
        tmp_path, installed, raw, [tool(), text(EMPTY)], EMPTY)
    assert record["reason"] == "timeout" and record["nare_status"] is None
    assert record["citation_check"] == {"outcome": None, "corrections": [], "refusal": None}
    assert result.verdict == "escalated" and result.incomplete_coverage["none_finished"]
    assert result.incomplete_coverage["personas"][0]["files"] == ["src/page.js"]
    replay = replay_run(result.run_dir)
    assert replay.exit_code == 0 and replay.saved_identical
    record["citation_check"]["corrections"] = None
    (attempt / "result.json").write_text(json.dumps(record))
    assert "citation_check_result_disagrees" in [
        issue.code for issue in replay_run(result.run_dir).issues]


def test_one_timed_answer_preserves_usage_and_cannot_approve(tmp_path, installed):
    result, attempt, record = run_review(
        tmp_path, installed, profile(0.01), [tool(), text(EMPTY)], EMPTY)
    assert result.verdict == "escalated"
    assert record["status"] == "partial"
    assert record["reason"] == "soft_deadline"
    assert not record["accounting_complete"]
    assert record["usage"]["total"] == 30
    assert json.loads((result.run_dir / "timing.json").read_text())["tokens"] == 30
    path = attempt / "deadline.json"
    resume = json.loads(path.read_text())
    argv = resume["argv"]
    assert argv[argv.index("--tools") + 1] == "none"
    assert argv[argv.index("--max-turns") + 1] == "1"
    assert argv[argv.index("--resume") + 1] == str(attempt / "session.json")
    assert len(json.loads((attempt / "offline-observations.resume.json")
                          .read_text())["calls"]) == 1
    assert replay_run(result.run_dir).exit_code == 0
    original = path.read_bytes()
    path.write_text(json.dumps(dict(resume, elapsed_seconds=0)))
    assert replay_run(result.run_dir).exit_code != 0
    path.write_bytes(original)
    argv[argv.index("--tools") + 1] = "read"
    path.write_text(json.dumps(resume))
    assert replay_run(result.run_dir).exit_code != 0


def test_finished_answer_before_deadline_has_no_extra_invocation(tmp_path, installed):
    result, attempt, record = run_review(
        tmp_path, installed, profile(12), [tool(), text(EMPTY)], EMPTY)
    assert result.verdict == "approve" and record["status"] == "complete"
    assert not (attempt / "deadline.json").exists()
    assert not (attempt / "offline-observations.resume.json").exists()
    assert replay_run(result.run_dir).exit_code == 0


@pytest.mark.parametrize("enforce", [False, True])
def test_a_model_already_answering_is_allowed_to_finish(tmp_path, installed, enforce):
    raw = profile(0.01)
    if enforce:
        raw = raw.replace(b"models: {", b"models: {enforce_wrapup_seconds: true, ")
    result, attempt, record = run_review(tmp_path, installed, raw, [text(EMPTY)], EMPTY)
    assert result.verdict == "approve" and record["status"] == "complete"
    assert not (attempt / "deadline.json").exists()


def test_enforcing_the_clock_requires_a_time_limit():
    assert "enforce_wrapup_seconds" not in parse_config(profile(10)).to_dict()["models"]
    raw = profile(10).replace(b"models: {", b"models: {enforce_wrapup_seconds: true, ")
    cfg = parse_config(raw)
    assert cfg.models.enforce_wrapup_seconds
    assert parse_config(json.dumps(cfg.to_dict())) == cfg
    for invalid in (raw.replace(b"session_wrapup_seconds: 10, ", b""),
                    raw.replace(b"enforce_wrapup_seconds: true", b"enforce_wrapup_seconds: 1")):
        with pytest.raises(ConfigError, match="enforce_wrapup_seconds"):
            parse_config(invalid)


def test_clock_rechecks_capacity_credit_and_cancels_after_a_result(monkeypatch):
    from unittest.mock import Mock

    from scrutare.engine.deadline import ReadDeadline

    process = Mock(returncode=None)
    loop = Mock()
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: loop)
    clock = ReadDeadline(10, 0, enforce_seconds=True)
    read = b'{"type":"tool_use","text":"read"}'
    loop.time.return_value = 2
    credit = Mock(return_value=0)
    clock.observe(read, process, credit)
    clock.observe(read, process, credit)
    assert loop.call_later.call_count == 1
    delay, callback, *args = loop.call_later.call_args.args
    assert delay == 8
    credit.return_value = 3
    loop.time.return_value = 10
    callback(*args)
    assert loop.call_later.call_args.args[0] == 3
    process.terminate.assert_not_called()
    clock.observe(b'{"type":"result"}', process, credit)
    loop.call_later.return_value.cancel.assert_called_once()
    assert clock.trigger is None


@pytest.mark.parametrize("enforce", [False, True])
def test_streamed_final_request_preserves_the_rail_and_disables_tools(tmp_path, installed, enforce):
    from test_installed_request_retries import READ
    from test_installed_structured_output import answer

    raw = profile(1.5 if enforce else 0.01).replace(
        b"max_output_tokens: 8192", b"max_output_tokens: 8192, effort: low")
    if enforce:
        # After its first read the provider starts an answer and sends no further tool calls.
        raw = raw.replace(b"models: {", b"models: {enforce_wrapup_seconds: true, ")
    reply = answer(json.dumps(EMPTY), {"prompt_tokens": 20, "completion_tokens": 9})
    transport = {"turns": [{"frames": READ}, {"frames": reply, "delay_seconds": 3}],
                 "resume_turns": [{"frames": reply}]}
    runtime = offline_runtime(tmp_path, installed, default={"http_sse": transport})
    path = tmp_path / "offline-spec.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()),
                                    environment={"OPENAI_API_KEY": "offline-test-key"})))
    result = asyncio.run(service().review_pr(
        REF, parse_config(raw), config_bytes=raw, runs_root=tmp_path / "runs",
        no_post=True, runtime=runtime, capture_client=Project(SOURCE)))
    assert result.verdict == "escalated"
    attempt, = result.run_dir.glob("sessions/*/attempt-0001")
    if enforce:
        assert len(json.loads((attempt / "offline-observations.json").read_bytes())["calls"]) == 2
    request, = json.loads((attempt / "offline-observations.resume.json").read_bytes())["calls"]
    body = request["payload"]
    assert not body.get("tools")
    assert body["response_format"]["type"] == "json_schema"
    assert body["reasoning_effort"] == "low"
    assert json.loads((attempt / "result.json").read_text())["usage"]["total"] == 44
    assert replay_run(result.run_dir).exit_code == 0
    if enforce:
        invocation = attempt / "invocation.json"
        saved = json.loads(invocation.read_bytes())
        assert saved.pop("enforce_wrapup_seconds")
        invocation.write_text(json.dumps(saved))
        assert replay_run(result.run_dir).exit_code != 0


def blocker():
    return {"findings": [dict(
        file="src/page.js", line=3, side="RIGHT", category="correctness",
        problem="Missing title crashes the page", reason="The API permits an empty row",
        evidence=dict(
            version=2, trigger="display({})", preconditions=[], expected="Empty string",
            observed="TypeError", impact="The page stops rendering",
            citations=[dict(side="head", revision=SHA, path="src/page.js", start_line=2,
                            end_line=3, sha256=sha256(SOURCE.encode()).hexdigest())],
            failure_path=[
                dict(citation=1, statement="const title = row.title;",
                     effect="The title is undefined"),
                dict(citation=1, statement="return title.toUpperCase();",
                     effect="The method call throws a TypeError")]))]}


def test_reserved_answer_recovers_an_off_patch_quote_without_another_turn(tmp_path, installed):
    from test_installed_failure_path import OneChangedLine

    raw = profile(0.01).replace(b"trace_correction: true", b"trace_correction: true, "
                                b"match_trace_lines: true, match_off_patch_lines: true")
    raw = raw.replace(b"require_failure_path: true", b"require_failure_path: true, "
                      b"require_statement_quotes: true, escalate_dropped_blockers: true")
    answer = blocker()
    row = answer["findings"][0]
    row["line"] = 2
    row["evidence"]["citations"][0]["end_line"] = 2
    initial = [tool(args={"path": _artifact("head", "src/page.js")}), text(EMPTY)]
    result, attempt, record = run_review(tmp_path, installed, raw, initial, answer,
                                         project=OneChangedLine(SOURCE))
    assert result.verdict == "changes_requested" and record["status"] == "partial"
    assert record["findings"][0]["line"] == 3
    assert not (attempt.parent / "attempt-0002").exists()
    assert replay_run(result.run_dir).exit_code == 0


@pytest.mark.parametrize("read", [True, False])
def test_final_turn_keeps_only_citations_to_read_sources(tmp_path, installed, read):
    path = _artifact("head", "src/page.js") if read else "diff.patch"
    initial = [tool(args={"path": path}), text(EMPTY)]
    if not read:
        with pytest.raises(ReviewRunError) as failed:
            run_review(tmp_path, installed, profile(0.01), initial, blocker())
        root = failed.value.run_dir
        result_file, = root.glob("sessions/*/attempt-0001/result.json")
        record = json.loads(result_file.read_text())
        assert record["status"] == "failed" and record["findings"] == []
        assert not (root / "verdict.json").exists()
        return
    result, attempt, record = run_review(tmp_path, installed, profile(0.01), initial, blocker())
    assert result.verdict == "changes_requested"
    assert record["status"] == "partial" and record["reason"] == "soft_deadline"
    assert replay_run(result.run_dir).exit_code == 0
    checkpoint = attempt / "session.json"
    original = checkpoint.read_bytes()
    checkpoint.write_text(json.dumps(dict(json.loads(original), evidence=[])))
    assert replay_run(result.run_dir).exit_code != 0
    checkpoint.write_bytes(original)
    saved = attempt / "deadline-session.json"
    changed = json.loads(saved.read_text())
    changed["output"]["findings"][0]["line"] = 2
    saved.write_text(json.dumps(changed))
    assert replay_run(result.run_dir).exit_code != 0


def reserve_profile(turns):
    return turn_profile(turns).replace(b"models: {", b"models: {reserve_final_turn: true, ")


def test_targeted_example_interrupts_the_eighth_read_response(tmp_path, installed):
    example = Path(__file__).resolve().parents[1] / "examples/self-hosted-targeted.yaml"
    # Match the 15-second offline runtime, which has no HTTP effort attestation.
    raw = (example.read_bytes().replace(b"    effort: low\n", b"")
           .replace(b"session_timeout_seconds: 1200", b"session_timeout_seconds: 15")
           .replace(b"session_wrapup_seconds: 600", b"session_wrapup_seconds: 12"))
    reads = [tool(args={"path": "review.txt"}, call_id=f"read{i}") for i in range(8)]
    result, attempt, record = run_review(tmp_path, installed, raw, [*reads, text(EMPTY)], EMPTY)
    assert result.verdict == "escalated" and record["status"] == "partial"
    assert record["deadline"]["trigger"] == "turns"
    events = (attempt / "stdout.jsonl").read_bytes().splitlines()
    assert sum(json.loads(line)["type"] == "cost" for line in events) == 8
    assert len(json.loads(
        (attempt / "offline-observations.resume.json").read_bytes())["calls"]) == 1
    prompt = (attempt / "task-prompt.txt").read_text()
    assert "by response 8" in prompt and "Report each defect once" in prompt
    assert "one physical source line" in prompt and "separate steps" in prompt
    assert replay_run(result.run_dir).exit_code == 0


def test_reserving_an_answer_needs_a_turn_for_discovery():
    assert "reserve_final_turn" not in parse_config(turn_profile(3)).to_dict()["models"]
    cfg = parse_config(reserve_profile(3))
    assert cfg.models.reserve_final_turn and parse_config(json.dumps(cfg.to_dict())) == cfg
    for raw in (reserve_profile(1), reserve_profile(3).replace(b"session_wrapup_turns: 3, ", b""),
                reserve_profile(3).replace(b"reserve_final_turn: true", b"reserve_final_turn: 1")):
        with pytest.raises(ConfigError, match="reserve_final_turn"):
            parse_config(raw)


@pytest.mark.parametrize("reserved", [False, True])
@pytest.mark.parametrize("block", [False, True])
def test_deleted_guard_is_kept_on_the_base_with_no_extra_turn(tmp_path, installed, reserved, block):
    from test_repository_context import blob_id

    guard = '  if (!title) return "";'
    if block:
        guard = '  if (!title) {\n    return "";\n  }'
    before = SOURCE.replace("  return title.", guard + "\n  return title.").encode()

    class RemovedGuard(Project):
        def get_diff(self, ref):
            if block:
                return ("diff --git a/src/page.js b/src/page.js\n--- a/src/page.js\n"
                        "+++ b/src/page.js\n@@ -3,4 +3 @@\n-" + guard.replace("\n", "\n-") +
                        "\n   return title.toUpperCase();\n")
            return ("diff --git a/src/page.js b/src/page.js\n--- a/src/page.js\n"
                    f"+++ b/src/page.js\n@@ -3 +2,0 @@\n-{guard}\n")

        def get_commit(self, repository, sha):
            return "1" * 40 if sha == "b" * 40 else super().get_commit(repository, sha)

        def get_tree(self, repository, sha):
            if sha == "1" * 40:
                return (dict(path="src", mode="040000", type="tree", sha="2" * 40),)
            if sha == "2" * 40:
                return (dict(path="page.js", mode="100644", type="blob",
                             sha=blob_id(before), size=len(before)),)
            return super().get_tree(repository, sha)

        def get_blob(self, repository, sha, *, max_bytes):
            if sha == blob_id(before):
                return before
            return super().get_blob(repository, sha, max_bytes=max_bytes)

    raw = reserve_profile(4).replace(
        b"trace_correction: true", b"trace_correction: true, match_trace_lines: true, "
        b"match_deleted_lines: true").replace(
        b"require_failure_path: true",
        b"require_failure_path: true, require_statement_quotes: true")
    answer = blocker()
    evidence = answer["findings"][0]["evidence"]
    evidence["citations"].append(dict(
        evidence["citations"][0], side="base", revision="b" * 40,
        sha256=sha256(before).hexdigest(), start_line=3))
    evidence["failure_path"].insert(0, dict(
        citation=2, statement=guard, effect="The original guard returned an empty string"))
    if block:
        raw = raw.replace(b"match_deleted_lines: true",
                          b"match_deleted_lines: true, match_deleted_blocks: true")
        evidence["citations"] = evidence["citations"][1:]
        evidence["failure_path"] = [
            dict(citation=1, statement="if (!title) {", effect="An absent title entered the guard"),
            dict(citation=1, statement='return "";', effect="The guard returned a fallback")]
    reads = [tool(call_id=side, args={"path": _artifact(side, "src/page.js")})
             for side in ("base", "head")]
    result, attempt, record = run_review(
        tmp_path, installed, raw, reads + ([tool(), text(EMPTY)] if reserved else [text(answer)]),
        answer, project=RemovedGuard(SOURCE))
    assert result.verdict == "changes_requested"
    assert record["status"] == ("partial" if reserved else "complete")
    assert not record["trace_correction"]["offered"]
    assert not (attempt.parent / "attempt-0002").exists()
    finding, = record["findings"]
    assert (finding["side"], finding["line"]) == ("LEFT", 3)
    assert answer["findings"][0]["side"] == "RIGHT"
    assert replay_run(result.run_dir).exit_code == 0
    finding["side"] = "RIGHT"
    (attempt / "result.json").write_text(json.dumps(record))
    assert replay_run(result.run_dir).exit_code != 0


def test_reserved_turn_keeps_a_checked_blocker_without_an_extra_read_or_model_repair(
        tmp_path, installed):
    raw = reserve_profile(3).replace(b"trace_correction: true",
                                     b"trace_correction: true, match_trace_lines: true")
    first = tool(call_id="first", args={"path": _artifact("head", "src/page.js")})
    answer = blocker()
    answer["findings"][0]["evidence"]["citations"][0]["end_line"] = 2
    result, attempt, record = run_review(tmp_path, installed, raw,
                                         [first, tool(), text(EMPTY)], answer)
    assert result.verdict == "changes_requested"
    assert record["status"] == "partial" and record["deadline"]["trigger"] == "turns"
    assert not record["accounting_complete"] and record["usage"]["total"] == 45
    assert not record["trace_correction"]["offered"]
    assert record["findings"][0]["evidence"]["failure_path"][1]["matched_line"] == 3
    assert replay_run(result.run_dir).exit_code == 0
    path = attempt / "result.json"
    record["findings"][0]["evidence"]["failure_path"][1]["matched_line"] = 2
    path.write_text(json.dumps(record))
    assert replay_run(result.run_dir).exit_code != 0


def test_reservation_leaves_a_direct_answer_alone(tmp_path, installed):
    result, attempt, record = run_review(
        tmp_path, installed, reserve_profile(3), [tool(), text(EMPTY)], EMPTY)
    assert result.verdict == "approve" and record["status"] == "complete"
    assert not (attempt / "deadline.json").exists()
    assert replay_run(result.run_dir).exit_code == 0
