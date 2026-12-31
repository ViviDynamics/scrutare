"""Exercise focused sessions against a real capture and the shared budget ledger."""
import asyncio
import json

import pytest
from test_panel import modules, run
from test_review_inputs import BINARY, DOCS, MODE, SOURCE, save_json
from test_review_inputs import capture as capture

from scrutare.config import ConfigError, parse_config
from scrutare.engine.review_inputs import ReviewInputError, prepare_review_inputs
from scrutare.engine.session_models import NareCapability, SessionOutcome, TokenUsage
from scrutare.findings import Anchor, Finding
from scrutare.poster.payload import build_review_payload
from scrutare.replay import replay_run


def settings(lines=2):
    return {"personas": ["senior-dev"], "inspection": {"batch_lines": lines},
            "models": {"default": {"model": "test"}},
            "budgets": {"per_persona_tokens": 100, "review_max_tokens": 200},
            "github": {"paths": {"exclude": []}}}


def configure(root, **kwargs):
    data = settings() | kwargs
    config = parse_config(json.dumps(data))
    (root / "config.yaml").write_text(json.dumps(data))
    save_json(root / "config.json", config.to_dict())
    return config


@pytest.mark.parametrize("invalid", [0, -1, True, "100", 0.5])
def test_invalid_batch_size(invalid):
    with pytest.raises(ConfigError, match="batch_lines"):
        parse_config(json.dumps(settings(invalid)))


@pytest.mark.parametrize("overrides", [
    {"personas": ["senior-dev", "security"]}, {"strategy": "iterative"},
    {"routing": {"enabled": True}}, {"strategy": "debate"},
])
def test_split_requires_one_independent_reviewer(overrides):
    with pytest.raises(ConfigError, match="batch_lines"):
        parse_config(json.dumps(settings() | overrides))


def test_only_selected_files_get_batched_and_saved_parts_are_verified(capture):
    config = configure(capture, github={"paths": {"exclude": ["runner"]}})
    root = prepare_review_inputs(capture, config).root
    assert (root / "batch-1.patch").read_bytes() == SOURCE
    assert (root / "batch-2.patch").read_bytes() == DOCS + BINARY
    assert (root / "diff.patch").read_bytes() == SOURCE + DOCS + BINARY
    (root / "batch-1.patch").write_bytes(MODE)
    with pytest.raises(ReviewInputError):
        prepare_review_inputs(capture, config)


def test_split_caps_sessions_without_dropping_large_files():
    from scrutare.engine.batches import batch_contents
    from scrutare.findings import parse_diff_sections

    raw = b"".join(SOURCE.replace(b"app.py", f"file-{i}.py".encode()) for i in range(11))
    files = batch_contents(parse_diff_sections(raw), 1)
    parts = [files[key] for key in sorted(files) if key.endswith(".patch")]
    assert len(parts) == 4
    assert b"".join(parts) == raw
    assert all(parse_diff_sections(part) for part in parts)
    assert not batch_contents(parse_diff_sections(SOURCE), 1)


