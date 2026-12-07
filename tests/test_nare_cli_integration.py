"""Offline proof through an explicitly installed external nare console script."""

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

import pytest
from nare_pin import RELEASE as NARE_RELEASE
from test_fanout import configure as configure_fanout
from test_review_inputs import capture as capture

from scrutare.config import BudgetSettings, parse_config
from scrutare.engine.budgets import ReviewBudgetLedger
from scrutare.engine.fanout import fan_out
from scrutare.engine.nare_session import inspect_nare_runtime, run_persona_session
from scrutare.engine.persona_inputs import PersonaReanchorInput, prepare_persona_inputs
from scrutare.engine.reanchor import ReanchorRequest, reanchor_schema
from scrutare.engine.review_inputs import prepare_review_inputs
from scrutare.engine.session_artifacts import create_attempt_directory
from scrutare.engine.session_models import NareRuntime, TokenUsage
from scrutare.engine.session_output import decode_session
from scrutare.engine.strategy import run_review
from scrutare.personas import load_persona
from scrutare.replay import replay_run

SETTING = "SCRUTARE_TEST_NARE_EXECUTABLE"


def configure(capture, **options):
    """A capture configuration whose sessions take no final answer turn unless asked.

    These proofs pin budget stops at budgets of tens of tokens, where nare's final answer
    turn would come on the first turn. The wrap-up proofs turn it on.
    """
    options.setdefault("wrapup", False)
    return configure_fanout(capture, **options)
WORKER = Path(__file__).parent / "helpers" / "nare_offline_worker.py"
FINDING = {
    "findings": [
        {
            "file": "src/app.py",
            "line": 1,
            "side": "RIGHT",
            "category": "correctness",
            "problem": "Candidate",
            "reason": "Review",
        }
    ]
}


def text(document=FINDING, *, usage=None):
    reply = {"content": [{"type": "text", "text": json.dumps(document)}]}
    if usage is not None:
        reply["usage"] = usage
    return reply


def tool(name="read", args=None, *, document=None, call_id="call"):
    args = {"path": "diff.patch"} if args is None else args
    content = [] if document is None else [{"type": "text", "text": json.dumps(document)}]
    content.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
    return {
        "content": content,
        "tool_calls": [{"id": call_id, "name": name, "args": args}],
        "stop_reason": "tool_use",
    }


