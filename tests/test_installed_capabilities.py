"""The pinned console's own contract data drives what a session is sent."""

import asyncio
import json
import os
import shutil
import subprocess
from dataclasses import replace

from nare_pin import RELEASE as NARE_RELEASE
from test_fanout import configure
from test_installed_structured_output import http_scenario
from test_nare_cli_integration import installed as installed
from test_nare_cli_integration import load, observations, offline_runtime, single, text
from test_review_inputs import capture as capture

from scrutare.config import parse_config
from scrutare.engine import fanout
from scrutare.engine.nare_session import inspect_nare_runtime
from scrutare.engine.strategy import run_review
from scrutare.replay import replay_run

SYSTEM = "--lead with a dash.\r\nKeep CRLF, a tab\t and \u2713 \u00e9.\n\n"


def test_installed_runtime_advertises_every_option_scrutare_gates(tmp_path, installed):
    capability = asyncio.run(inspect_nare_runtime(offline_runtime(tmp_path, installed)))
    assert (capability.version, capability.contract) == (NARE_RELEASE, 4)
    for switch in ("--stream", "--jsonl", "--yes", "--cache-breakpoints"):
        flag = capability.flag(switch)
        assert flag is not None and not flag.takes_value
    for option in ("--max-cutoffs", "--request-retries", "--request-retry-seconds",
                   "--max-corrections", "--proxy-num-retries", "--system-file",
                   "--prompt-file", "--compaction-trigger", "--compaction-target"):
        flag = capability.flag(option)
        assert flag is not None and flag.takes_value and flag.choices is None
    assert capability.advertises("--compaction", "elide")
    assert capability.advertises("--structured-output", "json_schema")
    assert capability.advertises("--effort", "high")
    assert not capability.advertises("--effort", "extreme")
    assert capability.structured_output == ("json_schema", "json_object", "tool_call")
    assert capability.structured_output_providers == ("anthropic", "openai")
    # The pinned nare offers the json_object and tool_call encodings on openai only (nare #313).
    for mode in ("json_object", "tool_call"):
        assert capability.advertises("--structured-output", mode)
    assert capability.structured_output_for("openai") == (
        "json_schema", "json_object", "tool_call")
    assert capability.structured_output_for("anthropic") == ("json_schema",)
    assert capability.proxy_num_retries
    # A failed request's kind and status reach the result line (nare #314).
    assert capability.provider_failure
    # The release lists its capacity options. No session is sent one unless the review's
    # configuration asks for a capacity mode.
    for switch in ("--capacity-queue", "--capacity-adaptive"):
        flag = capability.flag(switch)
        assert flag is not None and not flag.takes_value
    for option in ("--capacity-wait-seconds", "--capacity-refusals", "--capacity-ceiling",
                   "--capacity-floor", "--capacity-quiet-seconds", "--capacity-shared-dir"):
        flag = capability.flag(option)
        assert flag is not None and flag.takes_value and flag.choices is None
    # Both modes are offered: the queue, and the queue with a shared in-flight limit.
    assert capability.capacity == ("fixed", "adaptive")
    # The final answer turn before the budget, and cache reads at a weight.
    for option in ("--budget-wrapup", "--budget-cache-read-weight"):
        flag = capability.flag(option)
        assert flag is not None and flag.takes_value and flag.choices is None


def test_installed_wrapup_default_matches_the_share_scrutare_sends(tmp_path, installed):
    # Scrutare sends its own share on every session, so a release that moves nare's
    # default changes no review; this names the drift so a pin bump decides whether to follow.
    from scrutare.config import BUDGET_WRAPUP

    console, _ = installed
    result = subprocess.run([str(console), "contract"], capture_output=True, text=True,
                            check=True, cwd=tmp_path, env={"PATH": os.environ["PATH"]})
    contract = json.loads(result.stdout)
    entry = contract["budget_wrapup"]
    assert (entry["flag"], entry["default"], entry["off"]) == (
        "--budget-wrapup", BUDGET_WRAPUP, "off")
    assert (entry["status"], entry["stop_reason"]) == ("done", "budget_wrapup")
    # Scrutare leaves the cache-read weight at nare's default: every token counts in full.
    assert contract["budget_cache_read_weight"]["default"] == 1.0


def test_installed_compaction_defaults_match_the_values_scrutare_pins(tmp_path, installed):
    # nare 2026.11.101 advertises its built-in compaction defaults. Scrutare sends its own
    # values on every contract 3 session, so a release that moves a default changes no
    # review; this names the drift so a pin bump has to decide whether to follow it.
    console, _ = installed
    result = subprocess.run([str(console), "contract"], capture_output=True, text=True,
                            check=True, cwd=tmp_path, env={"PATH": os.environ["PATH"]})
    entry = json.loads(result.stdout)["compaction"]
    assert entry["default"] == {"mode": "elide", "trigger": 0.8, "target": 0.6}
    assert entry["flags"] == {"mode": "--compaction", "trigger": "--compaction-trigger",
                              "target": "--compaction-target"}