@pytest.mark.parametrize("lines", [2, 500])
def test_compact_index_preserves_citation_identity_and_scopes_discovery(capture, lines):
    from test_repository_context import contextual

    from scrutare.engine.persona_inputs import PersonaReviewInput
    from scrutare.personas import resolve_personas

    # Two changed text files that are both selected by the capture's path settings.
    files = json.loads((capture / "files.json").read_bytes())
    files[1]["filename"] = "notes.txt"
    save_json(capture / "files.json", files)
    patch = capture / "diff.patch"
    patch.write_bytes(patch.read_bytes().replace(b"vendor/secret.md", b"notes.txt"))
    initial, _ = contextual(capture, line_counts=True)
    config = configure(capture, context=initial.to_dict()["context"], github={},
                       inspection={"batch_lines": lines, "compact_context": True},
                       findings={"evidence": "v2"})
    assert parse_config(json.dumps(config.to_dict())) == config
    inputs = prepare_review_inputs(capture, config)
    root = inputs.root
    manifest = json.loads((root / "repository-context.json").read_bytes())
    split = lines == 2
    name = "batch-1-sources.jsonl" if split else "sources.jsonl"
    index = root / name
    assert index.stat().st_size < (root / "repository-context.json").stat().st_size / 2
    header, *entries = map(json.loads, index.read_bytes().splitlines())
    assert header["revisions"] == {"base": "b" * 40, "head": "a" * 40}
    assert {e["side"] for e in entries if e["path"] == "src/app.py"} == {"head", "base"}
    assert any(e["path"] == "src/caller.py" for e in entries)
    assert any(e["path"] == "notes.txt" for e in entries) is not split
    for entry in entries:
        original, = [e for e in manifest["entries"] if (e["path"], e["side"]) ==
                     (entry["path"], entry["side"])]
        assert original["status"] == entry["status"]
        if original["status"] == "captured":
            for field in ("sha256", "line_count", "artifact"):
                assert original[field] == entry[field]
        else:
            assert "artifact" not in entry
    persona, = resolve_personas(("senior-dev",))
    task = PersonaReviewInput(persona, inputs, batch=1 if split else None)
    assert name in task.prompt and "offset" in task.prompt and "limit" in task.prompt
    assert "Read repository-context.json and its listed text artifacts" not in task.prompt
    if split:
        assert "batch-1.patch" in task.prompt and "diff.patch" not in task.prompt
    index.write_bytes(b"{}\n")
    with pytest.raises(ReviewInputError):
        prepare_review_inputs(capture, config)


def test_compact_context_requires_a_capture_and_a_boolean():
    with pytest.raises(ConfigError, match="context.enabled"):
        parse_config(json.dumps(settings() | {"inspection": {"compact_context": True}}))
    with pytest.raises(ConfigError, match="boolean"):
        parse_config(json.dumps(settings() | {"inspection": {"compact_context": 1}}))


def install(monkeypatch, *, stop_first=False, fail_last=False):
    strategy, _, wave = modules()
    calls = []
    active = False

    async def inspect(runtime):
        return NareCapability("2026.10.0", 1)

    async def review(descriptor, rail, lease, *, ledger, artifact_directory, runtime, **kwargs):
        nonlocal active
        assert not active
        active = True
        await asyncio.sleep(0)
        calls.append((descriptor.prompt, lease.allocated_tokens, runtime.timeout_seconds))
        first = len(calls) == 1
        failed = stop_first if first else fail_last
        usage = TokenUsage(10)
        ledger.settle(lease, usage, not failed)
        active = False
        problem = Finding(Anchor("src/app.py" if first else "vendor/secret.md", 1),
                          "docs", "incorrect label", "see code", lease.persona)
        return SessionOutcome(lease.persona, "failed" if failed else "complete",
                              "timeout" if failed else "done", () if failed else (problem,),
                              not failed, usage, not failed, lease.allocated_tokens, 0, None,
                              artifact_directory, lease.limit_tokens)

    monkeypatch.setattr(wave, "inspect_nare_runtime", inspect)
    monkeypatch.setattr(wave, "run_persona_session", review)
    return strategy, calls


def test_one_reviewer_shares_time_and_tokens_across_independent_tasks(capture, monkeypatch):
    strategy, calls = install(monkeypatch)
    result = run(strategy, capture, configure(capture))
    assert result.status == "complete" and result.usage.total == 20
    assert [f.anchor.file for f in result.verdict.findings] == ["src/app.py", "vendor/secret.md"]
    assert [item.persona for item in result.initial.outcomes] == ["senior-dev", "senior-dev"]
    assert [call[1] for call in calls] == [50, 90]  # unused admission returns to the reviewer
    assert 0 < calls[0][2] <= 300 and 0 < calls[1][2] <= 600
    assert "batch-1.patch" in calls[0][0] and "batch-2.patch" in calls[1][0]
    assert len({s.artifact_directory for s in result.initial.outcomes}) == 2
    assert replay_run(capture).exit_code == 0


def preview(capture, verdict):
    return build_review_payload(verdict, (capture / "review-inputs/diff.patch").read_bytes(),
                                head_sha="a" * 40, strategy="panel", post_mode="review",
                                run_id="b" * 32)