@pytest.fixture
def installed():
    value = os.environ.get(SETTING)
    if value is None:
        pytest.skip(f"optional installed nare proof requires {SETTING}")
    console = Path(value)
    assert console.is_absolute() and console.is_file() and os.access(console, os.X_OK), SETTING
    shebang = console.read_text().splitlines()[0]
    assert shebang.startswith("#!/"), "installed console must identify its external interpreter"
    interpreter = Path(shlex.split(shebang[2:])[0])
    assert interpreter.is_file(), "installed console interpreter is missing"
    result = subprocess.run(
        [str(console), "--version"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        timeout=10,
    )
    assert result.returncode == 0 and result.stdout.strip() == NARE_RELEASE, result.stderr
    return console, interpreter


def offline_runtime(tmp_path, installed, *, default=None, systems=None):
    console, interpreter = installed
    spec = tmp_path / "offline-spec.json"
    spec.write_text(json.dumps({"default": default or {}, "systems": systems or {}}))
    launcher = tmp_path / "offline-nare"
    launcher.write_text(
        f"#!{interpreter} -B\nimport runpy,sys\n"
        f"sys.argv = [{str(WORKER.resolve())!r}, {str(console)!r}, "
        f"{str(spec)!r}, *sys.argv[1:]]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    launcher.chmod(0o700)
    return NareRuntime(launcher, max_turns=10, timeout_seconds=15)


def load(path):
    return json.loads(path.read_bytes())


def observations(outcome, *, http_sse=False):
    result = load(outcome.artifact_directory / "offline-observations.json")
    assert result["guard_violations"] == []
    assert result["credential_names"] == (["OPENAI_API_KEY"] if http_sse else [])
    assert result["nare_controls"] == {}
    assert result["version"] == NARE_RELEASE
    assert result["python"].startswith("3.14.")
    # A session writes inside its attempt. Only one that was sent a shared capacity
    # directory (adaptive capacity) may also write there, and only there.
    allowed = [outcome.artifact_directory.resolve()]
    argv = load(outcome.artifact_directory / "invocation.json")["argv"]
    if "--capacity-shared-dir" in argv:
        allowed.append(Path(argv[argv.index("--capacity-shared-dir") + 1]).resolve())
    assert all(any(Path(path).is_relative_to(root) for root in allowed)
               for path in result["writes"])
    return result


def single(capture, tmp_path, installed, scenario, *, limit=100, empty=False, timeout=15,
           wrapup=False):
    config = configure(capture, personas=["senior-dev"], review=limit, per=limit, empty=empty,
                       wrapup=wrapup)
    inputs = prepare_review_inputs(capture, config)
    descriptor = prepare_persona_inputs(inputs, config.personas)[0]
    ledger = ReviewBudgetLedger(("senior-dev",), config.budgets)
    lease = ledger.admit("senior-dev", "session")
    directory = create_attempt_directory(capture, "senior-dev", prepared_root=inputs.root)
    runtime = offline_runtime(tmp_path, installed, default=scenario)
    session_runtime = NareRuntime(runtime.executable, max_turns=10, timeout_seconds=timeout)

    async def execute():
        capability = await inspect_nare_runtime(runtime)
        return await run_persona_session(
            descriptor,
            config.models.default,
            lease,
            ledger=ledger,
            artifact_directory=directory,
            runtime=session_runtime,
            capability=capability,
        )

    return asyncio.run(execute()), ledger, inputs


def test_actual_context_discovery_guidance_and_batched_reads_preserve_rails(
    capture, tmp_path, installed,
):
    from test_repository_context import contextual

    config, _ = contextual(capture, max_file_bytes=50)
    document = config.to_dict()
    document["personas"] = ["senior-dev"]
    document["budgets"] = {"per_persona_tokens": 100, "review_max_tokens": 100, "wrapup": False}
    config = parse_config(json.dumps(document))
    for name in ("config.yaml", "config.json"):
        (capture / name).write_text(json.dumps(config.to_dict()))
    inputs = prepare_review_inputs(capture, config)
    manifests = ["diff.patch", "files.json", "context.json", "repository-context.json"]
    entries = load(inputs.root / "repository-context.json")["entries"]
    sources = [entry["artifact"] for entry in entries
               if entry["path"] == "src/caller.py" and entry["status"] == "captured"]
    assert len(sources) == 2

    def batch(requests):
        replies = [tool(name, args, call_id=identity) for identity, name, args in requests]
        return {
            "content": [block for reply in replies for block in reply["content"]],
            "tool_calls": [call for reply in replies for call in reply["tool_calls"]],
            "stop_reason": "tool_use",
            "usage": {"input": 2, "output": 3, "cache_read": 5, "cache_write": 8},
        }

    scenario = {"replies": [
        batch([(path, "read", {"path": path}) for path in manifests]),
        batch([(path, "read", {"path": path}) for path in sources]),
        batch([
            ("escape", "read", {"path": str(capture / "metadata.json")}),
            ("write", "write", {"path": "diff.patch", "content": "changed"}),
            ("execute", "bash", {"command": "gh api user"}),
        ]),
        text({"findings": []}, usage={"input": 2, "output": 3,
                                     "cache_read": 5, "cache_write": 8}),
    ]}
    descriptor = prepare_persona_inputs(inputs, config.personas)[0]
    ledger = ReviewBudgetLedger(("senior-dev",), config.budgets)
    lease = ledger.admit("senior-dev", "session")
    directory = create_attempt_directory(capture, "senior-dev", prepared_root=inputs.root)
    runtime = offline_runtime(tmp_path, installed, default=scenario)
    before = {p: p.read_bytes() for p in capture.rglob("*") if p.is_file()}

    async def execute():
        capability = await inspect_nare_runtime(runtime)
        return await run_persona_session(
            descriptor, config.models.default, lease, ledger=ledger,
            artifact_directory=directory, runtime=runtime, capability=capability,
        )

    outcome = asyncio.run(execute())
    observed = observations(outcome)
    # Check the installed CLI's actual task, not only the Python prompt property.
    prompt = observed["selection"]["prompt"]
    assert ("batch reads of diff.patch, files.json, context.json, "
            "and repository-context.json") in prompt
    assert "same native turn" in prompt
    assert "using these read-root-relative names" in prompt
    assert "manifest artifact names as read-root-relative paths" in prompt
    assert "finding locations still use logical repository paths" in prompt
    assert "Avoid unnecessary rereads" in prompt
    assert outcome.status == "complete" and outcome.output_available
    assert outcome.findings == () and outcome.accounting_complete and ledger.accounting_complete
    assert outcome.usage == ledger.usage == TokenUsage(8, 12, 20, 32)
    assert outcome.overshoot_tokens == 0 and not ledger.exhausted
    assert len(observed["calls"]) == 4
    assert all([item["name"] for item in call["tools"]] == ["read"]
               for call in observed["calls"])
    session = load(directory / "session.json")
    assert session["policy"] == {"tools": ["read"], "root": str(inputs.root)}
    assert session["budget"]["tokens"] == 100
    terminal = json.loads((directory / "stdout.jsonl").read_text().splitlines()[-1])
    assert terminal["budget"]["used_tokens"] == 72
    blocks = [block for message in observed["calls"][-1]["messages"]
              for block in message["content"] if block["type"] == "tool_result"]
    assert [block["tool_use_id"] for block in blocks] == [*manifests, *sources,
                                                         "escape", "write", "execute"]
    assert [block["is_error"] for block in blocks] == [False] * 6 + [True] * 3
    for block, path in zip(blocks[:6], [*manifests, *sources]):
        assert block["content"] == (inputs.root / path).read_text().rstrip("\n")
    assert "outside the root" in blocks[-3]["content"]
    assert all("not allowed" in block["content"] for block in blocks[-2:])
    assert all(p.read_bytes() == content for p, content in before.items())


def test_actual_wave_overlaps_processes_isolates_systems_and_rails(
    capture, tmp_path, installed, monkeypatch
):
    config = configure(capture, review=50, per=25)
    document = config.to_dict()
    document["models"]["overrides"] = {
        "custom": {
            "provider": "openai",
            "model": "custom-model",
            "base_url": "https://offline.invalid/v1",
        }
    }
    from scrutare.config import parse_config

    config = parse_config(json.dumps(document))
    (capture / "config.yaml").write_text(json.dumps(document))
    (capture / "config.json").write_text(json.dumps(config.to_dict()))
    monkeypatch.setenv("NARE_BASE_URL", "https://ambient.invalid/v1")
    monkeypatch.setenv("NARE_TOOLS", "write,bash")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-sentinel")
    systems = {
        load_persona("senior-dev").system_prompt: {
            "replies": [tool(document=FINDING), tool(call_id="second")],
            "barrier_participants": 2,
        },
        "Custom SYSTEM": {
            "replies": [tool(document={"findings": []}), tool(call_id="second")],
            "barrier_participants": 2,
        },
    }
    runtime = offline_runtime(tmp_path, installed, systems=systems)
    inputs = prepare_review_inputs(capture, config)
    before = {p: p.read_bytes() for p in capture.rglob("*") if p.is_file()}
    result = asyncio.run(fan_out(capture, config, runtime=runtime))
    assert [o.status for o in result.outcomes] == ["partial", "partial"]
    assert result.usage.total == 60 and result.review_overshoot_tokens == 10
    assert result.partial and result.review_exhausted and not result.failed
    left, right = [observations(o) for o in result.outcomes]
    assert left["pid"] != right["pid"]
    assert len({o.session_id for o in result.outcomes}) == 2
    assert len({o.artifact_directory for o in result.outcomes}) == 2
    assert max(left["calls"][0]["start"], right["calls"][0]["start"]) < min(
        left["calls"][0]["end"], right["calls"][0]["end"]
    )
    for observed, system, model, provider, base in [
        (left, load_persona("senior-dev").system_prompt, "default-model", "anthropic", None),
        (right, "Custom SYSTEM", "custom-model", "openai", "https://offline.invalid/v1"),
    ]:
        factory = observed["factory_calls"][0]
        assert (factory["provider"], factory["model"], factory["base_url"]) == (
            provider,
            model,
            base,
        )
        assert factory["system"] == system
        assert all([t["name"] for t in call["tools"]] == ["read"] for call in observed["calls"])
        assert len(observed["calls"]) == 2
    assert result.outcomes[0].findings[0].persona == "senior-dev"
    assert result.outcomes[1].findings == () and result.outcomes[1].output_available
    visible = json.dumps(left["calls"] + right["calls"])
    assert all(
        sentinel not in visible
        for sentinel in (
            "EXCLUDED_SENTINEL",
            "RAW_BODY_SENTINEL",
            "DISCUSSION_SENTINEL",
            "HOSTILE_FIELD",
        )
    )
    assert all(p.read_bytes() == content for p, content in before.items())
    assert inputs.root not in result.outcomes[0].artifact_directory.parents
    manifest = load(capture / "fanout.json")
    assert sum(manifest["ledger"]["allocations"].values()) == 50
    assert manifest["ledger"]["accounting_complete"] is True


@pytest.mark.parametrize(
    "limit,replies,expected,calls,available",
    [
        (
            25,
            [tool(document=FINDING), tool(document={"findings": ["invalid"]}), text()],
            "partial",
            2,
            True,
        ),
        (25, [tool(), tool(call_id="second"), text()], "partial", 2, False),
        (25, [tool(document={"findings": []}), tool(call_id="second"), text()], "partial", 2, True),
        (1, [text()], "partial", 1, True),
        (31, [tool(), tool(call_id="second"), text()], "partial", 3, True),
        (15, [text()], "complete", 1, True),
        (
            18,
            [text(usage={"input": 2, "output": 3, "cache_read": 5, "cache_write": 8})],
            "complete",
            1,
            True,
        ),
    ],
)
def test_actual_after_turn_limits_latest_valid_output_and_disjoint_cache(
    capture, tmp_path, installed, limit, replies, expected, calls, available
):
    outcome, ledger, inputs = single(
        capture, tmp_path, installed, {"replies": replies}, limit=limit
    )
    observed = observations(outcome)
    assert len(observed["calls"]) == calls
    assert outcome.status == expected and outcome.output_available == available
    assert outcome.accounting_complete and ledger.accounting_complete
    expected_usage = TokenUsage(2, 3, 5, 8) if limit == 18 else TokenUsage(10 * calls, 5 * calls)
    assert outcome.usage == expected_usage == ledger.usage
    assert outcome.overshoot_tokens == max(0, expected_usage.total - limit)
    assert ledger.exhausted
    assert ledger.admit("senior-dev", "later") is None
    session = load(outcome.artifact_directory / "session.json")
    assert session["budget"]["tokens"] == limit
    terminal = json.loads(
        (outcome.artifact_directory / "stdout.jsonl").read_text().splitlines()[-1]
    )
    assert terminal["budget"]["used_tokens"] == expected_usage.total
    if limit == 25:
        assert outcome.exit_code == 1 and outcome.stop_reason == "budget"
    if available and limit != 25:
        assert outcome.findings[0].persona == "senior-dev"
        assert outcome.exit_code == 0 and outcome.nare_status == "done"
    elif limit == 25 and replies[0].get("content", [])[0].get("type") == "text":
        document = json.loads(replies[0]["content"][0]["text"])
        assert session["output"] == document
        assert len(outcome.findings) == len(document["findings"])
    else:
        assert outcome.findings == () and session["output"] is None
    assert inputs.root.is_dir()


def direct_cli(
    tmp_path,
    installed,
    replies,
    *,
    root,
    limit=200,
    resume=None,
    max_tokens=None,
    observation_name="offline-observations.json",
    schema_document=None,
    wrapup=None,
):
    from scrutare.engine.session_output import findings_schema

    artifact = tmp_path / "direct-artifacts" if resume is None else resume.parent
    artifact.mkdir(exist_ok=True)
    schema = artifact / "schema.json"
    schema.write_text(json.dumps(findings_schema() if schema_document is None else schema_document))
    runtime = offline_runtime(tmp_path, installed, default={"replies": replies})
    spec = tmp_path / "offline-spec.json"
    document = load(spec)
    document["observation_name"] = observation_name
    spec.write_text(json.dumps(document))
    session = artifact / "session.json" if resume is None else resume
    # The proof speaks whichever contract the installed release does, as the engine does.
    advertised = json.loads(subprocess.run(
        [str(installed[0]), "contract"], capture_output=True, check=True,
        env={"PATH": "/usr/bin:/bin"}, timeout=10).stdout)
    contract = advertised["contract"]
    argv = [
        str(runtime.executable),
        "run",
        "--jsonl",
        "--yes",
        "--contract",
        str(contract),
        "--tools",
        "read",
        "--root",
        str(root),
        "--provider",
        "openai",
        "--model",
        "offline-model",
        "--system",
        "Direct isolated proof",
        "--schema",
        str(schema),
        "--budget-tokens",
        str(limit),
        "--max-turns",
        "10",
    ]
    if max_tokens is not None:
        argv.extend(["--max-tokens", str(max_tokens)])
    if wrapup is not None or "--budget-wrapup" in advertised.get("flags", {}):
        # These proofs pin budget stops at budgets of tens of tokens: no final answer turn
        # unless a proof asks for one.
        argv.extend(["--budget-wrapup", wrapup or "off"])
    argv.extend(
        ["Review copied inputs", "--session", str(session)]
        if resume is None
        else ["--resume", str(session)]
    )
    process = subprocess.run(argv, capture_output=True, env={"PATH": "/usr/bin:/bin"}, timeout=15)
    (artifact / "stdout.jsonl").write_bytes(process.stdout)
    (artifact / "stderr.txt").write_bytes(process.stderr)
    assert process.returncode in (0, 1), process.stderr.decode()
    observed = load(artifact / observation_name)
    assert observed["guard_violations"] == [] and observed["credential_names"] == []
    decoded = (
        None
        if resume is not None or schema_document is not None
        else decode_session(
            process.stdout,
            session.read_bytes(),
            persona="senior-dev",
            exit_code=process.returncode,
            expected_limit=limit,
            expected_root=root,
        )
    )
    return process, decoded, observed, session


CORRECTION_SCHEMA = {
    "type": "object",
    "properties": {"corrections": {
        "type": "array", "items": {
            "type": "object", "properties": {
                "request_id": {"type": "string"}, "file": {"type": "string"},
                "line": {"type": "integer"},
                "side": {"type": "string", "enum": ["LEFT", "RIGHT"]},
            }, "required": ["request_id", "file", "line", "side"],
            "additionalProperties": False,
        },
    }},
    "required": ["corrections"],
    "additionalProperties": False,
}


def test_actual_proof_literal_schema_matches_production():
    # Keep the preimplementation literal above as proof provenance, and bind drift explicitly.
    assert CORRECTION_SCHEMA == reanchor_schema()


@pytest.mark.parametrize("document", [
    {"corrections": []},
    {"corrections": [{"request_id": "r0001", "file": "src/app.py", "line": 3,
                       "side": "RIGHT"}]},
])
def test_actual_correction_schema_accepts_anchor_only_documents(tmp_path, installed, document):
    root = tmp_path / "read-root"
    root.mkdir()
    process, _, observed, session = direct_cli(
        tmp_path, installed, [text(document)], root=root, schema_document=CORRECTION_SCHEMA,
    )
    terminal = json.loads(process.stdout.splitlines()[-1])
    assert process.returncode == 0 and terminal["status"] == "done"
    assert terminal["output"] == load(session)["output"] == document
    assert {k: v for k, v in terminal["usage"].items() if k != "total"} == {
        k: v for k, v in load(session)["usage"].items() if k != "total"}
    assert len(observed["calls"]) == 1
    assert load(session)["policy"] == {"tools": ["read"], "root": str(root)}


@pytest.mark.parametrize("mutation", [
    "boolean-line", "invalid-side", "missing-side", "extra-field", "extra-verdict",
])
def test_actual_correction_schema_rejects_invalid_model_output_then_accepts_empty(
    tmp_path, installed, mutation,
):
    item = {"request_id": "r0001", "file": "src/app.py", "line": 3, "side": "LEFT"}
    bad = {"corrections": [item]}
    if mutation == "boolean-line":
        item["line"] = True
    elif mutation == "invalid-side":
        item["side"] = "BOTH"
    elif mutation == "missing-side":
        del item["side"]
    elif mutation == "extra-field":
        item["problem"] = "Changed"
    else:
        bad["verdict"] = "approve"
    root = tmp_path / "read-root"
    root.mkdir()
    process, _, observed, session = direct_cli(
        tmp_path, installed, [text(bad), text({"corrections": []})], root=root,
        schema_document=CORRECTION_SCHEMA,
    )
    records = [json.loads(line) for line in process.stdout.splitlines()]
    assert process.returncode == 0 and records[-1]["status"] == "done"
    assert records[-1]["output"] == load(session)["output"] == {"corrections": []}
    assert len(observed["calls"]) == 2
    assert [r["detail"]["output"] for r in records if r["type"] == "output"] == [
        {"corrections": []},
    ]
    assert "did not satisfy the required JSON Schema" in json.dumps(
        observed["calls"][1]["messages"]
    )


def test_actual_read_only_tool_dispatch_refuses_fabricated_tools_and_path_escapes(
    capture, tmp_path, installed
):
    config = configure(capture, personas=["senior-dev"])
    inputs = prepare_review_inputs(capture, config)
    root = tmp_path / "tool-root"
    root.mkdir()
    source = root / "diff.patch"
    source.write_bytes((inputs.root / "diff.patch").read_bytes())
    outside = tmp_path / "outside-secret"
    outside.write_text("OUTSIDE_SENTINEL")
    (root / "escape-link").symlink_to(outside)
    before = {p: p.read_bytes() for p in capture.rglob("*") if p.is_file()}
    replies = [
        tool("write", {"path": "diff.patch", "content": "changed"}, call_id="write"),
        tool("edit", {"path": "diff.patch", "old": "new", "new": "changed"}, call_id="edit"),
        tool("bash", {"command": "false"}, call_id="bash"),
        tool(args={"path": "../outside-secret"}, call_id="traversal"),
        tool(args={"path": str(outside)}, call_id="absolute"),
        tool(args={"path": "escape-link"}, call_id="symlink"),
        tool("ask", {"questions": ["unsafe"]}, call_id="ask"),
    ]
    contract = json.loads(subprocess.run(
        [str(installed[0]), "contract"], capture_output=True, check=True,
        env={"PATH": "/usr/bin:/bin"}, timeout=10).stdout)["contract"]
    if contract >= 2:
        # Contract 2: an ask the policy refuses is an error result and never blocks.
        replies.append(text({"findings": []}))
    process, decoded, observed, session = direct_cli(tmp_path, installed, replies, root=root)
    assert process.returncode == 0
    assert decoded.status == ("blocked" if contract == 1 else "done")
    assert len(observed["calls"]) == len(replies)
    results = [
        block
        for message in load(session)["messages"]
        for block in message["content"]
        if block["type"] == "tool_result"
    ]
    assert len(results) == 7 and all(block["is_error"] for block in results)
    assert all("not allowed" in block["content"] for block in [*results[:3], results[-1]])
    assert all("outside the root" in block["content"] for block in results[3:6])
    assert load(session)["questions"] == (["unsafe"] if contract == 1 else [])
    assert "OUTSIDE_SENTINEL" not in json.dumps(observed["calls"])
    assert source.read_bytes() == (inputs.root / "diff.patch").read_bytes()
    assert all(p.read_bytes() == contents for p, contents in before.items())


def test_actual_empty_selection_reads_only_empty_prepared_artifacts(capture, tmp_path, installed):
    replies = [
        tool(args={"path": "files.json"}, call_id="files"),
        tool(args={"path": "diff.patch"}, call_id="diff"),
        tool(args={"path": "../diff.patch"}, call_id="raw"),
        text({"findings": []}),
    ]
    config = configure(capture, personas=["senior-dev"], review=100, per=100, empty=True)
    inputs = prepare_review_inputs(capture, config)
    runtime = offline_runtime(tmp_path, installed, default={"replies": replies})
    result = asyncio.run(fan_out(capture, config, runtime=runtime))
    outcome = result.outcomes[0]
    assert inputs.effective_files == () and (inputs.root / "diff.patch").read_bytes() == b""
    assert outcome.status == "complete" and outcome.output_available and outcome.findings == ()
    assert result.usage.total == 60
    observed = observations(outcome)
    result_blocks = [
        b
        for m in observed["calls"][-1]["messages"]
        for b in m["content"]
        if b["type"] == "tool_result"
    ]
    assert result_blocks[0]["content"] == "[]" and result_blocks[1]["content"] == ""
    assert result_blocks[2]["is_error"] and "outside the root" in result_blocks[2]["content"]
    assert "EXCLUDED_SENTINEL" not in json.dumps(observed["calls"])


def test_actual_resume_cumulative_delta_and_fresh_retry_remaining_bound(
    capture, tmp_path, installed
):
    config = configure(capture, personas=["senior-dev"], review=60, per=60)
    inputs = prepare_review_inputs(capture, config)
    replies = [tool(), tool(call_id="second", document=FINDING)]
    _, first, observed, session = direct_cli(
        tmp_path, installed, replies, root=inputs.root, limit=25
    )
    assert first.usage == TokenUsage(20, 10) and len(observed["calls"]) == 2
    ledger = ReviewBudgetLedger(("senior-dev",), BudgetSettings(60, 60))
    lease = ledger.admit("senior-dev", "cumulative")
    ledger.settle(lease, first.usage, True)
    resumed = ledger.admit("senior-dev", "cumulative", first.usage)
    assert resumed.allocated_tokens == 30 and resumed.limit_tokens == 60
    _, second, observed, _ = direct_cli(
        tmp_path,
        installed,
        [text()],
        root=inputs.root,
        limit=resumed.limit_tokens,
        resume=session,
        observation_name="resume-observations.json",
    )
    assert second is None and len(observed["calls"]) == 1
    persisted = load(session)
    terminal = json.loads((session.parent / "stdout.jsonl").read_text().splitlines()[-1])
    assert {k: v for k, v in terminal["usage"].items() if k != "total"} == {
        k: v for k, v in persisted["usage"].items() if k != "total"}
    assert terminal["status"] == persisted["status"] == "done"
    cumulative = TokenUsage(
        *(persisted["usage"][field] for field in ("input", "output", "cache_read", "cache_write"))
    )
    assert cumulative == TokenUsage(30, 15)
    ledger.observe(resumed, cumulative)
    assert ledger.usage.total == 45
    ledger.settle(resumed, cumulative, True)
    assert ledger.usage.total == 45
    retry = ledger.admit("senior-dev", "fresh-retry")
    assert retry.baseline == TokenUsage() and retry.allocated_tokens == retry.limit_tokens == 15
    descriptor = prepare_persona_inputs(inputs, config.personas)[0]
    attempt = create_attempt_directory(capture, "senior-dev", attempt=2, prepared_root=inputs.root)
    runtime = offline_runtime(tmp_path, installed, default={"replies": [text()]})

    async def execute():
        capability = await inspect_nare_runtime(runtime)
        return await run_persona_session(
            descriptor,
            config.models.default,
            retry,
            ledger=ledger,
            artifact_directory=attempt,
            runtime=runtime,
            capability=capability,
        )

    outcome = asyncio.run(execute())
    assert outcome.status == "complete" and outcome.usage.total == 15
    assert ledger.usage.total == 60 and ledger.admit("senior-dev", "later") is None
    observations(outcome)


def test_actual_response_max_tokens_is_separate_from_cumulative_budget(
    capture, tmp_path, installed
):
    config = configure(capture, personas=["senior-dev"])
    inputs = prepare_review_inputs(capture, config)
    _, decoded, observed, _ = direct_cli(
        tmp_path,
        installed,
        [tool(), tool(call_id="second"), text()],
        root=inputs.root,
        limit=31,
        max_tokens=5,
    )
    assert decoded.status == "done" and decoded.partial and decoded.usage.total == 45
    assert observed["factory_calls"][0]["max_tokens"] == 5
    assert len(observed["calls"]) == 3


def test_actual_provider_failure_preserves_sibling_outputs_and_logs(capture, tmp_path, installed):
    config = configure(capture, review=100, per=50)
    runtime = offline_runtime(
        tmp_path,
        installed,
        systems={
            load_persona("senior-dev").system_prompt: {
                "replies": [text()],
                "barrier_participants": 2,
            },
            "Custom SYSTEM": {"error": "offline provider failure", "barrier_participants": 2},
        },
    )
    result = asyncio.run(fan_out(capture, config, runtime=runtime))
    assert [o.status for o in result.outcomes] == ["complete", "failed"]
    assert result.failed and result.partial
    assert result.outcomes[0].findings and result.outcomes[0].output_available
    assert result.outcomes[1].reason == "provider" and not result.outcomes[1].accounting_complete
    assert load(capture / "fanout.json")["ledger"]["accounting_complete"] is False
    for outcome in result.outcomes:
        observations(outcome)
        assert (outcome.artifact_directory / "stdout.jsonl").is_file()
        assert (outcome.artifact_directory / "stderr.txt").is_file()
        assert (outcome.artifact_directory / "result.json").is_file()
    failed_text = (result.outcomes[1].artifact_directory / "stdout.jsonl").read_text()
    assert "offline provider failure" in failed_text


def assert_reaped(pid):
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_single_timeout_applies_to_session_after_runtime_inspection(capture, tmp_path, monkeypatch):
    inspected = []
    executed = []
    result = object()

    async def inspect(runtime):
        inspected.append(runtime.timeout_seconds)
        return "verified"

    async def run(*args, runtime, capability, **kwargs):
        executed.append((runtime.timeout_seconds, capability))
        return result

    monkeypatch.setattr(__import__(__name__), "inspect_nare_runtime", inspect)
    monkeypatch.setattr(__import__(__name__), "run_persona_session", run)
    outcome, _, _ = single(
        capture, tmp_path, (Path("/offline/nare"), "/usr/bin/python3"), {}, timeout=0.7
    )
    assert outcome is result
    assert inspected == [15]
    assert executed == [(0.7, "verified")]


def test_actual_timeout_reaps_runtime_and_marks_accounting_uncertain(capture, tmp_path, installed):
    outcome, ledger, _ = single(
        capture, tmp_path, installed, {"replies": [text()], "delay_seconds": 30}, timeout=5
    )
    assert outcome.status == "failed" and outcome.reason == "timeout"
    assert not outcome.accounting_complete and not ledger.accounting_complete
    assert ledger.admit("senior-dev", "later") is None
    marker = load(outcome.artifact_directory / "transport-ready.json")
    assert_reaped(marker["pid"])
    assert (outcome.artifact_directory / "stdout.jsonl").exists()
    assert (outcome.artifact_directory / "stderr.txt").exists()


def test_actual_caller_cancellation_reaps_every_overlapping_runtime(capture, tmp_path, installed):
    config = configure(capture)
    runtime = offline_runtime(
        tmp_path,
        installed,
        default={"replies": [text()], "barrier_participants": 2, "delay_seconds": 10},
    )

    async def scenario():
        task = asyncio.create_task(fan_out(capture, config, runtime=runtime))
        deadline = time.monotonic() + 5
        while len(list(capture.glob("sessions/*/attempt-0001/transport-ready.json"))) < 2:
            if task.done():
                await task
                pytest.fail("wave finished before both runtimes entered transport")
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        pids = [
            load(p)["pid"] for p in capture.glob("sessions/*/attempt-0001/transport-ready.json")
        ]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(set(pids)) == 2
        for pid in pids:
            assert_reaped(pid)

    asyncio.run(scenario())
    assert not (capture / "fanout.json").exists()
    results = [load(p) for p in capture.glob("sessions/*/attempt-0001/result.json")]
    assert len(results) == 2 and all(r["reason"] == "cancelled" for r in results)
    assert all(r["accounting_complete"] is False for r in results)


def test_actual_zero_quota_personas_create_records_without_processes(capture, tmp_path, installed):
    config = configure(capture, personas=["senior-dev", "security", "devops"], review=1)
    runtime = offline_runtime(tmp_path, installed, default={"replies": [text()]})
    result = asyncio.run(fan_out(capture, config, runtime=runtime))
    assert [o.status for o in result.outcomes] == ["partial", "not_started", "not_started"]
    assert result.usage.total == 15 and result.review_overshoot_tokens == 14
    assert result.partial and result.review_exhausted and not result.failed
    assert len(observations(result.outcomes[0])["calls"]) == 1
    for outcome in result.outcomes[1:]:
        assert outcome.reason == "review_budget" and outcome.invocation_limit == 0
        assert outcome.session_id is None and outcome.usage == TokenUsage()
        assert {p.name for p in outcome.artifact_directory.iterdir()} == {"result.json"}
        assert load(outcome.artifact_directory / "result.json")["status"] == "not_started"


def test_actual_latest_valid_empty_replaces_earlier_candidates(capture, tmp_path, installed):
    replies = [tool(document=FINDING), tool(document={"findings": []}, call_id="replacement")]
    outcome, _, _ = single(capture, tmp_path, installed, {"replies": replies}, limit=25)
    assert outcome.status == "partial" and outcome.output_available
    assert outcome.findings == ()
    assert load(outcome.artifact_directory / "session.json")["output"] == {"findings": []}
    assert len(observations(outcome)["calls"]) == 2


BAD_ANCHOR = {"findings": [{**FINDING["findings"][0], "line": 99}]}
CORRECTED = {"corrections": [
    {"request_id": "r0001", "file": "src/app.py", "line": 1, "side": "RIGHT"},
]}


def actual_panel(capture, tmp_path, installed, request, *, initial, correction=None,
                 limit=100, personas=None, systems=None, max_turns=10, wrapup=False):
    """Use the complete producer with transport scripts selected by unchanged invocation data."""
    config = configure(capture, personas=personas or ["senior-dev"], review=limit, per=limit,
                       wrapup=wrapup)
    inputs = prepare_review_inputs(capture, config)
    before = {p: p.read_bytes() for p in capture.rglob("*") if p.is_file()}
    runtime = offline_runtime(tmp_path, installed, systems=systems)
    runtime = NareRuntime(runtime.executable, max_turns=max_turns, timeout_seconds=15)
    spec_path = tmp_path / "offline-spec.json"
    spec = load(spec_path)
    spec["scenarios"] = [{
        "purpose": "review", "attempt": "attempt-0001", "prompt_prefix": "Review the captured",
        "scenario": initial,
    }]
    if correction is not None:
        spec["scenarios"].append({
            "purpose": "reanchor", "attempt": "attempt-0002",
            "prompt_prefix": "Correct only the anchors", "scenario": correction,
        })
    # Explicit system-specific selections may override the wave scenario, without rewriting it.
    for system, scenario in (systems or {}).items():
        spec["scenarios"].insert(0, {
            "purpose": "review", "attempt": "attempt-0001",
            "prompt_prefix": "Review the captured", "system": system, "scenario": scenario,
        })
    spec_path.write_text(json.dumps(spec))
    try:
        result = asyncio.run(run_review(capture, config, runtime=runtime))
    finally:
        # Preserve real invocation/session/output/guard evidence before pytest deletes tmp_path.
        destination = os.environ.get("SCRUTARE_TEST_EVIDENCE_DIR")
        if destination:
            target = Path(destination) / request.node.name
            target.mkdir(parents=True, exist_ok=False)
            shutil.copytree(capture, target / "run")
            shutil.copy2(spec_path, target / spec_path.name)
            shutil.copy2(runtime.executable, target / "offline-nare")
    assert all(p.read_bytes() == contents for p, contents in before.items())
    return result, inputs, config


def assert_panel_evidence(result, inputs, config):
    """Reconcile real persisted and streamed evidence with the public producer result."""
    panel = load(result.run_dir / "panel.json")
    assert panel["strategy"] == "panel" and panel["convergence_passes"] == 1
    assert panel["status"] == result.status and panel["head_sha"] == "abc123"
    assert panel["initial"] == {"purpose": "review", "result": result.initial.to_dict()}
    assert panel["ledger"]["usage"] == result.usage.to_dict()
    assert panel["ledger"]["active_reservations"] == []
    assert panel["ledger"]["accounting_complete"] == result.accounting_complete
    assert load(result.run_dir / "fanout.json")["result"] == result.initial.to_dict()
    assert sum(o.usage.total for o in (*result.initial.outcomes, *result.corrections)) == (
        result.usage.total
    )
    descriptors = {d.persona.name: d for d in prepare_persona_inputs(inputs, config.personas)}
    for outcome in (*result.initial.outcomes, *result.corrections):
        assert load(outcome.artifact_directory / "result.json")["status"] == outcome.status
        if outcome.status == "not_started":
            assert {p.name for p in outcome.artifact_directory.iterdir()} == {"result.json"}
            continue
        observed = observations(outcome)
        assert "selection" in observed, "offline fixture must select by purpose/prompt/attempt"
        invocation = load(outcome.artifact_directory / "invocation.json")
        persisted = load(outcome.artifact_directory / "session.json")
        terminal = json.loads(
            (outcome.artifact_directory / "stdout.jsonl").read_text().splitlines()[-1]
        )
        assert persisted["policy"] == {"tools": ["read"], "root": str(inputs.root)}
        assert {k: v for k, v in persisted["usage"].items() if k != "total"} == {
            k: v for k, v in terminal["usage"].items() if k != "total"}
        if outcome.accounting_complete:
            assert persisted["usage"] == {"cost": None, "estimated": False, **{
                key: getattr(outcome.usage, key)
                for key in ("input", "output", "cache_read", "cache_write")
            }}
            assert persisted["turns"] == len(observed["calls"])
        assert persisted["output"] == terminal["output"]
        assert persisted["budget"]["tokens"] == outcome.invocation_limit
        assert persisted["turns"] <= len(observed["calls"]) <= invocation["max_turns"]
        assert invocation["allocated_tokens"] == invocation["invocation_limit"] == (
            outcome.allocated_tokens
        )
        purpose = "reanchor" if outcome in result.corrections else "review"
        assert observed["selection"]["purpose"] == purpose
        assert observed["selection"]["attempt"] == outcome.artifact_directory.name
        assert observed["arguments"] == invocation["argv"][1:]
        descriptor = descriptors[outcome.persona]
        factory = observed["factory_calls"][0]
        assert factory["system"] == descriptor.persona.system_prompt
        rail = config.models.for_persona(outcome.persona)
        assert (factory["provider"], factory["model"], factory["base_url"]) == (
            rail.provider, rail.model, rail.base_url,
        )
        assert all([t["name"] for t in call["tools"]] == ["read"] for call in observed["calls"])
        if purpose == "review":
            assert observed["selection"]["prompt"] == descriptor.prompt
        else:
            assert invocation["purpose"] == "reanchor"
            assert invocation["session_key"] == f"{outcome.persona}/attempt-0002"
            assert load(outcome.artifact_directory / "reanchor.schema.json") == CORRECTION_SCHEMA
            requests = tuple(ReanchorRequest(item["request_id"], next(
                finding for initial in result.initial.outcomes for finding in initial.findings
                if {"anchor": asdict(finding.anchor),
                    "category": finding.category, "problem": finding.problem,
                    "reason": finding.reason, "persona": finding.persona} == item["original"]
            )) for item in invocation["requests"])
            assert observed["selection"]["prompt"] == PersonaReanchorInput(
                inputs, descriptor.persona, requests,
            ).prompt
        visible = json.dumps(observed["calls"])
        assert all(sentinel not in visible for sentinel in (
            "EXCLUDED_SENTINEL", "RAW_BODY_SENTINEL", "DISCUSSION_SENTINEL", "HOSTILE_FIELD",
        ))
    assert not list(result.run_dir.glob("sessions/*/attempt-0003"))
    if result.verdict is None:
        assert not (result.run_dir / "findings.json").exists()
        assert not (result.run_dir / "verdict.json").exists()
    else:
        assert load(result.run_dir / "findings.json") == [
            f.to_dict() for f in result.verdict.findings
        ]
        assert (result.run_dir / "verdict.json").read_bytes() == result.verdict.to_bytes()
        assert result.verdict.exhaustion is None
        replay = replay_run(result.run_dir)
        assert replay.exit_code == 0 and replay.saved_identical is True
        assert replay.posted_identical is None and replay.posting.status == "absent"


def test_actual_panel_complete_correction_uses_only_remaining_allowance(
    capture, tmp_path, installed, request,
):
    initial = {"replies": [tool(document=BAD_ANCHOR), tool(call_id="two"),
                           tool(call_id="three"), text(BAD_ANCHOR)]}
    correction = {"replies": [tool(), text(CORRECTED)]}
    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, initial=initial, correction=correction,
    )
    assert result.status == "complete" and result.verdict.verdict == "changes_requested"
    assert result.initial.usage.total == 60 and result.usage.total == 90
    assert result.corrections[0].allocated_tokens == result.corrections[0].invocation_limit == 40
    assert result.corrections[0].usage.total == 30
    finding = result.verdict.findings[0]
    assert finding.anchor.file == "src/app.py" and finding.anchor.line == 1
    assert finding.problem == "Candidate" and finding.categories == ("correctness",)
    assert [f.persona for f in finding.sources] == ["senior-dev"]
    sessions = load(capture / "panel.json")["ledger"]["sessions"]
    assert [s["session_key"] for s in sessions] == [
        "senior-dev/attempt-0001", "senior-dev/attempt-0002",
    ]
    assert [s["usage"]["total"] for s in sessions] == [60, 30]
    assert_panel_evidence(result, inputs, config)


@pytest.mark.parametrize("limit,correction,want,available,usage,verdict", [
    (60, {"replies": [text(CORRECTED)]}, "not_started", False, 60, "approve"),
    (100, {"replies": [tool(), tool(call_id="two"), tool(call_id="three")]},
     "partial", False, 105, "approve"),
    (85, {"replies": [tool(document=CORRECTED), tool(call_id="two")]},
     "partial", True, 90, "changes_requested"),
    (85, {"replies": [tool(document={"corrections": []}), tool(call_id="two")]},
     "partial", True, 90, "approve"),
    (100, {"error": "offline correction failure"}, "failed", False, 60, None),
    (100, {"replies": [text({"corrections": [
        {"request_id": "r9999", "file": "src/app.py", "line": 1, "side": "RIGHT"},
    ]})]}, "failed", False, 75, None),
    (100, {"replies": [text({"corrections": [
        {"request_id": "r0001", "file": "vendor/secret.md", "line": 1, "side": "RIGHT"},
    ]})]}, "complete", True, 75, "approve"),
])
def test_actual_panel_correction_budget_and_fatal_boundaries(
    capture, tmp_path, installed, request, limit, correction, want, available, usage, verdict,
):
    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, limit=limit,
        initial={"replies": [tool(document=BAD_ANCHOR), tool(call_id="two"),
                             tool(call_id="three"), text(BAD_ANCHOR)]},
        correction=correction,
    )
    assert len(result.corrections) == 1, "scripted initial findings must reach correction"
    assert result.corrections[0].status == want
    assert result.corrections[0].output_available == available and result.usage.total == usage
    assert result.status == ("failed" if verdict is None else (
        "complete" if want == "complete" else "partial"))
    assert (None if result.verdict is None else result.verdict.verdict) == verdict
    if verdict == "approve":
        assert result.verification.accepted == () and len(result.verification.dropped) == 1
    assert load(capture / "panel.json")["ledger"]["overshoot_tokens"] == max(0, usage - limit)
    assert_panel_evidence(result, inputs, config)


