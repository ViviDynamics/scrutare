"""End discovery after a read, then request one tool-free, partial answer."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path

from scrutare.config import ReviewConfig
from scrutare.engine.session_output import (
    DecodedSession,
    SessionProtocolError,
    _decode_evidence,
    _DecodedEvidence,
    citation_check_record,
    decode_session,
)
from scrutare.findings.citation_check import cited_read_map
from scrutare.findings.trace_correction import match_trace_lines

SOFT_DEADLINE = "soft_deadline"
TRACE_TIMEOUT = "trace_correction_timeout"
RETAINED_DEADLINES = (SOFT_DEADLINE, TRACE_TIMEOUT)
FINAL_PROMPT = (
    "Time to finish the review. Tools are disabled. Return your final findings now as JSON "
    "matching the original schema. Use only evidence already read. Keep original repository "
    "paths, exact source lines and one-based citations. Omit unsupported claims. If you have "
    "no supported finding return {\"findings\":[]}. Coverage will be marked incomplete."
)


@dataclass
class ReadDeadline:
    seconds: float | None
    started: float
    turn_limit: int | None = None
    turns: int = 0
    elapsed: float | None = None
    trigger: str | None = None
    enforce_seconds: bool = False
    _timer: asyncio.TimerHandle | None = field(default=None, init=False, repr=False)

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def observe(self, line: bytes, process: asyncio.subprocess.Process,
                credit: Callable[[], float] | None) -> None:
        if self.elapsed is not None or (b'"tool_use"' not in line
                                        and (self._timer is None or b'"result"' not in line)):
            return
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "result":
            self.cancel()
            return
        if event.get("type") != "tool_use" or event.get("text") != "read":
            return
        # Only a read gives us a resumable checkpoint. A direct answer can finish.
        elapsed = asyncio.get_running_loop().time() - self.started - (credit() if credit else 0)
        if self.seconds is not None and elapsed >= self.seconds:
            self._interrupt(process, elapsed, "seconds")
        elif self.turn_limit is not None and self.turns >= self.turn_limit:
            self._interrupt(process, elapsed, "turns")
        elif self.enforce_seconds and self.seconds is not None and self._timer is None:
            self._check_clock(process, credit)

    def _check_clock(self, process: asyncio.subprocess.Process,
                     credit: Callable[[], float] | None) -> None:
        # The provider can stay silent until the hard timeout. Recheck any capacity
        # wait credited since the first read, even when no more events arrive.
        assert self.seconds is not None
        loop = asyncio.get_running_loop()
        elapsed = loop.time() - self.started - (credit() if credit else 0)
        if elapsed < self.seconds:
            self._timer = loop.call_later(self.seconds - elapsed, self._check_clock,
                                          process, credit)
        else:
            self._interrupt(process, elapsed, "seconds")

    def _interrupt(self, process: asyncio.subprocess.Process, elapsed: float, trigger: str) -> None:
        self.cancel()
        if process.returncode is not None:
            return
        try:
            process.terminate()  # Nare checkpoints on SIGTERM.
        except ProcessLookupError:
            return
        self.elapsed = elapsed
        self.trigger = trigger


def final_argv(original: list[str], directory: Path) -> list[str]:
    """Keep the same provider, model, schema, budget, checker and system prompt."""
    argv = original.copy()
    if argv[2] == "--prompt-file":
        argv[3] = str(directory / "deadline.prompt.txt")
    else:
        argv[2] = FINAL_PROMPT
    for flag, value in (("--max-turns", "1"), ("--tools", "none"),
                        ("--max-corrections", "1"), ("--budget-wrapup", "off"),
                        ("--session", str(directory / "deadline-session.json"))):
        if flag in argv:
            argv[argv.index(flag) + 1] = value
    # Nare requires the read tool for these flags. Enforce the original read set
    # below, using the checkpoint's successful, digest-bound read records.
    for flag in ("--require-cited-reads", "--cited-read-map"):
        if flag in argv:
            i = argv.index(flag)
            del argv[i:i + 2]
    return [*argv, "--resume", str(directory / "session.json")]


def checkpoint(stdout: bytes, saved: bytes | None, *, root: Path, limit: int,
               version: str, contract: int, turn_limit: int | None = None) -> _DecodedEvidence:
    first = _decode_evidence(stdout, saved, exit_code=1, expected_limit=limit,
                             expected_root=root)
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    if (saved is None or first.status != "error" or first.stop_reason != "interrupted"
            or first.nare_version != version or first.contract != contract
            or first.turns is None or first.turns < 1 or first.usage.total >= limit
            or not any(e.get("type") == "tool_use" and e.get("text") == "read" for e in events)
            or not any(e.get("type") == "error" and isinstance(e["detail"].get("stop"), dict)
                       and e["detail"]["stop"].get("signal") == "SIGTERM" for e in events)):
        raise SessionProtocolError("soft deadline: invalid checkpoint")
    if turn_limit is not None:
        # A batch can contain many reads, but only one completed response.
        # Check the order too. A later cost record cannot justify an earlier stop.
        turns = 0
        reached = False
        for event in events:
            if event["type"] == "cost":
                turns += 1
            if (turns >= turn_limit and event["type"] == "tool_use"
                    and event.get("text") == "read"):
                reached = True
        if not reached or turns != first.turns:
            raise SessionProtocolError("soft deadline: no read at the turn limit")
    if "reads" in events[-1]:
        evidence = json.loads(saved).get("evidence")
        if not isinstance(evidence, list) or not all(isinstance(e, dict) for e in evidence):
            raise SessionProtocolError("soft deadline: missing read evidence")
        latest = {e.get("path"): {k: e.get(k) for k in ("path", "sha256", "size")}
                  for e in evidence if e.get("tool") == "read"}
        if events[-1]["reads"] != list(latest.values()):
            raise SessionProtocolError("soft deadline: read evidence disagrees")
    return first


def final_answer(stdout: bytes, saved: bytes | None, *, first: _DecodedEvidence,
                 original: bytes, config: ReviewConfig, persona: str, namespace: str,
                 root: Path, recorded_root: Path, exit_code: int) -> DecodedSession:
    """Use the same answer parser and capture checks live and on replay."""
    result = decode_session(
        stdout, saved, persona=persona, exit_code=exit_code, expected_limit=first.budget_limit,
        expected_root=root, evidence_version=2 if config.findings.evidence == "v2" else 1,
        candidate_namespace=namespace, discard_cut_off=True, baseline=first,
        recorded_root=recorded_root)
    if (result.status != "done" or result.stop_reason != "end_turn"
            or not result.output_available or first.turns is None
            or result.turns != first.turns + 1
            or any(json.loads(line).get("type") == "tool_use"
                   for line in stdout.splitlines() if line.strip())):
        raise SessionProtocolError("soft deadline: no usable final answer")
    if config.findings.citation_check == "session":
        if citation_check_record(stdout)["outcome"] != "passed":
            raise SessionProtocolError("soft deadline: citation check failed")
    if config.findings.cited_reads:
        sources = cited_read_map(root)
        reads = json.loads(original.rstrip().splitlines()[-1]).get("reads")
        if not isinstance(reads, list):
            raise SessionProtocolError("soft deadline: missing cited reads")
        captured = {row["path"]: row["sha256"] for row in reads}
        for finding in result.findings:
            if finding.evidence is None:
                raise SessionProtocolError("soft deadline: evidence missing")
            for ref in finding.evidence.citations:
                if not any(name in captured and sha256((root / name).read_bytes()).hexdigest()
                           == captured[name] for name in sources.get(ref.path, [])):
                    raise SessionProtocolError("soft deadline: cited file was not read")
    if config.findings.match_trace_lines:
        result = replace(result, findings=match_trace_lines(
            result.findings, config.verdict, root,
            match_deleted_lines=config.findings.match_deleted_lines,
            match_deleted_blocks=config.findings.match_deleted_blocks,
            match_off_patch_lines=config.findings.match_off_patch_lines))
    return result