def test_failed_batch_keeps_earlier_work_without_approval(capture, monkeypatch):
    strategy, calls = install(monkeypatch, fail_last=True)
    result = run(strategy, capture, configure(capture))
    assert len(calls) == 2
    assert result.status == "partial" and result.verdict.verdict == "escalated"
    assert [f.anchor.file for f in result.verdict.findings] == ["src/app.py"]
    assert result.verdict.missing[0].persona == "senior-dev-batch-2"
    assert result.verdict.missing[0].files == ("vendor/secret.md", "image.bin", "runner")
    payload = preview(capture, result.verdict)
    assert payload.event == "COMMENT"
    paths = payload.body.split("Files without full coverage", 1)[1].split("\n\n", 1)[0]
    assert "vendor/secret\\.md" in paths and "src/app" not in paths
    replay = replay_run(capture)
    assert replay.exit_code == 0 and replay.saved_identical
    assert preview(capture, replay.verdict) == payload


def test_uncertain_accounting_seals_remaining_batches(capture, monkeypatch):
    strategy, calls = install(monkeypatch, stop_first=True)
    result = run(strategy, capture, configure(capture))
    assert len(calls) == 1 and not result.accounting_complete
    assert result.initial.outcomes[-1].status == "not_started"
    assert result.status == "partial" and result.verdict.verdict == "escalated"
    assert result.verdict.none_finished and not result.verdict.findings
    assert [(item.reason, item.files) for item in result.verdict.missing] == [
        ("timeout", ("src/app.py",)),
        ("accounting_incomplete", ("vendor/secret.md", "image.bin", "runner"))]
    payload = preview(capture, result.verdict)
    assert payload.event == "COMMENT" and "timed out" in payload.body
    assert "Review these files manually" in payload.body and "runner" in payload.body
    replay = replay_run(capture)
    assert replay.exit_code == 0 and replay.saved_identical
    assert preview(capture, replay.verdict) == payload


def test_timeout_without_a_split_only_names_selected_files(capture, monkeypatch):
    strategy, _ = install(monkeypatch, stop_first=True)
    config = configure(capture, inspection={"batch_lines": 100},
                       github={"paths": {"include": ["src/**"]}})
    result = run(strategy, capture, config)
    assert result.verdict.none_finished
    assert result.verdict.missing[0].files == ("src/app.py",)
    assert replay_run(capture).saved_identical


def test_hard_timeout_replays_without_an_answer_or_deterministic_finding(capture, tmp_path):
    from test_nare_session import executable

    from scrutare.engine.session_models import NareRuntime
    from scrutare.engine.strategy import run_review

    config = configure(capture, models={"default": {"model": "test"},
                                        "session_timeout_seconds": 2},
                       findings={"artifacts": {"enabled": False}})
    runtime = NareRuntime(executable(tmp_path, body="import time; time.sleep(20)"),
                          timeout_seconds=2)
    result = asyncio.run(run_review(capture, config, runtime=runtime))
    assert result.status == "partial" and result.verdict.none_finished
    assert not result.verdict.findings and not result.verdict.checks
    assert [o.reason for o in result.initial.outcomes] == ["timeout", "accounting_incomplete"]
    assert "token usage was uncertain" in preview(capture, result.verdict).body
    replay = replay_run(capture)
    assert replay.exit_code == 0 and replay.saved_identical
    assert replay.verdict.verdict == "escalated"


def test_unanswered_outage_is_not_mistaken_for_a_batch_timeout(capture, monkeypatch):
    from test_panel_partial_coverage import install as failures

    strategy, _ = failures(monkeypatch, {"senior-dev": ("failed", "provider", False, False, ())})
    config = configure(capture, findings={"artifacts": {"enabled": False}})
    result = run(strategy, capture, config)
    assert [o.reason for o in result.initial.outcomes] == ["provider", "accounting_incomplete"]
    assert result.status == "failed" and result.verdict is None


@pytest.mark.parametrize("paths", [[], [True], ["src/app.py"] * 2, ["src/app.py"], None])
def test_replay_refuses_malformed_or_reassigned_batch_paths(capture, monkeypatch, paths):
    strategy, _ = install(monkeypatch, fail_last=True)
    run(strategy, capture, configure(capture))
    for name in ("verdict.json", "panel.json"):
        path = capture / name
        data = json.loads(path.read_bytes())
        entry = data["incomplete_coverage"]["personas"][0]
        if paths is None:
            if name == "panel.json":
                continue
            del entry["files"]
        else:
            entry["files"] = paths
        save_json(path, data)
    assert replay_run(capture).exit_code == 2