@pytest.mark.parametrize("initial,limit,want,available,verdict", [
    ({"replies": [tool(document=FINDING), tool(call_id="two")]}, 25, "partial", True,
     "changes_requested"),
    ({"replies": [tool(document={"findings": []}), tool(call_id="two")]}, 25,
     "partial", True, "approve"),
    # A budget stop with no answer from the only persona posts a review saying so.
    ({"replies": [tool(), tool(call_id="two")]}, 25, "partial", False, "escalated"),
    ({"error": "offline initial failure"}, 100, "failed", False, None),
])
def test_actual_panel_partial_initial_documents_and_missing_output(
    capture, tmp_path, installed, request, initial, limit, want, available, verdict,
):
    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, initial=initial, limit=limit,
    )
    assert result.initial.outcomes[0].status == want
    assert result.initial.outcomes[0].output_available == available
    assert result.corrections == ()
    assert result.status == ("failed" if verdict is None else "partial")
    assert (None if result.verdict is None else result.verdict.verdict) == verdict
    assert_panel_evidence(result, inputs, config)


# A turn that reads, counting most of a 2,000-token budget, then the answer. The pinned nare
# makes the second turn its final answer turn (tools disabled) once 85% is counted.
WRAPUP_LIMIT = 2000
WRAPUP_REPLIES = [{**tool(), "usage": {"input": 1800, "output": 10}}, text(FINDING)]