def test_installed_default_session_sends_no_capacity_option(capture, tmp_path, installed):
    outcome, ledger, _ = single(capture, tmp_path, installed, {"replies": [text()]})
    assert outcome.status == "complete" and ledger.accounting_complete
    argv = load(outcome.artifact_directory / "invocation.json")["argv"]
    assert not any(item.startswith("--capacity") for item in argv)
    # nare reports the queue as unused: no refusals, no wait, no adaptive limit.
    terminal = json.loads((outcome.artifact_directory / "stdout.jsonl").read_text()
                          .splitlines()[-1])
    assert (terminal["capacity_refusals"], terminal["capacity_wait_seconds"],
            terminal["capacity_limit"], terminal["capacity_slot_wait_seconds"]) == (
        0, 0.0, None, 0.0)
    saved = load(outcome.artifact_directory / "session.json")
    assert (saved["capacity_refusals"], saved["capacity_limit"]) == (0, None)
    assert outcome.capacity is None
    assert "capacity" not in load(outcome.artifact_directory / "result.json")


def test_installed_session_accepts_the_explicit_recovery_and_compaction_values(
        capture, tmp_path, installed):
    outcome, ledger, _ = single(capture, tmp_path, installed, {"replies": [text()]})
    assert outcome.status == "complete" and ledger.accounting_complete
    argv = load(outcome.artifact_directory / "invocation.json")["argv"]
    for flag, value in (("--max-cutoffs", "0"), ("--request-retries", "0"),
                        ("--max-corrections", "1"), ("--compaction", "elide"),
                        ("--compaction-trigger", "0.8"), ("--compaction-target", "0.6")):
        assert argv.count(flag) == 1 and argv[argv.index(flag) + 1] == value
    # The console received exactly the recorded arguments.
    assert observations(outcome)["arguments"] == argv[1:]


def test_installed_default_session_sends_the_default_final_answer_turn(
        capture, tmp_path, installed):
    outcome, _, _ = single(capture, tmp_path, installed, {"replies": [text()]},
                           limit=100000, wrapup=None)
    assert outcome.status == "complete"
    argv = load(outcome.artifact_directory / "invocation.json")["argv"]
    assert argv.count("--budget-wrapup") == 1
    assert argv[argv.index("--budget-wrapup") + 1] == "0.85"
    assert "--budget-cache-read-weight" not in argv
    assert observations(outcome)["arguments"] == argv[1:]


def exact_review(capture, tmp_path, installed):
    # A 200-token budget: no final answer turn, so the three requests compared are the same.
    document = configure(capture, personas=["senior-dev"], review=200, per=200,
                         wrapup=False).to_dict()
    document["personas"] = [{"name": "exact", "system_prompt": SYSTEM}]
    document["models"]["default"] = {
        "provider": "openai", "model": "offline-model",
        "base_url": "https://offline.invalid/v1"}
    config = parse_config(json.dumps(document))
    (capture / "config.yaml").write_text(json.dumps(document))
    (capture / "config.json").write_text(json.dumps(config.to_dict()))
    tmp_path.mkdir(exist_ok=True)
    runtime = offline_runtime(tmp_path, installed, default=http_scenario())
    specification = tmp_path / "offline-spec.json"
    spec = load(specification)
    spec["environment"] = {"OPENAI_API_KEY": "offline-test-key"}
    specification.write_text(json.dumps(spec))
    result = asyncio.run(run_review(capture, config, runtime=runtime))
    assert result.status == "complete"
    outcome = result.initial.outcomes[0]
    assert load(capture / "fanout.json")["personas"][0]["system_prompt"] == SYSTEM
    payloads = [call["payload"] for call in observations(outcome, http_sse=True)["calls"]]
    replayed = replay_run(capture)
    assert replayed.saved_identical and replayed.issues == () and replayed.exit_code == 0
    return outcome.artifact_directory, payloads


def test_installed_file_inputs_send_the_request_argv_sent(
        capture, tmp_path, installed, monkeypatch):
    # Two identical captures: one reviewed through the files, one through argv.
    second = tmp_path / "argv-route" / capture.name
    shutil.copytree(capture, second)
    attempt, by_file = exact_review(capture, tmp_path, installed)
    argv = load(attempt / "invocation.json")["argv"]
    assert argv[2:4] == ["--prompt-file", str(attempt / "task-prompt.txt")]
    assert argv[argv.index("--system-file") + 1] == str(attempt / "system-prompt.txt")
    assert (attempt / "system-prompt.txt").read_bytes() == SYSTEM.encode("utf-8")
    assert not any(SYSTEM in item for item in argv)
    task = (attempt / "task-prompt.txt").read_bytes().decode("utf-8")
    assert task.startswith("Review the captured changes") and task not in argv

    # The same console, inspected as a runtime from before the file flags existed.
    inspect = fanout.inspect_nare_runtime

    async def without_file_flags(runtime):
        found = await inspect(runtime)
        return replace(found, flags=tuple(
            flag for flag in found.flags
            if flag.name not in ("--system-file", "--prompt-file")))

    monkeypatch.setattr(fanout, "inspect_nare_runtime", without_file_flags)
    attempt, by_argv = exact_review(second, second.parent, installed)
    argv = load(attempt / "invocation.json")["argv"]
    assert argv[2] == task and "--system=" + SYSTEM in argv
    assert "--prompt-file" not in argv and not (attempt / "task-prompt.txt").exists()

    # Every request the real transport built is the same, byte for byte, on both routes.
    assert len(by_file) == 3 and by_file == by_argv
    assert json.dumps(by_file, sort_keys=True) == json.dumps(by_argv, sort_keys=True)
    for body in by_file:
        assert body["messages"][0] == {"role": "system", "content": SYSTEM}
        assert body["messages"][1]["role"] == "user"
        assert body["messages"][1]["content"].startswith(task)