def test_scope_violation_in_real_session_cannot_count_as_complete(capture, tmp_path):
    from test_nare_session import running_executable

    from scrutare.engine.session_models import NareRuntime
    from scrutare.engine.strategy import run_review

    binary = running_executable(tmp_path, output={"findings": [
        {"file": "src/app.py", "line": 1, "category": "docs",
         "problem": "stale documentation", "reason": "new defaults"}]})
    config = configure(capture)
    result = asyncio.run(run_review(capture, config, runtime=NareRuntime(binary)))
    assert [s.reason for s in result.initial.outcomes] == ["done", "batch_scope"]
    assert result.verdict.verdict == "escalated"
    assert result.accounting_complete and result.usage.total == 20
    assert len(result.verdict.findings[0].sources) == 1
    assert replay_run(capture).exit_code == 0


def test_replay_checks_a_shared_deadline_instead_of_requiring_full_time_per_task(
        capture, tmp_path):
    from test_nare_session import running_executable

    from scrutare.engine.session_models import NareRuntime
    from scrutare.engine.strategy import run_review

    config = configure(capture, models={"default": {"model": "test"},
                                        "session_timeout_seconds": 30})
    runtime = NareRuntime(running_executable(tmp_path), timeout_seconds=30)
    result = asyncio.run(run_review(capture, config, runtime=runtime))
    assert result.status == "complete"
    assert replay_run(capture).exit_code == 0
    first, second = [s.artifact_directory / "invocation.json" for s in result.initial.outcomes]
    for path, seconds in [(first, 16), (second, 30), (second, 0)]:
        original = path.read_bytes()
        save_json(path, json.loads(original) | {"timeout_seconds": seconds})
        assert "session_timeout_unrecorded" in [issue.code for issue in replay_run(capture).issues]
        path.write_bytes(original)


def continuing(root, **kwargs):
    return configure(root, inspection={"batch_lines": 2, "continue_batches": True}, **kwargs)


def stopping(monkeypatch, reasons, *, spent=10):
    """Run each batch to its listed stop. ``None`` finishes it."""
    strategy, _, wave = modules()
    calls = []

    async def inspect(runtime):
        return NareCapability("2026.10.0", 1)

    async def review(descriptor, rail, lease, *, ledger, artifact_directory, runtime, **kwargs):
        reason = reasons[len(calls)]
        calls.append((descriptor.prompt, lease.allocated_tokens, runtime.timeout_seconds))
        soft = reason in ("soft_deadline", "trace_correction_timeout")
        usage = TokenUsage(spent)
        if reason is not None:
            ledger.mark_uncertain(lease)
        ledger.settle(lease, usage, reason is None)
        file = "src/app.py" if len(calls) == 1 else "vendor/secret.md"
        kept = reason is None or soft
        return SessionOutcome(
            lease.persona, "partial" if soft else "complete" if kept else "failed",
            reason or "done",
            (Finding(Anchor(file, 1), "docs", "incorrect label", "see code", lease.persona),)
            if kept else (), kept, usage, reason is None, lease.allocated_tokens, 0, None,
            artifact_directory, lease.limit_tokens)

    monkeypatch.setattr(wave, "inspect_nare_runtime", inspect)
    monkeypatch.setattr(wave, "run_persona_session", review)
    return strategy, calls


def test_continuing_batches_is_an_explicit_boolean_for_split_reviews():
    config = parse_config(json.dumps(settings()))
    assert "continue_batches" not in config.to_dict()["inspection"]
    enabled = parse_config(json.dumps(settings() | {
        "inspection": {"batch_lines": 2, "continue_batches": True}}))
    assert enabled.to_dict()["inspection"]["continue_batches"] is True
    assert parse_config(json.dumps(enabled.to_dict())) == enabled
    for bad in ({"batch_lines": 2, "continue_batches": 1}, {"continue_batches": True}):
        with pytest.raises(ConfigError, match="continue_batches"):
            parse_config(json.dumps(settings() | {"inspection": bad}))