def test_actual_session_answers_on_the_final_turn_before_its_budget(
    capture, tmp_path, installed,
):
    outcome, ledger, _ = single(capture, tmp_path, installed, {"replies": WRAPUP_REPLIES},
                                limit=WRAPUP_LIMIT, wrapup=0.85)
    argv = load(outcome.artifact_directory / "invocation.json")["argv"]
    assert argv.count("--budget-wrapup") == 1
    assert argv[argv.index("--budget-wrapup") + 1] == "0.85"
    # nare ended the run done with budget_wrapup: kept, but never read as complete.
    assert (outcome.nare_status, outcome.stop_reason) == ("done", "budget_wrapup")
    assert (outcome.status, outcome.reason) == ("partial", "stopped_early")
    assert outcome.output_available and len(outcome.findings) == 1
    assert outcome.accounting_complete and ledger.accounting_complete
    records = [json.loads(line) for line in
               (outcome.artifact_directory / "stdout.jsonl").read_text().splitlines()]
    notices = [r["detail"]["budget_wrapup"] for r in records
               if r["type"] == "progress" and "budget_wrapup" in r["detail"]]
    assert len(notices) == 1 and notices[0]["share"] == 0.85
    assert notices[0]["tokens"] == WRAPUP_LIMIT
    assert records[-1]["budget"]["wrapup"] == 0.85
    # The final turn kept the tool set and forbade calls.
    calls = observations(outcome)["calls"]
    assert len(calls) == 2 and "tool_choice" not in calls[0]
    assert calls[1]["tool_choice"] == "none" and calls[1]["tools"] == calls[0]["tools"]


