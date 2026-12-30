"""Run an installed console script with a factory or HTTP boundary fixture.

This helper runs under nare's own interpreter, never the project's interpreter.
All CLI, loop, tool, schema, usage, event and persistence behavior remains real.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import runpy
import sys
import time
from dataclasses import asdict
from pathlib import Path

console, specification, *arguments = sys.argv[1:]
spec = json.loads(Path(specification).read_bytes())
# No ambient provider credentials enter the real CLI, even on developer machines.
environment = {
    name: value
    for name, value in os.environ.items()
    if name in ("PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "TZ")
    or name.startswith("NARE_")
}
os.environ.clear()
os.environ.update(environment)
os.environ.update(spec.get("environment", {}))
sys.dont_write_bytecode = True


def option(name, default=None):
    for index, value in enumerate(arguments):
        if value == name:
            return arguments[index + 1]
        if value.startswith(name + "="):
            return value[len(name) + 1 :]
    return default


def recorded_prompt(argv):
    """The task of one `run` argument list: its positional text, or its --prompt-file."""
    if len(argv) > 2 and argv[1] == "--prompt-file":
        return Path(argv[2]).read_bytes().decode("utf-8")
    return argv[1] if len(argv) > 1 and argv[0] == "run" else None


def system_prompt():
    """The system prompt this run was given, as text or through --system-file."""
    path = option("--system-file")
    return option("--system") if path is None else Path(path).read_bytes().decode("utf-8")


session_path = option("--session") or option("--resume")
artifact = Path(session_path).parent.resolve() if session_path else None
# Adaptive capacity shares route state with the run's other sessions in this one directory.
shared = option("--capacity-shared-dir")
shared = Path(shared).resolve() if shared else None
observations = {
    "pid": os.getpid(),
    "python": sys.version,
    "factory_calls": [],
    "calls": [],
    "guard_violations": [],
    "writes": [],
    "version": None,
    "credential_names": [n for n in os.environ if "KEY" in n or "TOKEN" in n],
    "nare_controls": {n: v for n, v in os.environ.items() if n.startswith("NARE_")},
    "arguments": arguments,
    "check_commands": 0,
}
# The one secondary process a run may start: the --check-command argv it was given, exactly.
check_command = option("--check-command")
check_command = json.loads(check_command) if check_command else None


def audit(event, args):
    if (event == "subprocess.Popen" and check_command is not None
            and os.fsdecode(args[0]) == check_command[0]
            and isinstance(args[1], (list, tuple)) and list(args[1]) == check_command):
        observations["check_commands"] += 1
        return
    if event in {
        "socket.connect",
        "socket.connect_ex",
        "socket.getaddrinfo",
        "socket.bind",
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.fork",
    }:
        observations["guard_violations"].append(event)
        raise AssertionError("Forbidden network or secondary process: " + event)
    targets = []
    if event == "open":
        path, mode, flags = args
        if isinstance(path, (str, bytes)) and flags & (
            os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
        ):
            targets = [path]
    elif event in {
        "os.rename",
        "os.remove",
        "os.mkdir",
        "os.rmdir",
        "os.chmod",
        "os.link",
        "os.symlink",
    }:
        targets = args[:2] if event in {"os.rename", "os.link", "os.symlink"} else args[:1]
    for target in targets:
        if isinstance(target, (str, bytes)):
            path = Path(os.fsdecode(target)).resolve()
            if artifact is None or not (path.is_relative_to(artifact) or (
                    shared is not None and path.is_relative_to(shared))):
                observations["guard_violations"].append(event)
                raise AssertionError("Mutation outside this invocation's artifacts: " + event)
            observations["writes"].append(str(path))


sys.addaudithook(audit)

nare_cli = importlib.import_module("nare.cli")
Usage = importlib.import_module("nare.session").Usage
Reply = importlib.import_module("nare.transport").Reply
ToolCall = importlib.import_module("nare.transport").ToolCall

observations["version"] = nare_cli.__version__

# Contract discovery now probes the host OS sandbox with a subprocess. Review
# sessions offer only read; inventory of an unused shell tool is outside this
# offline proof. Keep the process/network audit strict and report no sandbox.
if arguments == ["contract"]:
    sandbox = importlib.import_module("nare.sandbox")
    sandbox.availability = lambda: sandbox.Availability(None, "offline read-only proof")


class FakeProvider:
    """A deterministic transport implemented at the vendor factory seam only."""

    # The marker nare's openai rail declares. The real loop decides whether a scripted
    # refusal is queued; without --capacity-queue it never asks for the markers.
    capacity_markers = ("max_parallel_requests",)

    def __init__(self, scenario):
        self.scenario = scenario
        replies = scenario.get("replies", [])
        if scenario.get("alternate_replies_path_contains", "\0") in str(artifact):
            replies = scenario["alternate_replies"]
        self.replies = list(replies)
        # A scenario declares a backend that can constrain an answer turn to a schema.
        self.supports_structured_output = scenario.get("structured_output", False) is True

    async def context_window(self):
        return None

    async def turn(self, messages, tools, *, response_schema=None, tool_choice=None):
        # nare sends tool_choice "none" on its final answer turn before a budget.
        observations["calls"].append(
            {"messages": [asdict(m) for m in messages], "tools": tools, "start": time.monotonic(),
             **({"response_schema": response_schema} if response_schema is not None else {}),
             **({"tool_choice": tool_choice} if tool_choice is not None else {})}
        )
        if len(observations["calls"]) == 1:
            (artifact / "transport-ready.json").write_text(json.dumps({"pid": os.getpid()}))
            participants = self.scenario.get("barrier_participants", 0)
            deadline = time.monotonic() + 10
            while (
                participants
                and len(list(artifact.parent.parent.glob("*/attempt-0001/transport-ready.json")))
                < participants
            ):
                if time.monotonic() >= deadline:
                    raise AssertionError("Concurrent transport barrier timed out")
                await asyncio.sleep(0.01)
        await asyncio.sleep(self.scenario.get("delay_seconds", 0))
        # A path-scoped error lets a fresh evaluator attempt directory succeed.
        if (self.scenario.get("error")
                and len(observations["calls"]) > self.scenario.get("error_after_turns", 0)
                and self.scenario.get(
                "error_unless_path_contains", "\0") not in str(artifact)):
            raise RuntimeError(self.scenario["error"])
        if not self.replies:
            raise AssertionError("Offline transport exhausted scripted replies")
        reply = self.replies.pop(0)
        # Generated replies keep any scripted usage, so a test can exceed a real budget.
        usage = reply.get("usage", {"input": 10, "output": 5})
        if reply.get("assess_candidates"):
            prompt = recorded_prompt(arguments)
            if option("--resume"):
                prompt = recorded_prompt(
                    json.loads((artifact / "invocation.json").read_bytes())["argv"][1:])
            pool, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])
            status = reply["assess_candidates"]
            rows = []
            for candidate in pool["candidates"]:
                citations = [{key: value for key, value in citation.items()
                              if key not in ("validation", "validation_reason")}
                             for citation in candidate["evidence"]["citations"]]
                rows.append({"candidate_id": candidate["candidate_id"], "status": status,
                             "reason": "Independent captured code assessment.",
                             "supporting_citations": citations if status != "refuted" else [],
                             "counter_citations": citations if status == "refuted" else []})
            if reply.get("extra_assessment"):
                rows.append(dict(rows[0], candidate_id="never-given-fifth-id"))
            reply = {"content": [{"type": "text", "text": json.dumps({"assessments": rows})}]}
        if reply.get("propose_candidates"):
            prompt = recorded_prompt(arguments)
            pool, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])
            output = {"proposals": [{"candidate_id": candidate["candidate_id"],
                "action": reply["propose_candidates"], "reason": "Captured evidence position.",
                "citations": [{key: value for key, value in citation.items()
                               if key not in ("validation", "validation_reason")}
                              for citation in candidate["evidence"]["citations"]]}
                for candidate in pool["candidates"]]}
            reply = {"content": [{"type": "text", "text": json.dumps(output)}]}
        if reply.get("discuss_candidates"):
            prompt = recorded_prompt(arguments)
            pool, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])
            action = reply["discuss_candidates"]
            rows = []
            for candidate in pool["candidates"]:
                citations = [{key: value for key, value in citation.items()
                              if key not in ("validation", "validation_reason")}
                             for citation in candidate["evidence"]["citations"]]
                rows.append({"candidate_id": candidate["candidate_id"], "action": action,
                             "reason": "Perspective cites captured code; no truth claim.",
                             "citations": citations})
            reply = {"content": [{"type": "text", "text": json.dumps({"proposals": rows})}]}
        if reply.get("select_pool"):
            prompt = recorded_prompt(arguments)
            pool, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])
            output = {"findings": [{"candidate_id": f["candidate_id"], "category": f["category"]}
                                   for f in pool["verified_pool"]]}
            if prompt.startswith("Arbitrate"):
                output["converged"] = True
            reply = {"content": [{"type": "text", "text": json.dumps(output)}]}
        if reply.get("error"):
            raise RuntimeError(reply["error"])
        if reply.get("transient"):
            # One failed attempt at this request, with the status a provider would return.
            # The real loop decides whether it is resent; the next reply answers a resend.
            failure = RuntimeError("offline transient provider failure")
            failure.status_code = reply["transient"]
            raise failure
        if reply.get("capacity") is not None:
            # One request the provider refuses for capacity before dispatching it, with the
            # Retry-After it names. The next reply answers the request sent again.
            failure = RuntimeError("offline capacity refusal: max_parallel_requests")
            failure.status_code = 429
            failure.retry_after = str(reply["capacity"])
            raise failure
        observations["calls"][-1]["end"] = time.monotonic()
        return Reply(
            content=reply["content"],
            tool_calls=[ToolCall(**call) for call in reply.get("tool_calls", [])],
            usage=Usage(**usage),
            stop_reason=reply.get("stop_reason", "end_turn"),
            # Dollars a backend reported for this reply, when the scenario scripts any.
            cost=reply.get("cost"),
        )


def make_transport(provider, **kwargs):
    observations["factory_calls"].append({"provider": provider, **kwargs})
    invocation_path = artifact / "invocation.json" if artifact is not None else None
    invocation = (json.loads(invocation_path.read_bytes())
                  if invocation_path is not None and invocation_path.is_file() else {})
    selection = {
        "purpose": invocation.get("purpose", "review"),
        "attempt": artifact.name if artifact is not None else None,
        "prompt": recorded_prompt(arguments),
    }
    observations["selection"] = selection
    system = system_prompt()
    scenario = spec.get("systems", {}).get(system, spec.get("default", {}))
    for candidate in spec.get("scenarios", []):
        if (candidate["purpose"] == selection["purpose"]
                and candidate["attempt"] == selection["attempt"]
                and (selection["prompt"] or "").startswith(candidate["prompt_prefix"])
                and candidate.get("system", system) == system):
            scenario = candidate["scenario"]
            break
    return FakeProvider(scenario)


if spec.get("default", {}).get("http_sse") is not None:
    # Retain the real CLI factory and OpenAITransport; replace only HTTP I/O.
    httpx = importlib.import_module("httpx2")
    scenario = spec["default"]["http_sse"]
    turns = iter(scenario["resume_turns"] if option("--resume") and "resume_turns" in scenario
                 else scenario["turns"])
    original_client = httpx.AsyncClient

    class SSEBytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            turn = self.turn
            if "delay_seconds" in turn:
                await asyncio.sleep(turn["delay_seconds"])
            for frame in turn["frames"]:
                data = ("data: " + (frame if isinstance(frame, str) else json.dumps(frame))
                        + "\n\n").encode()
                # Split even SSE delimiters and JSON across network reads.
                for offset in range(0, len(data), 7):
                    yield data[offset:offset + 7]
            if turn.get("interrupt"):
                raise httpx.ReadError("offline interrupted SSE")

        def __init__(self, turn):
            self.turn = turn

    async def http_boundary(request):
        if request.method == "GET" and request.url.path == "/v1/model/info":
            return httpx.Response(200, json={"data": [{"model_name": option("--model"),
                "model_info": {"max_input_tokens": 100000,
                               **scenario.get("model_info", {})}}]})
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        observations["calls"].append({"payload": payload})
        if payload.get("stream") is not True:
            return httpx.Response(400, json={"error": "offline endpoint requires SSE"})
        assert payload.get("stream_options") == {"include_usage": True}
        turn = next(turns)
        if turn.get("status") is not None:
            # One attempt the endpoint refuses with an HTTP status, before any reply. A turn
            # may script the refusal's own body and headers (a capacity marker, Retry-After).
            observations["calls"][-1]["status"] = turn["status"]
            return httpx.Response(turn["status"], headers=turn.get("headers"),
                                  json=turn.get("body", {"error": "offline status"}))
        # A turn may add response headers, as a proxy that identifies itself does.
        return httpx.Response(200, headers={"content-type": "text/event-stream",
                                            **turn.get("headers", {})},
                              stream=SSEBytes(turn))

    def http_client(*args, **kwargs):
        return original_client(*args, **kwargs, transport=httpx.MockTransport(http_boundary))

    httpx.AsyncClient = http_client
elif spec.get("default", {}).get("http_anthropic") is not None:
    # Retain the real CLI factory and AnthropicTransport; replace only the SDK's HTTP client.
    httpx = importlib.import_module("httpx2")
    anthropic_transport = importlib.import_module("nare.transport.anthropic")
    turns = iter(spec["default"]["http_anthropic"]["turns"])

    async def anthropic_boundary(request):
        assert request.method == "POST" and request.url.path == "/v1/messages"
        payload = json.loads(request.content)
        observations["calls"].append({"payload": payload})
        turn = next(turns)
        if turn.get("status") is not None:
            return httpx.Response(turn["status"], json={
                "type": "error", "error": {"type": "overloaded_error", "message": "offline"}})
        return httpx.Response(200, json={
            "id": f"msg_{len(observations['calls'])}", "type": "message", "role": "assistant",
            "model": payload["model"], "stop_sequence": None, **turn["message"]})

    build_client = anthropic_transport.AnthropicTransport._build_client

    def offline_client(self, *, api_key, base_url, http_client, timeout):
        return build_client(
            self, api_key=api_key, base_url=base_url, timeout=timeout,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(anthropic_boundary)))

    anthropic_transport.AnthropicTransport._build_client = offline_client
else:
    nare_cli.make_transport = make_transport
sys.argv = [console, *arguments]
try:
    runpy.run_path(console, run_name="__main__")
finally:
    if artifact is not None:
        name = spec.get("observation_name", "offline-observations.json")
        if option("--resume") is not None and option("--session") not in (None, option("--resume")):
            # A resumed session written elsewhere (a correction turn) keeps both records.
            name = name.replace(".json", ".resume.json")
        (artifact / name).write_text(json.dumps(observations, indent=2) + "\n")