@pytest.mark.parametrize("reason", ["timeout", "provider", "soft_deadline",
                                    "trace_correction_timeout"])
def test_later_batches_run_after_an_uncertain_stop_is_charged_in_full(
        capture, monkeypatch, reason):
    strategy, calls = stopping(monkeypatch, [reason, None])
    result = run(strategy, capture, continuing(capture))
    # The first batch reported 10 tokens but could have used its whole 50-token share.
    assert [call[1] for call in calls] == [50, 50]
    assert not result.accounting_complete and result.usage.total == 20
    assert result.status == "partial" and result.verdict.verdict == "escalated"
    assert "vendor/secret.md" in [f.anchor.file for f in result.verdict.findings]
    assert [(m.persona, m.files) for m in result.verdict.missing] == [
        ("senior-dev-batch-1", ("src/app.py",))]
    replay = replay_run(capture)
    assert replay.exit_code == 0 and replay.saved_identical
    assert preview(capture, replay.verdict) == preview(capture, result.verdict)


@pytest.mark.parametrize(("enabled", "started", "second"), [
    (False, 1, ("not_started", "accounting_incomplete")),
    (True, 2, ("complete", "done")),
])
def test_timed_out_first_batch_leaves_second_unstarted_unless_continue_batches_is_on(
        capture, monkeypatch, enabled, started, second):
    strategy, calls = stopping(monkeypatch, ["timeout", None])
    config = continuing(capture) if enabled else configure(capture)
    assert config.inspection.continue_batches is enabled
    result = run(strategy, capture, config)
    first, last = result.initial.outcomes
    assert (first.status, first.reason) == ("failed", "timeout")
    assert len(calls) == started
    assert (last.status, last.reason) == second
    assert result.verdict.verdict == "escalated"


@pytest.mark.parametrize("reason", ["protocol", "artifacts", "inputs", "citation_validation"])
def test_damaged_evidence_still_stops_later_batches(capture, monkeypatch, reason):
    strategy, calls = stopping(monkeypatch, [reason, None])
    result = run(strategy, capture, continuing(capture))
    assert len(calls) == 1
    assert result.initial.outcomes[-1].reason == "accounting_incomplete"


def test_every_batch_timing_out_never_exceeds_the_review_allowance(capture, monkeypatch):
    strategy, calls = stopping(monkeypatch, ["timeout", "timeout"])
    result = run(strategy, capture, continuing(capture))
    assert sum(call[1] for call in calls) == 100
    assert result.verdict.none_finished and result.verdict.verdict == "escalated"
    assert [m.reason for m in result.verdict.missing] == ["timeout", "timeout"]
    assert replay_run(capture).saved_identical


def test_real_sessions_that_time_out_each_get_their_turn(capture, tmp_path):
    from test_nare_session import executable

    from scrutare.engine.session_models import NareRuntime
    from scrutare.engine.strategy import run_review

    config = continuing(capture, models={"default": {"model": "test"},
                                         "session_timeout_seconds": 4},
                        findings={"artifacts": {"enabled": False}})
    runtime = NareRuntime(executable(tmp_path, body="import time; time.sleep(20)"),
                          timeout_seconds=4)
    result = asyncio.run(run_review(capture, config, runtime=runtime))
    assert [o.reason for o in result.initial.outcomes] == ["timeout", "timeout"]
    assert result.status == "partial" and result.verdict.none_finished
    ledger = json.loads((capture / "panel.json").read_bytes())["ledger"]
    assert [c["session_key"] for c in ledger["charged_in_full"]] == [
        "senior-dev/attempt-0001", "senior-dev/attempt-0003"]
    replay = replay_run(capture)
    assert replay.exit_code == 0 and replay.saved_identical


def test_an_outage_in_every_batch_still_gives_no_verdict(capture, monkeypatch):
    strategy, calls = stopping(monkeypatch, ["provider", "provider"], spent=0)
    result = run(strategy, capture, continuing(
        capture, findings={"artifacts": {"enabled": False}}))
    assert len(calls) == 2 and result.status == "failed" and result.verdict is None