def test_actual_session_with_the_final_turn_off_stops_at_its_budget(
    capture, tmp_path, installed,
):
    outcome, _, _ = single(capture, tmp_path, installed,
                           {"replies": [*WRAPUP_REPLIES[:1],
                                        {**tool(call_id="two"), "usage": {"input": 300}}]},
                           limit=WRAPUP_LIMIT, wrapup=False)
    argv = load(outcome.artifact_directory / "invocation.json")["argv"]
    assert argv[argv.index("--budget-wrapup") + 1] == "off"
    assert (outcome.nare_status, outcome.stop_reason) == ("error", "budget")
    assert (outcome.status, outcome.reason) == ("partial", "budget")
    assert not outcome.output_available


def test_actual_panel_marks_a_wrapped_up_persona_stopped_early(
    capture, tmp_path, installed, request,
):
    from scrutare.poster.payload import build_review_payload

    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, initial={"replies": WRAPUP_REPLIES},
        limit=WRAPUP_LIMIT, wrapup=0.85,
    )
    outcome = result.initial.outcomes[0]
    assert (outcome.status, outcome.reason, outcome.stop_reason) == (
        "partial", "stopped_early", "budget_wrapup")
    # Its finding is kept, the review is partial, and it is never an approval.
    assert result.status == "partial" and result.corrections == ()
    assert result.verdict.verdict == "changes_requested"
    assert [m.to_dict() for m in result.verdict.missing] == [
        {"persona": "senior-dev", "status": "partial", "reason": "budget_wrapup",
         "kept_findings": True}]
    payload = build_review_payload(result.verdict, inputs.root.joinpath("diff.patch").read_bytes(),
                                   head_sha="a" * 40, strategy="panel", post_mode="review",
                                   run_id="0" * 32)
    assert ("Stopped early: senior\\-dev (partial: budget\\_wrapup). It stopped before "
            "finishing; the findings it returned are included. It is not an approval.\n"
            ) in payload.body
    assert_panel_evidence(result, inputs, config)


def test_actual_panel_unadmitted_initial_leaves_a_marked_verdict(
    capture, tmp_path, installed, request,
):
    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, limit=1, personas=["senior-dev", "security"],
        initial={"replies": [text(FINDING)]},
    )
    assert [o.status for o in result.initial.outcomes] == ["partial", "not_started"]
    assert result.status == "partial" and result.corrections == ()
    assert result.verdict.verdict == "changes_requested"
    assert [m.to_dict() for m in result.verdict.missing] == [
        {"persona": "security", "status": "not_started", "reason": "review_budget"}]
    assert_panel_evidence(result, inputs, config)


def test_actual_panel_correction_tools_preserve_filtered_root(
    capture, tmp_path, installed, request,
):
    correction = {"replies": [
        tool(args={"path": "diff.patch"}, call_id="diff"),
        tool(args={"path": "files.json"}, call_id="files"),
        tool(args={"path": "context.json"}, call_id="context"),
        tool(args={"path": "../diff.patch"}, call_id="raw"),
        tool(args={"path": str(capture / "diff.patch")}, call_id="absolute-raw"),
        tool(args={"path": "../sessions/senior-dev/attempt-0001/session.json"}, call_id="sibling"),
        tool(args={"path": "vendor/secret.md"}, call_id="excluded"),
        tool("write", {"path": "diff.patch", "content": "changed"}, call_id="write"),
        tool("edit", {"path": "diff.patch", "old": "new", "new": "changed"}, call_id="edit"),
        tool("bash", {"command": "false"}, call_id="bash"),
        text(CORRECTED),
    ]}
    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, initial={"replies": [text(BAD_ANCHOR)]},
        # Eleven real turns, including final output, need room under the fixture turn bound.
        correction=correction, limit=200, max_turns=12,
    )
    assert result.status == "complete" and result.verdict.verdict == "changes_requested"
    assert result.usage.total == 180
    observed = observations(result.corrections[0])
    blocks = [b for m in observed["calls"][-1]["messages"] for b in m["content"]
              if b["type"] == "tool_result"]
    assert len(blocks) == 10
    assert [b["is_error"] for b in blocks] == [False, False, False, True, True, True,
                                             True, True, True, True]
    assert blocks[0]["content"] == (inputs.root / "diff.patch").read_text().rstrip("\n")
    assert json.loads(blocks[1]["content"]) == load(inputs.root / "files.json")
    assert json.loads(blocks[2]["content"]) == load(inputs.root / "context.json")
    assert all("outside the root" in b["content"] for b in blocks[3:6])
    assert all("not allowed" in b["content"] for b in blocks[7:])
    assert_panel_evidence(result, inputs, config)


def test_actual_panel_failed_initial_preserves_completed_sibling(
    capture, tmp_path, installed, request,
):
    result, inputs, config = actual_panel(
        capture, tmp_path, installed, request, limit=100,
        personas=["senior-dev", {"name": "custom", "system_prompt": "Custom SYSTEM"}],
        initial={"replies": [text(FINDING)]},
        systems={
            load_persona("senior-dev").system_prompt: {"replies": [text(FINDING)],
                                                       "barrier_participants": 2},
            "Custom SYSTEM": {"error": "offline sibling failure", "barrier_participants": 2},
        },
    )
    assert [o.status for o in result.initial.outcomes] == ["complete", "failed"]
    # The sibling's finished review stands, marked with the persona that failed.
    assert result.status == "partial" and not result.accounting_complete
    assert result.verdict.verdict == "changes_requested"
    assert [m.to_dict() for m in result.verdict.missing] == [
        {"persona": "custom", "status": "failed", "reason": "provider"}]
    assert result.initial.outcomes[0].findings and result.corrections == ()
    assert_panel_evidence(result, inputs, config)


def test_actual_panel_order_duplicates_conflicts_and_exact_correction_rails(
    capture, tmp_path, installed, request, monkeypatch,
):
    config = configure(capture, review=200, per=100)
    document = config.to_dict()
    document["rounds"] = {"max": 7}
    document["models"]["overrides"] = {"custom": {
        "provider": "openai", "model": "custom-model", "base_url": "https://offline.invalid/v1",
    }}
    config = parse_config(json.dumps(document))
    (capture / "config.yaml").write_text(json.dumps(document))
    (capture / "config.json").write_text(json.dumps(config.to_dict()))
    inputs = prepare_review_inputs(capture, config)
    before = {p: p.read_bytes() for p in capture.rglob("*") if p.is_file()}
    monkeypatch.setenv("NARE_TOOLS", "write,bash")
    monkeypatch.setenv("NARE_BASE_URL", "https://ambient.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-sentinel")
    advisory = {**FINDING["findings"][0], "category": "style", "problem": "Advisory"}
    senior = {"findings": [*BAD_ANCHOR["findings"], *BAD_ANCHOR["findings"], advisory]}
    custom = {"findings": [{**BAD_ANCHOR["findings"][0], "category": "docs"}]}
    runtime = offline_runtime(tmp_path, installed, systems={
        load_persona("senior-dev").system_prompt: {"replies": [text(senior)],
                                                   "barrier_participants": 2,
                                                   "delay_seconds": 0.1},
        "Custom SYSTEM": {"replies": [text(custom)], "barrier_participants": 2},
    })
    spec_path = tmp_path / "offline-spec.json"
    spec = load(spec_path)
    spec["scenarios"] = [{
        "purpose": "reanchor", "attempt": "attempt-0002",
        "prompt_prefix": "Correct only the anchors",
        "scenario": {"replies": [text(CORRECTED)]},
    }]
    spec_path.write_text(json.dumps(spec))
    result = asyncio.run(run_review(capture, config, runtime=runtime))
    if destination := os.environ.get("SCRUTARE_TEST_EVIDENCE_DIR"):
        target = Path(destination) / request.node.name
        target.mkdir(parents=True, exist_ok=False)
        shutil.copytree(capture, target / "run")
        shutil.copy2(spec_path, target / spec_path.name)
        shutil.copy2(runtime.executable, target / "offline-nare")
    assert all(p.read_bytes() == contents for p, contents in before.items())
    assert result.status == "complete" and result.verdict.verdict == "changes_requested"
    assert [o.persona for o in result.initial.outcomes] == ["senior-dev", "custom"]
    assert [o.persona for o in result.corrections] == ["senior-dev", "custom"]
    assert [o.allocated_tokens for o in result.corrections] == [85, 85]
    assert result.initial.usage.total == 30 and result.usage.total == 60
    candidate, advisory = result.verdict.findings
    assert candidate.problem == "Candidate" and advisory.problem == "Advisory"
    assert [(f.persona, f.category, f.problem, f.reason) for f in candidate.sources] == [
        ("senior-dev", "correctness", "Candidate", "Review"),
        ("senior-dev", "correctness", "Candidate", "Review"),
        ("custom", "docs", "Candidate", "Review"),
    ]
    assert candidate.categories == ("correctness", "docs")
    panel = load(capture / "panel.json")
    assert [len(group["requests"]) for group in panel["corrections"]] == [1, 1]
    assert [[r["request_id"] for r in group["requests"]] for group in panel["corrections"]] == [
        ["r0001"], ["r0001"],
    ]
    observed = [observations(o) for o in result.initial.outcomes]
    assert observed[1]["calls"][0]["end"] < observed[0]["calls"][0]["end"]
    assert len({o.session_id for o in (*result.initial.outcomes, *result.corrections)}) == 4
    assert_panel_evidence(result, inputs, config)


def sse_choice(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def sse_scenario(failure=None):
    first = [
        sse_choice({"tool_calls": [{"index": 0, "id": "read-", "function": {
            "name": "re", "arguments": '{"path": "diff.'}}]}),
        sse_choice({"tool_calls": [{"index": 0, "id": "1", "function": {
            "name": "ad", "arguments": 'patch"}'}}]}),
        sse_choice({}, "tool_calls"),
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3,
                                  "prompt_tokens_details": {"cached_tokens": 5}}},
        "[DONE]",
    ]
    findings = json.dumps(FINDING)
    second = [
        sse_choice({"content": findings[:23]}),
        sse_choice({"content": findings[23:]}),
        sse_choice({}, "stop"),
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 9,
                                  "prompt_tokens_details": {"cached_tokens": 8}}},
        "[DONE]",
    ]
    if failure == "missing_usage":
        second.pop(-2)
    if failure == "interrupted":
        second = second[:2]
    return {"http_sse": {"turns": [{"frames": first}, {
        "frames": second, "interrupt": failure == "interrupted"}]}}


def streaming_review(capture, tmp_path, installed, failure=None):
    config = configure(capture, personas=["senior-dev"], review=100, per=100)
    document = config.to_dict()
    document["models"]["default"] = {
        "provider": "openai", "model": "offline-model", "base_url": "https://offline.invalid/v1"}
    config = parse_config(json.dumps(document))
    (capture / "config.yaml").write_text(json.dumps(document))
    (capture / "config.json").write_text(json.dumps(config.to_dict()))
    runtime = offline_runtime(tmp_path, installed, default=sse_scenario(failure))
    spec_path = tmp_path / "offline-spec.json"
    specification = load(spec_path)
    # A public dummy credential lets the actual nare factory initialize. No live key is read.
    specification["environment"] = {"OPENAI_API_KEY": "offline-test-key"}
    spec_path.write_text(json.dumps(specification))
    return asyncio.run(run_review(capture, config, runtime=runtime))


def test_actual_openai_sse_tool_fragments_usage_and_verdict(capture, tmp_path, installed):
    result = streaming_review(capture, tmp_path, installed)
    outcome = result.initial.outcomes[0]
    observed = observations(outcome, http_sse=True)
    # Removing the version-gated --stream yields a buffered HTTP request and no verdict.
    assert result.status == "complete", (outcome.reason, observed["calls"])
    assert result.verdict.verdict == "changes_requested"
    assert outcome.findings[0].problem == "Candidate"
    assert outcome.usage == result.usage == TokenUsage(19, 12, 13, 0)
    assert outcome.accounting_complete
    assert load(capture / "fanout.json")["ledger"]["accounting_complete"]
    assert len(observed["calls"]) == 2
    assert observed["factory_calls"] == []
    first, second = [call["payload"] for call in observed["calls"]]
    assert first["stream"] is True and second["stream"] is True
    assert [t["function"]["name"] for t in first["tools"]] == ["read"]
    read_result = next(m for m in second["messages"] if m["role"] == "tool")
    assert read_result["tool_call_id"] == "read-1"
    assert "src/app.py" in read_result["content"]
    session = load(outcome.artifact_directory / "session.json")
    assert session["output"] == FINDING
    assert session["usage"]["input"] == 19 and session["usage"]["cache_read"] == 13
    assert replay_run(capture).saved_identical


@pytest.mark.parametrize("failure", ["interrupted", "missing_usage"])
def test_actual_openai_incomplete_sse_has_no_output_or_verdict(
    capture, tmp_path, installed, failure
):
    result = streaming_review(capture, tmp_path, installed, failure)
    outcome = result.initial.outcomes[0]
    observed = observations(outcome, http_sse=True)
    assert len(observed["calls"]) == 2
    assert result.status == "failed" and result.verdict is None
    assert outcome.status == "failed" and not outcome.output_available
    assert outcome.findings == ()
    assert outcome.usage == result.usage == TokenUsage(7, 3, 5, 0)
    assert not outcome.accounting_complete
    assert not load(capture / "fanout.json")["ledger"]["accounting_complete"]
    assert not (capture / "verdict.json").exists()
    session = load(outcome.artifact_directory / "session.json")
    assert session["output"] is None
    events = [json.loads(line) for line in
              (outcome.artifact_directory / "stdout.jsonl").read_text().splitlines()]
    assert any(e["type"] == "progress" and "Candidate" in e["text"] for e in events)
    assert len([e for e in events if e["type"] == "cost"]) == 1
    error = events[-1]["error"]
    assert ("offline interrupted SSE" if failure == "interrupted"
            else "incomplete model stream") in error
