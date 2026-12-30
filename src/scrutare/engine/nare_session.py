"""External nare runtime inspection and one admitted session lifecycle."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict, TypeVar
from urllib.parse import urlsplit

from scrutare import __version__
from scrutare.config import (
    EFFORT_LEVELS,
    OPENAI_STRUCTURED_OUTPUT_MODES,
    REQUEST_RETRY_SECONDS,
    STRUCTURED_OUTPUT_MODES,
    CapacitySettings,
    ConfigError,
    FindingSettings,
    ModelRail,
    ModelSettings,
    ReviewConfig,
)
from scrutare.engine.assessment_inputs import AssessmentInput
from scrutare.engine.budgets import BudgetLease, ReviewBudgetLedger
from scrutare.engine.deadline import (
    FINAL_PROMPT,
    SOFT_DEADLINE,
    TRACE_TIMEOUT,
    ReadDeadline,
    checkpoint,
    final_answer,
    final_argv,
)
from scrutare.engine.debate_inputs import DebateInput
from scrutare.engine.persona_inputs import PersonaReanchorInput, PersonaReviewInput
from scrutare.engine.reanchor import reanchor_schema
from scrutare.engine.review_inputs import ReviewInputError, validate_prepared_inputs
from scrutare.engine.session_artifacts import SessionArtifactError, write_owned_json
from scrutare.engine.session_models import (
    CapacityUsage,
    NareCapability,
    NareFlag,
    NareRuntime,
    ReanchorOutcome,
    SessionCost,
    SessionOutcome,
    SessionStatus,
    TokenUsage,
)
from scrutare.engine.session_output import (
    CitationCorrectionOffered,
    DecodedReanchorSession,
    DecodedSession,
    ProtocolCorrectionOffered,
    SessionProtocolError,
    TraceCorrectionOffered,
    capacity_events,
    citation_check_record,
    constrained_turns,
    decode_citation_correction,
    decode_live_event,
    decode_reanchor_session,
    decode_session,
    findings_schema,
    interrupted_trace,
    request_timing_events,
    require_sent_effort,
    retry_events,
)
from scrutare.engine.timing import TIMING_FILE, SessionTiming, TimingError
from scrutare.findings.citation_correction import (
    citation_correction_enabled,
    citation_correction_prompt,
    citation_correction_schema,
)
from scrutare.findings.evidence import CitationValidationError, evidence_version
from scrutare.findings.models import FindingError
from scrutare.findings.models import artifact_data as asdict


class SessionRuntimeError(ValueError):
    """Safe external runtime inspection diagnostics, without process output."""


def _executable(runtime: NareRuntime) -> Path:
    if not isinstance(runtime, NareRuntime):
        raise SessionRuntimeError("runtime: expected validated operational limits")
    found = shutil.which(str(runtime.executable))
    if found is None:
        raise SessionRuntimeError("executable: cannot locate an executable nare runtime")
    return Path(found).absolute()


def _version(value: str) -> None:
    if re.fullmatch(r"[0-9]{4}\.[0-9]{1,2}\.[0-9]+", value) is None:
        raise SessionRuntimeError("version: unrecognized nare release")
    if tuple(map(int, value.split("."))) < (2026, 10, 0):
        raise SessionRuntimeError("version: nare release must be at least 2026.10.0")


def _environment(home: Path, temporary: Path, provider: str | None = None) -> dict[str, str]:
    # An allowlist also removes PYTHONPATH, proxy settings, GitHub auth and every NARE_* control.
    environment = {name: os.environ[name] for name in
                   ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
                   if name in os.environ}
    credential = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}.get(provider or "")
    if credential is not None and credential in os.environ:
        environment[credential] = os.environ[credential]
    environment.update(HOME=str(home), TMPDIR=str(temporary), TMP=str(temporary),
                       TEMP=str(temporary))
    return environment


async def _terminate(process: asyncio.subprocess.Process) -> None:
    # Signal the whole owned group, including descendants holding either capture pipe open.
    for action in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, action)
        except ProcessLookupError:
            pass
        if action == signal.SIGTERM:
            await asyncio.sleep(0.2)
    await process.wait()


_T = TypeVar("_T")


async def _finish(task: asyncio.Future[_T]) -> _T:
    """Complete bounded cleanup even if a caller cancels again during its grace period."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            continue


def _contract_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for key, value in pairs:
        if key in document:
            raise SessionRuntimeError("contract: duplicate metadata field")
        document[key] = value
    return document


async def _start_process(
    argv: list[str], environment: dict[str, str], cwd: Path,
) -> tuple[asyncio.subprocess.Process, bool]:
    """Own startup through cancellation, including a raced no-child spawn error."""
    spawning = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=environment, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    ))
    try:
        return await asyncio.shield(spawning), False
    except asyncio.CancelledError:
        try:
            return await _finish(spawning), True
        except OSError:
            raise asyncio.CancelledError from None


async def _cleanup_capture(
    process: asyncio.subprocess.Process, capture: asyncio.Future[_T],
) -> _T:
    """Reap the owned group and finish either capture strategy before settlement."""
    await _finish(asyncio.create_task(_terminate(process)))
    return await _finish(capture)


async def _wait_capture(
    process: asyncio.subprocess.Process, capture: asyncio.Future[_T], timeout: float, *,
    cancelled: bool, credit: Callable[[], float] | None = None,
) -> _T:
    """Preserve capture while applying the common liveness and cancellation policy.

    ``credit`` returns the seconds by which the deadline has moved out so far (capacity
    waits a session reported). It is read again whenever the deadline is reached, so the
    limit ends a process that stays silent past what it was credited. Without one the wait
    is the single bounded wait it always was.
    """
    if cancelled:
        await _cleanup_capture(process, capture)
        raise asyncio.CancelledError
    try:
        if credit is None:
            return await asyncio.wait_for(asyncio.shield(capture), timeout)
        loop = asyncio.get_running_loop()
        started = loop.time()
        while True:
            remaining = started + timeout + credit() - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            try:
                return await asyncio.wait_for(asyncio.shield(capture), remaining)
            except asyncio.TimeoutError:
                # The deadline may have moved while waiting; it is read again above.
                continue
    except (asyncio.TimeoutError, asyncio.CancelledError):
        await _cleanup_capture(process, capture)
        raise


async def _probe(executable: Path, args: tuple[str, ...], root: Path,
                 runtime: NareRuntime) -> bytes:
    process, cancelled = await _start_process(
        [str(executable), *args], _environment(root, root), root,
    )
    capture = asyncio.create_task(process.communicate())
    stdout, _ = await _wait_capture(process, capture, runtime.timeout_seconds, cancelled=cancelled)
    if process.returncode != 0:
        raise SessionRuntimeError("inspection: nare capability command failed")
    return stdout


# nare 2026.10.7 moved to contract 2, which only changes when `ask` blocks. Sessions here
# offer only `read`, so both contracts carry the same evidence; each from its own releases.
_CONTRACT_2_FROM = (2026, 10, 7)
_CONTRACT_3_FROM = (2026, 11, 33)
# nare 2026.11.135 moved to contract 4, which only changes what --allowed-tools does: it
# pre-approves the named tools instead of narrowing the tool set. Scrutare narrows with
# --tools and never passes --allowed-tools, so a contract 4 runtime takes every contract 3
# path (see modern_contract).
_CONTRACT_4_FROM = (2026, 11, 135)
SUPPORTED_CONTRACTS = (1, 2, 3, 4)


def release_contract(version: str) -> int:
    """The contract a nare release speaks, from its CalVer version."""
    release = tuple(map(int, version.split(".")))
    return (4 if release >= _CONTRACT_4_FROM else 3 if release >= _CONTRACT_3_FROM
            else 2 if release >= _CONTRACT_2_FROM else 1)


def modern_contract(contract: object) -> bool:
    """Whether a contract advertises its run flags and native recovery controls (3 onward)."""
    return type(contract) is int and contract in SUPPORTED_CONTRACTS and contract >= 3


def _speaks(version: str, contract: object) -> bool:
    if type(contract) is not int or contract not in SUPPORTED_CONTRACTS:
        return False
    return contract == release_contract(version)


# Options every contract 3 invocation sends, with whether each takes a value. A runtime that
# does not list one cannot be driven within Scrutare's recovery policy, so inspection fails.
_CONTRACT_3_REQUIRED = {
    "--provider": True, "--model": True, "--base-url": True, "--tools": True, "--root": True,
    "--system": True, "--contract": True, "--schema": True, "--budget-tokens": True,
    "--session": True, "--resume": True, "--max-turns": True, "--max-tokens": True,
    "--max-cutoffs": True, "--request-retries": True, "--max-corrections": True,
    "--jsonl": False, "--yes": False,
}
_PROVIDERS = ("anthropic", "openai")


def _flags(contract: dict[str, object]) -> tuple[NareFlag, ...]:
    """Every `nare run` option a contract 3 runtime advertises, or a refused inspection.

    Each contract 3 release lists its options, so a missing or malformed list is a contract
    object Scrutare does not understand, not an older runtime.
    """
    entry = contract.get("flags")
    try:
        if not isinstance(entry, dict):
            raise ValueError
        flags = []
        for name, record in entry.items():
            if not isinstance(record, dict) or type(record.get("takes_value")) is not bool:
                raise ValueError
            choices = record.get("choices")
            if choices is not None and (not isinstance(choices, list) or any(
                    not isinstance(choice, str) for choice in choices)):
                raise ValueError
            flags.append(NareFlag(name, record["takes_value"],
                                  None if choices is None else tuple(choices)))
        advertised = {flag.name: flag.takes_value for flag in flags}
        if any(advertised.get(name) is not takes_value
               for name, takes_value in _CONTRACT_3_REQUIRED.items()):
            raise ValueError
    except (ValueError, TypeError):
        raise SessionRuntimeError("contract: expected advertised run flags") from None
    return tuple(sorted(flags, key=lambda flag: flag.name))


def _structured_output(contract: dict[str, object],
                       flags: tuple[NareFlag, ...] | None = None,
                       ) -> tuple[tuple[str, ...], tuple[str, ...],
                                  tuple[tuple[str, tuple[str, ...]], ...] | None]:
    """The modes nare advertises, the rails it sends them on, and the modes on each rail.

    An unfamiliar entry advertises nothing rather than failing inspection: waves that never
    ask for the constraint must not depend on it, and require_rail_options refuses one that
    does. Contracts 1 and 2 only ever advertised json_schema on the OpenAI rail. A contract 3
    runtime also has to list the flag itself with the mode among its choices. Only a runtime
    whose entry names each provider's modes (provider_modes, nare 2026.11.107) offers the
    openai-only encodings; without it json_schema is offered on every listed provider.
    """
    entry = contract.get("structured_output")
    if (not isinstance(entry, dict) or not isinstance(entry.get("modes"), list)
            or not isinstance(entry.get("providers"), list)
            or entry.get("flag") != "--structured-output"):
        return (), (), None
    listed = entry["providers"]
    if flags is None:
        modes: tuple[str, ...] = ("json_schema",) if "json_schema" in entry["modes"] else ()
        providers: tuple[str, ...] = ("openai",) if "openai" in listed else ()
        return (modes, providers, None) if modes and providers else ((), (), None)
    flag = next((flag for flag in flags if flag.name == "--structured-output"), None)
    if flag is None or not flag.takes_value:
        return (), (), None

    def offered(mode: str) -> bool:
        return mode in entry["modes"] and (flag.choices is None or mode in flag.choices)

    named = entry.get("provider_modes")
    if named is None:
        modes = ("json_schema",) if offered("json_schema") else ()
        providers = tuple(name for name in _PROVIDERS if name in listed)
        return (modes, providers, None) if modes and providers else ((), (), None)
    if (not isinstance(named, dict)
            or any(not isinstance(value, list) for value in named.values())):
        return (), (), None
    by_provider = tuple(
        (name, tuple(mode for mode in STRUCTURED_OUTPUT_MODES
                     if offered(mode) and mode in named.get(name, ())))
        for name in _PROVIDERS if name in listed)
    by_provider = tuple(item for item in by_provider if item[1])
    modes = tuple(mode for mode in STRUCTURED_OUTPUT_MODES
                  if any(mode in offers for _, offers in by_provider))
    if not modes:
        return (), (), None
    return modes, tuple(name for name, _ in by_provider), by_provider


def _proxy_num_retries(contract: dict[str, object],
                       flags: tuple[NareFlag, ...] | None = None) -> bool:
    entry = contract.get("proxy_num_retries")
    if flags is None:
        return entry == {"flag": "--proxy-num-retries", "providers": ["openai"],
                         "request_field": "num_retries", "default": None}
    # Contract 3 entries may gain fields; the flag list says whether the option exists.
    return (isinstance(entry, dict) and entry.get("flag") == "--proxy-num-retries"
            and entry.get("request_field") == "num_retries"
            and isinstance(entry.get("providers"), list) and "openai" in entry["providers"]
            and any(flag.name == "--proxy-num-retries" and flag.takes_value for flag in flags))


# The options each capacity mode sends, with whether each takes a value; the contract
# entry's name for each; and the record and result field Scrutare reconciles.
_CAPACITY_QUEUE = ({"--capacity-queue": False, "--capacity-wait-seconds": True,
                    "--capacity-refusals": True},
                   {"enable": "--capacity-queue", "wait_seconds": "--capacity-wait-seconds",
                    "refusals": "--capacity-refusals"}, "capacity", "capacity_refusals")
_CAPACITY_ADAPTIVE = ({"--capacity-adaptive": False, "--capacity-ceiling": True,
                       "--capacity-floor": True, "--capacity-quiet-seconds": True,
                       "--capacity-shared-dir": True},
                      {"enable": "--capacity-adaptive", "ceiling": "--capacity-ceiling",
                       "floor": "--capacity-floor", "quiet_seconds": "--capacity-quiet-seconds",
                       "shared_dir": "--capacity-shared-dir"},
                      "capacity_limit", "capacity_limit")


def _capacity_modes(contract: dict[str, object],
                    flags: tuple[NareFlag, ...] | None) -> tuple[str, ...]:
    """The capacity modes a contract 3 runtime offers on its openai rail, or none.

    `fixed` is the queue (nare 2026.11.95), `adaptive` the queue with a shared in-flight
    limit (2026.11.96). Each needs its contract entry, naming the options Scrutare sends and
    the record and result field it reconciles, and the flag list carrying each option in the
    shape it is sent. An entry of another shape offers nothing, so only a review that asks
    for a mode depends on it.
    """
    if flags is None:
        return ()
    advertised = {flag.name: flag.takes_value for flag in flags}

    def offered(name: str, shape: tuple[dict[str, bool], dict[str, str], str, str]) -> bool:
        options, named, detail, field = shape
        entry = contract.get(name)
        if not isinstance(entry, dict):
            return False
        listed, providers = entry.get("flags"), entry.get("providers")
        return (isinstance(listed, dict) and isinstance(providers, list)
                and "openai" in providers
                and all(listed.get(key) == flag for key, flag in named.items())
                and entry.get("event_detail") == detail and entry.get("result_field") == field
                and all(advertised.get(flag) is takes_value
                        for flag, takes_value in options.items()))

    if not offered("capacity_queue", _CAPACITY_QUEUE):
        return ()
    return ("fixed", "adaptive") if offered("capacity_adaptive", _CAPACITY_ADAPTIVE) else (
        "fixed",)


def _cache_breakpoints(contract: dict[str, object],
                       flags: tuple[NareFlag, ...] | None) -> tuple[str, ...]:
    """The rails on which a contract 3 runtime marks prompt-cache breakpoints when asked."""
    entry = contract.get("cache_breakpoints")
    if (flags is None or not isinstance(entry, dict)
            or entry.get("flag") != "--cache-breakpoints"
            or not isinstance(entry.get("providers"), list)
            or not any(flag.name == "--cache-breakpoints" and not flag.takes_value
                       for flag in flags)):
        return ()
    return tuple(name for name in _PROVIDERS if name in entry["providers"])


def _check_command(contract: dict[str, object], flags: tuple[NareFlag, ...] | None) -> bool:
    """Whether a contract 3 runtime runs a caller's argv as an answer check, as Scrutare
    drives it: the argv and timeout flags, the answer and reads on stdin, no credentials."""
    entry = contract.get("check_command")
    advertised = {flag.name: flag.takes_value for flag in flags or ()}
    return (flags is not None and isinstance(entry, dict)
            and entry.get("flag") == "--check-command"
            and entry.get("timeout_flag") == "--check-timeout"
            and entry.get("credentials") == "withheld"
            and isinstance(entry.get("stdin"), dict) and set(entry["stdin"]) == {"answer", "reads"}
            and advertised.get("--check-command") is True
            and advertised.get("--check-timeout") is True)


def _cited_read_map(contract: dict[str, object], flags: tuple[NareFlag, ...] | None) -> bool:
    """Whether a contract 3 runtime holds an answer until cited files are read, through a map."""
    entry = contract.get("cited_reads")
    mapped = entry.get("map") if isinstance(entry, dict) else None
    advertised = {flag.name: flag.takes_value for flag in flags or ()}
    return (flags is not None and isinstance(entry, dict) and isinstance(mapped, dict)
            and entry.get("flag") == "--require-cited-reads"
            and mapped.get("flag") == "--cited-read-map"
            and mapped.get("requires") == "--require-cited-reads"
            and advertised.get("--require-cited-reads") is True
            and advertised.get("--cited-read-map") is True)


# The fields Scrutare reads from nare's failure record of a failed model request.
# A session that stopped before it finished but still returned a valid structured answer:
# nare's budget wrap-up turn (a stop reason such as ``budget_wrapup``), or an error stop
# this version does not know. Its findings are used; the review marks it stopped early.
EARLY_STOP = "stopped_early"
# Stops where nare refused or never produced the answer: whatever document it kept is not
# this session's answer, however valid it parses.
_REFUSED_STOPS = frozenset(("schema_violation", "reads_required", "no_answer", "max_tokens",
                            "repetition"))


def _early_stop(stop_reason: str | None) -> bool:
    """A finished answer whose stop reason names a budget wrap-up rather than the end."""
    return stop_reason is not None and stop_reason.startswith("budget_")


_PROVIDER_FAILURE_FIELDS = ("reason", "status", "transient", "constrained", "attempts")


def _provider_failure(contract: dict[str, object], flags: tuple[NareFlag, ...] | None) -> bool:
    """Whether a contract 3 runtime reports a failed request's kind and status on its result."""
    entry = contract.get("provider_failure")
    fields = entry.get("fields") if isinstance(entry, dict) else None
    return (flags is not None and isinstance(entry, dict) and isinstance(fields, list)
            and all(name in fields for name in _PROVIDER_FAILURE_FIELDS)
            and entry.get("result_field") == "failure")


async def inspect_nare_runtime(runtime: NareRuntime) -> NareCapability:
    """Inspect external version and contract without constructing a provider or session."""
    executable = _executable(runtime)
    try:
        with tempfile.TemporaryDirectory(prefix="scrutare-inspect-") as directory:
            # HOME and TMPDIR must match the physical cwd even under a symlinked temp root.
            root = Path(directory).resolve(strict=True)
            version = (await _probe(executable, ("--version",), root, runtime)).decode().strip()
            _version(version)
            contract = json.loads(await _probe(executable, ("contract",), root, runtime),
                                  object_pairs_hook=_contract_pairs)
            if (not isinstance(contract, dict) or not _speaks(version, contract.get("contract"))
                    or contract.get("nare") != version):
                raise SessionRuntimeError(
                    "contract: expected supported contract 1, 2, 3 or 4 and matching release")
            # Contracts 1 and 2 keep their release-number rules, whatever they advertise.
            flags = _flags(contract) if modern_contract(contract["contract"]) else None
            if (_release(version) >= WRAPUP_RELEASE
                    and not any(flag.name == "--budget-wrapup" and flag.takes_value
                                for flag in flags or ())):
                # Every release from 2026.12.1 has the final answer turn on by default, so
                # one that does not list the option could not be told the configured share.
                raise SessionRuntimeError("contract: expected advertised run flags")
            modes, providers, by_provider = _structured_output(contract, flags)
            return NareCapability(
                version, contract["contract"], modes, _proxy_num_retries(contract, flags),
                flags=flags, cache_breakpoints=_cache_breakpoints(contract, flags),
                capacity=_capacity_modes(contract, flags),
                structured_output_provider_modes=by_provider,
                check_command=_check_command(contract, flags),
                cited_read_map=_cited_read_map(contract, flags),
                provider_failure=_provider_failure(contract, flags),
                **({"structured_output_providers": providers} if modes else {}))
    except SessionRuntimeError:
        raise
    except (OSError, ValueError, asyncio.TimeoutError, RecursionError):
        raise SessionRuntimeError(
            "inspection: cannot verify executable version and contract"
        ) from None


def _rail_refusal(rail: ModelRail, capability: NareCapability) -> str | None:
    """What this rail asks for that the inspected runtime cannot send, or None."""
    modern = modern_contract(capability.contract)
    if modern and capability.flags is None:
        return "contract 3 or later options without its advertised run flags"
    if rail.proxy_num_retries is not None and not (
            capability.proxy_num_retries
            and (not modern or capability.advertises("--proxy-num-retries"))):
        return "proxy_num_retries"
    mode = rail.structured_output
    if mode is not None and not (
            mode in capability.structured_output_for(rail.provider)
            and (not modern or capability.advertises("--structured-output", mode))):
        return f"structured output {mode}"
    # The options below exist only as contract 3 flags; older contracts never send them.
    if rail.request_retries is not None and not (
            modern and (rail.request_retries == 0
                        or _takes_value(capability, "--request-retry-seconds"))):
        return "request_retries"
    if rail.cache_breakpoints and not (
            rail.provider in capability.cache_breakpoints
            and (flag := capability.flag("--cache-breakpoints")) is not None
            and not flag.takes_value):
        return "cache_breakpoints"
    if rail.effort is not None and not capability.advertises("--effort", rail.effort):
        return f"effort {rail.effort}"
    # Every contract 3 runtime lists --max-cutoffs, which inspection requires; before it the
    # pinned policy could not be sent, so no correction budget can be either.
    if rail.max_cutoffs is not None and not (modern and _takes_value(capability,
                                                                      "--max-cutoffs")):
        return "max_cutoffs"
    return None


def _require_capacity(capacity: CapacitySettings, capability: NareCapability) -> None:
    """Refuse a configured capacity mode the inspected runtime cannot run as Scrutare runs it.

    The runtime must offer the mode, and must stream: only a streamed turn writes a queue
    record before it waits, which is what the deadline credit reads.
    """
    if capacity.mode == "off":
        return
    refusal = f"capability: nare {capability.version} cannot queue capacity refusals in mode "
    if capacity.mode not in getattr(capability, "capacity", ()):
        raise SessionRuntimeError(
            f"{refusal}{capacity.mode}; use a nare release that advertises it "
            f"({'2026.11.95' if capacity.mode == 'fixed' else '2026.11.96'} or newer)")
    if not _streams(capability):
        raise SessionRuntimeError(f"{refusal}{capacity.mode} without --stream")


def require_rail_options(models: ModelSettings, capability: NareCapability) -> None:
    """Refuse a wave before any session when a rail asks for an option nare cannot send."""
    _require_capacity(models.capacity, capability)
    for rail in (models.default, *(rail for _, rail in models.overrides)):
        refusal = _rail_refusal(rail, capability)
        if refusal is not None:
            raise SessionRuntimeError(
                f"capability: nare {capability.version} cannot send {refusal}; "
                "use a nare release that advertises it")


def require_findings_options(findings: FindingSettings, capability: NareCapability) -> None:
    """Refuse a wave before any session when the in-session citation check cannot be sent."""
    if findings.citation_check != "session":
        return
    refusal = f"capability: nare {capability.version} cannot run "
    if not getattr(capability, "check_command", False):
        raise SessionRuntimeError(
            f"{refusal}the citation check in session; use a nare release that advertises "
            "check_command (2026.11.102 or newer)")
    if findings.cited_reads and not getattr(capability, "cited_read_map", False):
        raise SessionRuntimeError(
            f"{refusal}cited reads through a map; use a nare release that advertises "
            "cited_reads.map (2026.11.103 or newer)")


# The name this check had when structured output was the only gated option.
require_structured_output = require_rail_options


def _rail(rail: ModelRail) -> None:
    if (not isinstance(rail, ModelRail) or rail.provider not in ("anthropic", "openai")
            or not isinstance(rail.model, str) or not rail.model.strip()
            or "\x00" in rail.model):
        raise SessionRuntimeError("rail: expected an explicit provider and nonempty model")
    if rail.structured_output is not None and (
            rail.structured_output not in STRUCTURED_OUTPUT_MODES
            or (rail.structured_output in OPENAI_STRUCTURED_OUTPUT_MODES
                and rail.provider != "openai")):
        raise SessionRuntimeError(
            "rail.structured_output: expected json_schema, or json_object or tool_call on "
            "provider openai")
    if rail.max_output_tokens is not None and (
            type(rail.max_output_tokens) is not int or rail.max_output_tokens <= 0):
        raise SessionRuntimeError("rail.max_output_tokens: expected a positive integer or null")
    if rail.proxy_num_retries is not None and (
            type(rail.proxy_num_retries) is not int or rail.proxy_num_retries < 0
            or rail.provider != "openai"):
        raise SessionRuntimeError(
            "rail.proxy_num_retries: expected a nonnegative integer on openai")
    try:
        # The newer opt-in fields are validated once, where configuration validates them.
        ModelRail.__post_init__(rail)
    except (ConfigError, TypeError):
        raise SessionRuntimeError("rail: invalid opt-in option") from None
    if rail.effort is not None and rail.effort not in EFFORT_LEVELS:
        raise SessionRuntimeError("rail.effort: expected a reasoning effort level")
    if rail.base_url is not None:
        if not isinstance(rail.base_url, str):
            raise SessionRuntimeError("rail.base_url: expected an HTTP(S) URL or null")
        try:
            valid = (isinstance(rail.base_url, str) and not any(
                char.isspace() or char == "\x00" for char in rail.base_url
            ))
            url = urlsplit(rail.base_url)
            valid = valid and url.scheme in ("http", "https") and bool(url.hostname)
            url.port
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise SessionRuntimeError("rail.base_url: expected an HTTP(S) URL or null")


@contextmanager
def _attempt(path: Path, prepared_root: Path, persona: str) -> Iterator[int]:
    """Pin a validated private attempt through no-follow ancestor descriptors."""
    if (not isinstance(path, Path) or not path.is_absolute() or ".." in path.parts
            or path.parent.parent.parent != prepared_root.parent
            or path.parent.parent.name != "sessions" or path.parent.name != persona
            or re.fullmatch(r"attempt-(?!0000)[0-9]{4}", path.name) is None):
        raise SessionArtifactError("artifact_directory: expected the owned private attempt")
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for index, part in enumerate(path.parts[1:]):
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
            if index >= len(path.parts) - 4:
                info = os.fstat(directory)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise SessionArtifactError("artifact_directory: expected owner-only ancestors")
        yield directory
    finally:
        os.close(directory)


def _new_capture(directory: int, name: str) -> BinaryIO:
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
    return os.fdopen(descriptor, "wb", buffering=0)


# Owner-only prompt files in the attempt directory, used where the runtime lists the flags.
SYSTEM_FILE = "system-prompt.txt"
PROMPT_FILE = "task-prompt.txt"


def _takes_value(capability: NareCapability, flag: str) -> bool:
    """Whether the inspected runtime lists this option as one taking a value (contract 3)."""
    advertised = capability.flag(flag)
    return advertised is not None and advertised.takes_value


def _new_text(directory: int, name: str, text: str) -> None:
    """Create an owner-only file holding exactly these UTF-8 bytes, never replacing one."""
    remaining = memoryview(text.encode("utf-8"))
    with _new_capture(directory, name) as stream:
        # The stream is unbuffered, so one write may take only part of the bytes.
        while remaining:
            remaining = remaining[stream.write(remaining):]


def _same_text(directory: int, name: str, text: str) -> bool:
    """Whether the retained private file still holds exactly these UTF-8 bytes."""
    try:
        return _session_document(directory, name) == text.encode("utf-8")
    except OSError:
        return False


def _session_document(directory: int, name: str = "session.json") -> bytes | None:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise SessionArtifactError("session: expected private regular saved evidence")
        return stream.read()


@dataclass
class _Evidence:
    usage: TokenUsage
    stdout: bytes = b""
    corrupt: bool = False
    started: bool = False
    # Resent model requests seen in the stream. A resend reports no usage of its own.
    retries: int = 0
    # Dollars the backend reported for the requests seen so far; None before any cost event.
    cost: SessionCost | None = None
    # Capacity records seen in the stream: queued refusals and the seconds nare announced
    # for them, limit records, and the slot waits nare reported once they had ended. A
    # refused request was never dispatched, so none of this is usage.
    queued: int = 0
    queue_seconds: float = 0.0
    limits: int = 0
    slot_seconds: float = 0.0
    # The resumed correction turn's stream, kept for counters when no result decodes.
    correction_stdout: bytes = b""
    read_deadline: ReadDeadline | None = None

    def event(self, line: bytes, ledger: ReviewBudgetLedger, lease: BudgetLease) -> None:
        if not line.strip():
            return
        try:
            event = decode_live_event(line)
            usage, cost = event.usage, event.cost
            self.retries += event.resent
            if event.queue_wait is not None:
                self.queued += 1
                self.queue_seconds += event.queue_wait
            if event.limit is not None:
                self.limits += 1
                self.slot_seconds += event.slot_wait or 0.0
            if cost is not None:
                self.cost = cost if self.cost is None else self.cost + cost
            if usage is not None:
                if self.read_deadline is not None:
                    self.read_deadline.turns += 1
                cumulative = TokenUsage(*(getattr(self.usage, field) + getattr(usage, field)
                                          for field in
                                          ("input", "output", "cache_read", "cache_write")))
                ledger.observe(lease, cumulative)
                self.usage = cumulative
        except (SessionProtocolError, ValueError):
            self.corrupt = True
            ledger.mark_uncertain(lease)


async def _stdout(stream: asyncio.StreamReader, destination: BinaryIO, evidence: _Evidence,
                  ledger: ReviewBudgetLedger, lease: BudgetLease,
                  process: asyncio.subprocess.Process,
                  credit: Callable[[], float] | None) -> None:
    chunks: list[bytes] = []
    pending = b""
    try:
        while chunk := await stream.read(65536):
            destination.write(chunk)
            chunks.append(chunk)
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                evidence.event(line, ledger, lease)
                if evidence.read_deadline is not None and not evidence.corrupt:
                    evidence.read_deadline.observe(line, process, credit)
        if pending:
            evidence.event(pending, ledger, lease)
    except OSError:
        ledger.mark_uncertain(lease)
        raise
    finally:
        if evidence.read_deadline is not None:
            evidence.read_deadline.cancel()
        evidence.stdout = b"".join(chunks)


async def _stderr(stream: asyncio.StreamReader, destination: BinaryIO,
                  ledger: ReviewBudgetLedger, lease: BudgetLease) -> None:
    try:
        while chunk := await stream.read(65536):
            destination.write(chunk)
    except OSError:
        ledger.mark_uncertain(lease)
        raise


async def _execute(argv: list[str], environment: dict[str, str], cwd: Path,
                   runtime: NareRuntime, stdout: BinaryIO, stderr: BinaryIO,
                   evidence: _Evidence, ledger: ReviewBudgetLedger,
                   lease: BudgetLease, credit: Callable[[], float] | None = None) -> int:
    process, cancelled = await _start_process(argv, environment, cwd)
    evidence.started = True
    assert process.stdout is not None and process.stderr is not None
    drainage = asyncio.gather(_stdout(process.stdout, stdout, evidence, ledger, lease,
                                      process, credit),
                              _stderr(process.stderr, stderr, ledger, lease), process.wait(),
                              return_exceptions=True)
    try:
        results = await _wait_capture(
            process, drainage, runtime.timeout_seconds, cancelled=cancelled, credit=credit,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    except OSError:
        await _cleanup_capture(process, drainage)
        raise
    assert process.returncode is not None
    return process.returncode


class _OutcomeMetadata(TypedDict):
    persona: str
    status: SessionStatus
    reason: str
    output_available: bool
    usage: TokenUsage
    accounting_complete: bool
    allocated_tokens: int
    overshoot_tokens: int
    session_id: str | None
    artifact_directory: Path
    invocation_limit: int
    nare_status: str | None
    stop_reason: str | None
    exit_code: int | None
    cost: SessionCost
    capacity: CapacityUsage | None


def _outcome(lease: BudgetLease, path: Path, evidence: _Evidence, *, status: SessionStatus,
             reason: str, complete: bool, decoded: DecodedSession | DecodedReanchorSession | None,
             exit_code: int | None, purpose: Literal["review", "reanchor"],
             capacity: CapacityUsage | None = None,
             ) -> SessionOutcome | ReanchorOutcome:
    metadata: _OutcomeMetadata = {
        "persona": lease.persona, "status": status, "reason": reason,
        "output_available": decoded is not None and decoded.output_available,
        "usage": evidence.usage, "accounting_complete": complete,
        "allocated_tokens": lease.allocated_tokens,
        "overshoot_tokens": max(0, evidence.usage.total - lease.limit_tokens),
        "session_id": None if decoded is None else decoded.session_id,
        "artifact_directory": path, "invocation_limit": lease.limit_tokens,
        "nare_status": None if decoded is None else decoded.status,
        "stop_reason": None if decoded is None else decoded.stop_reason, "exit_code": exit_code,
        # Unknown, never a partial sum or a zero. A session whose accounting is incomplete
        # (it was stopped before its result, or a request failed) saw at most a lower bound:
        # the stream's sum so far, or the reported zero of nare's empty usage. One whose
        # stream reported no cost at all has no amount either.
        "cost": evidence.cost if complete and evidence.cost is not None else SessionCost(),
        "capacity": capacity,
    }
    if purpose == "reanchor":
        assert decoded is None or isinstance(decoded, DecodedReanchorSession)
        return ReanchorOutcome(
            corrections=() if decoded is None else decoded.corrections, **metadata,
        )
    assert decoded is None or isinstance(decoded, DecodedSession)
    return SessionOutcome(findings=() if decoded is None else decoded.findings, **metadata)


def _offers_citation_correction(descriptor: object) -> bool:
    """Only an opted-in discovery session: never an assessor, discussion, chair or reanchor."""
    return (type(descriptor) is PersonaReviewInput
            and citation_correction_enabled(descriptor.inputs.root))


def _carries_citation_check(descriptor: object, findings: FindingSettings) -> bool:
    """Only an opted-in discovery session, the sessions the correction turn covers."""
    return type(descriptor) is PersonaReviewInput and findings.citation_check == "session"


def citation_check_argv(findings: FindingSettings, root: Path,
                        artifact_directory: Path) -> tuple[list[str], dict[str, object]]:
    """The flags a discovery session with the in-session check sends, and their record.

    The checker runs on Scrutare's own interpreter, isolated, against the capture manifest
    in the read root. Its digest pins the package it imports. The timeout is nare's
    default, sent explicitly as every recovery control is.
    """
    from scrutare.findings.citation_check import (
        CHECK_TIMEOUT_SECONDS,
        CITED_PATHS,
        CITED_READ_MAP,
        check_argv,
    )

    checker = check_argv(root)
    argv = ["--check-command", json.dumps(checker), "--check-timeout",
            str(CHECK_TIMEOUT_SECONDS)]
    record: dict[str, object] = {
        "mode": "session", "argv": checker,
        "checker_sha256": checker[checker.index("--digest") + 1],
        "check_timeout_seconds": CHECK_TIMEOUT_SECONDS,
        "max_corrections": findings.session_corrections}
    if findings.cited_reads:
        argv.extend(("--require-cited-reads", CITED_PATHS, "--cited-read-map",
                     str(artifact_directory / CITED_READ_MAP)))
        record["cited_reads"] = CITED_PATHS
    return argv, record


def _streams(capability: NareCapability) -> bool:
    if modern_contract(capability.contract):
        return capability.advertises("--stream")
    return tuple(map(int, capability.version.split("."))) >= (2026, 10, 4)


CAPACITY_DIRECTORY = "capacity"


def capacity_argv(rail: ModelRail, capacity: CapacitySettings, run_dir: Path) -> list[str]:
    """The capacity flags one invocation passes: none when off or off the openai rail.

    Every value is explicit, so no nare default applies. Adaptive sessions of one review run
    name the run's own directory, so every persona process shares one limit per route.
    """
    if capacity.mode == "off" or rail.provider != "openai":
        return []
    argv = ["--capacity-queue", "--capacity-wait-seconds", str(capacity.wait_seconds),
            "--capacity-refusals", str(capacity.refusals)]
    if capacity.mode == "adaptive":
        argv.extend(("--capacity-adaptive", "--capacity-ceiling", str(capacity.ceiling),
                     "--capacity-floor", str(capacity.floor),
                     "--capacity-quiet-seconds", str(capacity.quiet_seconds),
                     "--capacity-shared-dir", str(run_dir / CAPACITY_DIRECTORY)))
    return argv


def _capacity_directory(run_dir: Path) -> None:
    """Create, or reuse, the run's private shared capacity directory; never through a link.

    It sits beside the run's sessions and review inputs, outside every persona's read root,
    and its place is never taken from configuration.
    """
    path = run_dir / CAPACITY_DIRECTORY
    try:
        os.mkdir(path, mode=0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise SessionArtifactError("capacity: expected a private run directory")


def _capacity_credit(capacity: CapacitySettings, queue_seconds: float,
                     slot_seconds: float) -> float:
    """Seconds of reported capacity waiting credited against the session timeout.

    A session waiting on a capacity refusal, or for a slot under the shared limit, is alive
    and waiting on purpose. Queue waits are credited as nare announces them, slot waits once
    nare reports them. Both share one bound over the whole session, the configured
    wait_seconds, and a session that was not asked to queue earns none.
    """
    if capacity.mode == "off" or capacity.wait_seconds is None:
        return 0.0
    return min(queue_seconds + slot_seconds, float(capacity.wait_seconds))


def _unasked_capacity(sent: list[str], *, queued: bool, limited: bool) -> bool:
    """Whether a session shows capacity evidence nare was not asked to produce.

    A session sent no capacity flag queues nothing and has no limit. One sent the queue
    alone still has no limit and waits for no slot.
    """
    if not sent:
        return queued or limited
    return limited and "--capacity-adaptive" not in sent


# What --budget-wrapup is sent when an invocation takes no final answer turn.
WRAPUP_OFF = "off"
# The first nare release with the final answer turn; every later one lists the option.
WRAPUP_RELEASE = (2026, 12, 1)


def _release(version: str) -> tuple[int, ...]:
    """A checked release's CalVer numbers, for ordering."""
    return tuple(map(int, version.split(".")))


def wrapup_share(config: ReviewConfig, *, reanchor: bool) -> float | None:
    """The final answer turn's share for one session of this review, or None for none.

    A session that answers on the final turn ends ``partial``, reason ``stopped_early``.
    Only the panel strategy's discovery sessions without assessment use such an answer:
    the panel keeps its findings and names the persona as stopped early (#194). Every
    other consumer (a re-anchor correction, an assessor, a debate or discussion position,
    an iterative round, a panel with assessment) still needs a session that finished, so
    it is sent ``off`` and stops at its budget exactly as it did before the option existed.
    """
    if reanchor or config.strategy != "panel" or config.findings.assessment.enabled:
        return None
    return config.budgets.wrapup


def wrapup_value(share: float | None) -> str:
    """The --budget-wrapup value for a configured share, or ``off`` for none."""
    return WRAPUP_OFF if share is None else repr(float(share))


def _rail_argv(rail: ModelRail, capability: NareCapability,
               capacity: list[str] | None = None, corrections: int = 1,
               wrapup: float | None = None) -> list[str]:
    """The rail and Scrutare's pinned recovery policy, as explicit nare options.

    ``wrapup`` is the share of the budget at which a runtime that offers it (nare 2026.12.1)
    makes its next turn the final answer turn; None sends ``off``. It is always sent to such
    a runtime, so nare's command-line default (0.85) never decides, and never to one that
    does not list the option, which has no final turn at all.
    """
    argv = ["--provider", rail.provider, "--model=" + rail.model]
    if rail.provider == "openai" and _streams(capability):
        argv.append("--stream")
    if modern_contract(capability.contract):
        # Preserve Scrutare's recovery policy rather than inherit newer CLI defaults.
        # A rail may opt in to resends and to cut-off corrections; unset keeps each zero.
        retries = rail.request_retries or 0
        # The correction budget is the pinned 1, except on a session that carries the
        # in-session citation check (#130), which shares it with schema corrections.
        argv.extend(("--max-cutoffs", str(rail.max_cutoffs or 0),
                     "--request-retries", str(retries),
                     "--max-corrections", str(corrections)))
        if retries:
            # Explicit, so nare's own default wait never decides how long a session stalls.
            seconds = rail.request_retry_seconds
            argv.extend(("--request-retry-seconds",
                         str(REQUEST_RETRY_SECONDS if seconds is None else seconds)))
        # The same for compaction (nare 2026.11.94): these are the values nare used before
        # the options existed, and in elide mode every request is unchanged.
        if capability.advertises("--compaction", "elide"):
            argv.extend(("--compaction", "elide"))
        if (capability.advertises("--compaction-trigger", "0.8")
                and capability.advertises("--compaction-target", "0.6")):
            argv.extend(("--compaction-trigger", "0.8", "--compaction-target", "0.6"))
        if capability.advertises("--budget-wrapup", WRAPUP_OFF):
            argv.extend(("--budget-wrapup", wrapup_value(wrapup)))
    # Capacity queueing is not a retry: --request-retries keeps its meaning beside it.
    argv.extend(capacity or ())
    if rail.base_url is not None:
        argv.extend(("--base-url", rail.base_url))
    return argv


def _rail_options(rail: ModelRail) -> list[str]:
    argv: list[str] = []
    if rail.structured_output is not None:
        argv.extend(("--structured-output", rail.structured_output))
    if rail.max_output_tokens is not None:
        argv.extend(("--max-tokens", str(rail.max_output_tokens)))
    if rail.proxy_num_retries is not None:
        argv.extend(("--proxy-num-retries", str(rail.proxy_num_retries)))
    if rail.cache_breakpoints:
        argv.append("--cache-breakpoints")
    if rail.effort is not None:
        argv.extend(("--effort", rail.effort))
    return argv


async def _correct_citations(
    offered: CitationCorrectionOffered | ProtocolCorrectionOffered | TraceCorrectionOffered,
    descriptor: PersonaReviewInput, rail: ModelRail,
    lease: BudgetLease, *, ledger: ReviewBudgetLedger, directory: int, artifact_directory: Path,
    executable: Path, runtime: NareRuntime, capability: NareCapability, evidence: _Evidence,
    deadline: float, record: dict[str, object], capacity: list[str],
    settings: CapacitySettings, trace_timeout: float | None,
) -> DecodedSession:
    """Resume the refused session for one tool-free correction turn within its own budget.

    The turn is recorded before it starts. Its answer is validated exactly as the original
    was; a correction that gives no answer leaves the original refusal standing.
    """
    root = descriptor.inputs.root
    protocol = isinstance(offered, ProtocolCorrectionOffered)
    stem = "protocol-correction" if protocol else "citation-correction"
    limit = trace_timeout if isinstance(offered, TraceCorrectionOffered) else None
    if isinstance(offered, TraceCorrectionOffered):
        stem = "trace-correction"
        prompt, schema = offered.request.prompt, offered.request.schema
    elif isinstance(offered, ProtocolCorrectionOffered):
        from scrutare.findings.protocol_correction import protocol_correction_prompt
        prompt = protocol_correction_prompt(offered.defects, offered.context)
        schema = offered.context.schema
    else:
        prompt = citation_correction_prompt(offered.defects)
        schema = citation_correction_schema(offered.defects)
    system = descriptor.persona.system_prompt
    prompt_name = stem + ".prompt.txt"
    prompt_file = _takes_value(capability, "--prompt-file")
    system_file = _takes_value(capability, "--system-file")
    # The system option stays on the resume. Without one nare resends the prompt its session
    # file recorded, which is the redacted copy, so the bytes could differ from the first run.
    argv = [str(executable), "run",
            *(("--prompt-file", str(artifact_directory / prompt_name)) if prompt_file
              else (prompt,)),
            "--tools", "none", "--root", str(root),
            *(("--system-file", str(artifact_directory / SYSTEM_FILE)) if system_file
              else ("--system=" + system,)),
            # The correction is already one tool-free answer turn: no final turn replaces it,
            # so its stop reason stays the one an ordinary answer gives.
            *_rail_argv(rail, capability, capacity, wrapup=None),
            "--jsonl", "--yes", "--contract", str(capability.contract),
            "--schema", str(artifact_directory / (stem + ".schema.json")),
            "--budget-tokens", str(lease.limit_tokens),
            "--resume", str(artifact_directory / "session.json"),
            "--session", str(artifact_directory / "correction-session.json"),
            "--max-turns", "1", *_rail_options(rail)]
    # Recorded as offered before anything is written, so any later failure says so.
    record.update(offered=True, defects=len(offered.defects), outcome="failed")
    if system_file and not _same_text(directory, SYSTEM_FILE, system):
        raise SessionArtifactError("system prompt: retained file changed before correction")
    if prompt_file:
        try:
            _new_text(directory, prompt_name, prompt)
        except OSError:
            raise SessionArtifactError("correction prompt: cannot create private file") from None
    write_owned_json(artifact_directory / (stem + ".schema.json"),
                     schema, prepared_root=root)
    write_owned_json(artifact_directory / (stem + ".json"), {
        "schema_version": 1, "scrutare_version": __version__,
        "session_key": lease.session_key,
        "refusal": {"reason": offered.reason, "citation_reason": offered.citation_reason},
        "defects": [defect.to_dict() for defect in offered.defects],
        "prompt": prompt, "prompt_sha256": sha256(prompt.encode("utf-8")).hexdigest(),
        "argv": argv, "max_turns": 1, "invocation_limit": lease.limit_tokens,
        **({"timeout_seconds": limit} if limit is not None else {}),
    }, prepared_root=root)
    if isinstance(offered, (ProtocolCorrectionOffered, TraceCorrectionOffered)):
        validate_prepared_inputs(descriptor.inputs)
    try:
        exit_code, saved = await _resume(
            argv, "correction", rail, lease, ledger=ledger, directory=directory,
            artifact_directory=artifact_directory, runtime=runtime, evidence=evidence,
            deadline=deadline, record=record, capacity=capacity, settings=settings,
            timeout_cap=limit)
    except asyncio.TimeoutError:
        if not isinstance(offered, TraceCorrectionOffered) or record["outcome"] != "timed_out":
            raise
        validate_prepared_inputs(descriptor.inputs)
        return interrupted_trace(offered.evidence, offered.original, evidence.correction_stdout)
    validate_prepared_inputs(descriptor.inputs)
    try:
        decoded = decode_citation_correction(
            evidence.correction_stdout, saved, offered=offered, persona=lease.persona,
            exit_code=exit_code, expected_limit=lease.limit_tokens, expected_root=root,
            candidate_namespace=str(artifact_directory),
            discard_cut_off=rail.max_output_tokens is not None)
    except CitationValidationError:
        record["outcome"] = "refused"
        raise
    except FindingError:
        record["outcome"] = "refused"
        raise SessionProtocolError("citation correction: refused corrected answer") from None
    evidence.usage = decoded.usage
    evidence.cost = decoded.cost
    if isinstance(offered, TraceCorrectionOffered) and decoded.findings == offered.original:
        if (decoded.status == "done" or decoded.status == "error"
                and decoded.stop_reason in ("max_turns", "schema_violation", "budget")):
            record["outcome"] = "retained"
            return replace(decoded, output_available=True)
    if decoded.status != "done" or not decoded.output_available:
        record["outcome"] = "no_answer"
        if offered.citation_reason is not None:
            raise CitationValidationError(offered.citation_reason)
        raise SessionProtocolError("citation correction: no corrected answer")
    # "corrected" is recorded by the caller once the session has completed with it.
    return decoded


async def _resume(
    argv: list[str], stem: str, rail: ModelRail, lease: BudgetLease, *,
    ledger: ReviewBudgetLedger, directory: int, artifact_directory: Path,
    runtime: NareRuntime, evidence: _Evidence, deadline: float,
    record: dict[str, object], capacity: list[str], settings: CapacitySettings,
    timeout_cap: float | None = None,
) -> tuple[int, bytes | None]:
    """One tool-free invocation on the same lease, clock and capacity allowance."""
    first = (evidence.queue_seconds, evidence.slot_seconds)
    credited = _capacity_credit(settings, *first) if capacity else 0.0
    remaining = deadline + credited - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise asyncio.TimeoutError
    # A dedicated repair cap is wall time, including any new capacity wait.
    bounded = timeout_cap is not None and timeout_cap < remaining
    if timeout_cap is not None:
        remaining = min(remaining, timeout_cap)
    correction = _Evidence(evidence.usage, started=True, cost=evidence.cost)
    try:
        with ExitStack() as stack:
            stdout = stack.enter_context(_new_capture(directory, stem + ".stdout.jsonl"))
            stderr = stack.enter_context(_new_capture(directory, stem + ".stderr.txt"))
            exit_code = await _execute(
                argv, _environment(artifact_directory / "home", artifact_directory / "tmp",
                                   rail.provider), artifact_directory / "cwd",
                replace(runtime, timeout_seconds=remaining), stdout, stderr, correction,
                ledger, lease,
                (lambda: _capacity_credit(settings, first[0] + correction.queue_seconds,
                                          first[1] + correction.slot_seconds) - credited)
                if capacity and timeout_cap is None else None)
        record["exit_code"] = exit_code
    except asyncio.TimeoutError:
        if bounded and correction.started and not correction.corrupt:
            record["outcome"] = "timed_out"
        raise
    finally:
        # Usage is cumulative across both turns of the session, whatever happened.
        evidence.usage = correction.usage
        evidence.cost = correction.cost
        evidence.corrupt = evidence.corrupt or correction.corrupt
        evidence.retries += correction.retries
        evidence.queued += correction.queued
        evidence.queue_seconds += correction.queue_seconds
        evidence.limits += correction.limits
        evidence.slot_seconds += correction.slot_seconds
        evidence.correction_stdout = correction.stdout
    saved = _session_document(directory, stem + "-session.json")
    if correction.corrupt:
        raise SessionProtocolError("session: corrupted correction evidence")
    if _unasked_capacity(capacity, queued=correction.queued > 0, limited=correction.limits > 0):
        raise SessionProtocolError("session: unrequested capacity evidence")
    # A constrained-turn record must match the rail, as in the first stream.
    constrained_turns(correction.stdout, rail.structured_output)
    require_sent_effort(saved, rail.effort)
    return exit_code, saved


async def _run_session(
    descriptor: PersonaReviewInput | PersonaReanchorInput, rail: ModelRail, lease: BudgetLease, *,
    ledger: ReviewBudgetLedger, artifact_directory: Path, runtime: NareRuntime,
    capability: NareCapability, purpose: Literal["review", "reanchor"],
) -> SessionOutcome | ReanchorOutcome:
    """Execute one fresh lease, retaining reported lower bounds and private raw evidence.

    Timeout and cancellation are liveness limits. Token bounds are passed to nare for
    after-turn enforcement; admitted internal turns may overshoot. Provider failure
    counters describe completed responses and do not prove interrupted-call billing.
    """
    try:
        ledger.observe(lease, lease.baseline)
    except (ValueError, AttributeError):
        raise SessionRuntimeError("lease: expected an active unobserved ledger lease") from None
    evidence = _Evidence(lease.baseline)
    decoded: DecodedSession | DecodedReanchorSession | None = None
    status: SessionStatus = "failed"
    reason = "invocation"
    complete = True
    exit_code: int | None = None
    cancelled = False
    prepared_root: Path | None = None
    binding: dict[str, object] = {}
    constrained: int | None = None
    correction: dict[str, object] | None = None
    timed_answer: dict[str, object] | None = None
    trace_summary_accounted = False
    answered = False
    protocol = None
    # The capacity flags this session's invocations carry, and whether one was recorded.
    capacity: list[str] = []
    invoked = False
    # Scrutare's own monotonic clock, from the session's launch to its last record.
    launched: float | None = None
    correction_key = "citation_correction"
    checked = False
    # The in-session check's record; its outcome stays null until a stream is decoded.
    check_state: dict[str, object] = {"outcome": None, "corrections": None, "refusal": None}
    deadline = asyncio.get_running_loop().time() + getattr(runtime, "timeout_seconds", 0)
    try:
        expected_descriptor = PersonaReanchorInput if purpose == "reanchor" else PersonaReviewInput
        if (not isinstance(descriptor, expected_descriptor)
                or descriptor.persona.name != lease.persona
                or lease.baseline != TokenUsage()):
            raise SessionRuntimeError("session: expected a fresh matching persona descriptor")
        prepared_root = descriptor.inputs.root
        if isinstance(descriptor, PersonaReanchorInput):
            binding = {"purpose": "reanchor",
                       "requests": [asdict(request) for request in descriptor.requests]}
        reason = "inputs"
        validate_prepared_inputs(descriptor.inputs)
        input_args = descriptor.nare_input_args()
        system = descriptor.persona.system_prompt
        if not isinstance(system, str) or not system.strip() or "\x00" in system:
            raise ReviewInputError("inputs: invalid persona system prompt")
        reason = "invocation"
        _rail(rail)
        executable = _executable(runtime)
        if not isinstance(capability, NareCapability):
            raise SessionRuntimeError("capability: expected an inspected runtime")
        _version(capability.version)
        if not _speaks(capability.version, capability.contract):
            raise SessionRuntimeError("capability: expected an inspected supported contract")
        refusal = _rail_refusal(rail, capability)
        if refusal is not None:
            raise SessionRuntimeError(
                f"capability: nare {capability.version} cannot send {refusal}")
        if purpose == "reanchor" and lease.session_key != f"{lease.persona}/attempt-0002":
            raise SessionRuntimeError("session_key: expected the fresh correction identity")
        from scrutare.config import load_config
        from scrutare.engine.discussion_inputs import DiscussionInput
        run_config = load_config(prepared_root.parent / "config.yaml")
        soft = (run_config.models.wrapup_after(runtime.timeout_seconds)
                if type(descriptor) is PersonaReviewInput else None)
        turn_limit = (run_config.models.read_turn_limit
                      if type(descriptor) is PersonaReviewInput else None)
        settings = run_config.models.capacity
        _require_capacity(settings, capability)
        capacity = capacity_argv(rail, settings, prepared_root.parent)
        protocol_enabled = (purpose == "review" and not isinstance(descriptor, PersonaReanchorInput)
            and (not isinstance(descriptor, DebateInput) or isinstance(descriptor, DiscussionInput))
            and run_config.findings.protocol_correction)
        if protocol_enabled:
            correction_key = "protocol_correction"
            correction = {"offered": False, "defects": 0, "outcome": None, "exit_code": None}
        elif purpose == "review" and _offers_citation_correction(descriptor):
            correction = {"offered": False, "defects": 0, "outcome": None, "exit_code": None}
        checked = purpose == "review" and _carries_citation_check(descriptor, run_config.findings)
        if checked:
            require_findings_options(run_config.findings, capability)
            if run_config.findings.trace_correction:
                correction_key = "trace_correction"
                correction = {"offered": False, "defects": 0, "outcome": None, "exit_code": None}
        reason = "artifacts"
        if purpose == "reanchor" and artifact_directory.name != "attempt-0002":
            raise SessionArtifactError("artifact_directory: expected the correction attempt")
        with _attempt(artifact_directory, prepared_root, lease.persona) as directory:
            if os.listdir(directory):
                raise SessionArtifactError("artifact_directory: expected an unused attempt")
            for name in ("cwd", "home", "tmp"):
                os.mkdir(name, mode=0o700, dir_fd=directory)
            if "--capacity-shared-dir" in capacity:
                _capacity_directory(prepared_root.parent)
            # Long text stays out of argv where the runtime reads it from a file. The bytes
            # nare decodes are the bytes argv would have carried.
            prompt_file = _takes_value(capability, "--prompt-file")
            system_file = _takes_value(capability, "--system-file")
            argv = [str(executable), "run",
                    *(("--prompt-file", str(artifact_directory / PROMPT_FILE)) if prompt_file
                      else input_args[:1]), *input_args[1:],
                    *(("--system-file", str(artifact_directory / SYSTEM_FILE)) if system_file
                      else ("--system=" + system,)),
                    *_rail_argv(rail, capability, capacity,
                                run_config.findings.session_corrections if checked else 1,
                                wrapup=None if type(descriptor) is not PersonaReviewInput
                                else wrapup_share(run_config, reanchor=False))]
            if prompt_file:
                _new_text(directory, PROMPT_FILE, input_args[0])
            if system_file:
                _new_text(directory, SYSTEM_FILE, system)
            schema_name = ("reanchor.schema.json" if purpose == "reanchor"
                           else "findings.schema.json")
            schema = (descriptor.output_schema()
                      if isinstance(descriptor, (DebateInput, AssessmentInput)) else
                      reanchor_schema() if purpose == "reanchor" else
                      findings_schema(evidence_version=evidence_version(prepared_root),
                                      failure_path=run_config.verdict.require_failure_path))
            if protocol_enabled:
                from scrutare.findings.protocol_correction import protocol_context
                protocol = protocol_context(schema, input_args[0],
                                            failure_path=run_config.verdict.require_failure_path)
            argv.extend(("--jsonl", "--yes", "--contract", str(capability.contract), "--schema",
                         str(artifact_directory / schema_name), "--budget-tokens",
                         str(lease.limit_tokens), "--session",
                         str(artifact_directory / "session.json"),
                         "--max-turns", str(runtime.max_turns)))
            argv.extend(_rail_options(rail))
            check_record: dict[str, object] = {}
            if checked:
                check_flags, check_record = citation_check_argv(
                    run_config.findings, prepared_root, artifact_directory)
                argv.extend(check_flags)
                if run_config.findings.cited_reads:
                    from scrutare.findings.citation_check import CITED_READ_MAP, cited_read_map
                    mapped = cited_read_map(prepared_root)
                    write_owned_json(artifact_directory / CITED_READ_MAP, mapped,
                                     prepared_root=prepared_root)
                    check_record["cited_read_map_sha256"] = sha256(
                        (artifact_directory / CITED_READ_MAP).read_bytes()).hexdigest()
            write_owned_json(artifact_directory / schema_name, schema,
                             prepared_root=prepared_root)
            write_owned_json(artifact_directory / "invocation.json", {
                "schema_version": 1, "scrutare_version": __version__,
                "nare_version": capability.version, "contract": capability.contract,
                "persona": lease.persona, "session_key": lease.session_key, **binding,
                "system_prompt_sha256": sha256(system.encode("utf-8")).hexdigest(),
                "task_prompt_sha256": sha256(input_args[0].encode("utf-8")).hexdigest(),
                # Each opt-in field is recorded only when this rail sets it.
                "argv": argv, "rail": {"provider": rail.provider, "model": rail.model,
                                        **{name: value for name, value in rail.record().items()
                                           if name not in ("provider", "model")}},
                "allocated_tokens": lease.allocated_tokens, "invocation_limit": lease.limit_tokens,
                "max_turns": runtime.max_turns, "timeout_seconds": runtime.timeout_seconds,
                **({"session_wrapup_seconds": soft} if soft is not None else {}),
                **({"enforce_wrapup_seconds": True}
                   if soft is not None and run_config.models.enforce_wrapup_seconds else {}),
                **({"session_wrapup_turns": turn_limit} if turn_limit is not None else {}),
                # Recorded only on a session that carries the in-session citation check.
                **({"citation_check": check_record} if checked else {}),
            }, prepared_root=prepared_root)
            invoked = True
            launched = asyncio.get_running_loop().time()
            with ExitStack() as stack:
                stdout = stack.enter_context(_new_capture(directory, "stdout.jsonl"))
                stderr = stack.enter_context(_new_capture(directory, "stderr.txt"))
                reason = "launch"
                complete = False
                started = asyncio.get_running_loop().time()
                deadline = started + runtime.timeout_seconds
                if soft is not None or turn_limit is not None:
                    evidence.read_deadline = ReadDeadline(
                        soft, started, turn_limit,
                        enforce_seconds=run_config.models.enforce_wrapup_seconds)
                exit_code = await _execute(
                    argv, _environment(artifact_directory / "home", artifact_directory / "tmp",
                                       rail.provider), artifact_directory / "cwd", runtime,
                    stdout, stderr, evidence, ledger, lease,
                    # Only a session asked to queue can move its deadline; every other
                    # session waits exactly as it always has.
                    (lambda: _capacity_credit(settings, evidence.queue_seconds,
                                              evidence.slot_seconds)) if capacity else None,
                )
            reason = "protocol"
            saved = _session_document(directory)
            if evidence.corrupt:
                raise SessionProtocolError("session: corrupted event evidence")
            constrained = constrained_turns(evidence.stdout, rail.structured_output)
            if evidence.retries and not rail.request_retries:
                # nare was told never to resend, so a retry record is not this session's.
                raise SessionProtocolError("session: unrequested request retry evidence")
            if _unasked_capacity(capacity, queued=evidence.queued > 0,
                                 limited=evidence.limits > 0):
                # nare was not told to queue or to limit, so the record is not this session's.
                raise SessionProtocolError("session: unrequested capacity evidence")
            require_sent_effort(saved, rail.effort)
            # Nothing nare kept from a session cut off at the cap is parsed or validated.
            capped = rail.max_output_tokens is not None
            timer = evidence.read_deadline
            if timer is not None and timer.elapsed is not None and exit_code == 1:
                first_turn = checkpoint(
                    evidence.stdout, saved, root=prepared_root, limit=lease.limit_tokens,
                    version=capability.version, contract=capability.contract,
                    turn_limit=turn_limit if timer.trigger == "turns" else None)
                validate_prepared_inputs(descriptor.inputs)
                if checked:
                    check_state = citation_check_record(evidence.stdout)
                if system_file and not _same_text(directory, SYSTEM_FILE, system):
                    raise SessionArtifactError("system prompt changed before timed answer")
                if prompt_file:
                    _new_text(directory, "deadline.prompt.txt", FINAL_PROMPT)
                finish = final_argv(argv, artifact_directory)
                timed_answer = {"elapsed_seconds": timer.elapsed, "exit_code": None,
                                "trigger": timer.trigger}
                write_owned_json(artifact_directory / "deadline.json", {
                    "elapsed_seconds": timer.elapsed, "argv": finish, "trigger": timer.trigger,
                    "prompt_sha256": sha256(FINAL_PROMPT.encode()).hexdigest(),
                }, prepared_root=prepared_root)
                exit_code, final_saved = await _resume(
                    finish, "deadline", rail, lease, ledger=ledger, directory=directory,
                    artifact_directory=artifact_directory, runtime=runtime, evidence=evidence,
                    deadline=deadline, record=timed_answer, capacity=capacity, settings=settings)
                validate_prepared_inputs(descriptor.inputs)
                decoded = final_answer(
                    evidence.correction_stdout, final_saved, first=first_turn,
                    original=evidence.stdout, config=run_config, persona=lease.persona,
                    namespace=str(artifact_directory), root=prepared_root,
                    recorded_root=prepared_root, exit_code=exit_code)
            elif isinstance(descriptor, PersonaReanchorInput):
                try:
                    validate_prepared_inputs(descriptor.inputs)
                except ReviewInputError:
                    ledger.mark_uncertain(lease)
                    raise
                decoded = decode_reanchor_session(
                    evidence.stdout, saved, descriptor=descriptor,
                    exit_code=exit_code, expected_limit=lease.limit_tokens,
                    discard_cut_off=capped,
                )
            else:
                seen: dict[str, object] | None = None
                if checked:
                    try:
                        seen = citation_check_record(evidence.stdout)
                    except (ValueError, TypeError, KeyError, RecursionError):
                        seen = None
                try:
                    decoded = decode_session(
                        evidence.stdout, saved, persona=lease.persona, exit_code=exit_code,
                        expected_limit=lease.limit_tokens, expected_root=prepared_root,
                        descriptor=(descriptor if isinstance(descriptor,
                                                             (DebateInput, AssessmentInput))
                                    else None),
                        evidence_version=evidence_version(prepared_root),
                        candidate_namespace=str(artifact_directory), discard_cut_off=capped,
                        offer_citation_correction=(correction is not None
                                                   and correction_key == "citation_correction"),
                        trace_policy=(run_config.verdict if correction_key == "trace_correction"
                                      and seen and seen["outcome"] in ("passed", "corrected")
                                      else None),
                        match_lines=run_config.findings.match_trace_lines,
                        match_deleted_lines=run_config.findings.match_deleted_lines,
                        match_deleted_blocks=run_config.findings.match_deleted_blocks,
                        match_off_patch_lines=run_config.findings.match_off_patch_lines,
                        match_blank_lines=run_config.findings.match_blank_lines,
                        match_corrected_lines=run_config.findings.match_corrected_lines,
                        protocol_context=protocol)
                except (CitationCorrectionOffered, ProtocolCorrectionOffered,
                        TraceCorrectionOffered) as offered:
                    assert correction is not None
                    first = offered.evidence
                    check_first = isinstance(offered, (
                        ProtocolCorrectionOffered, TraceCorrectionOffered))
                    if check_first and (
                            first.nare_version != capability.version
                            or first.contract != capability.contract
                            or first.status in ("done", "blocked")
                            and first.stop_reason == "budget" and not first.partial):
                        raise SessionProtocolError("session: invalid original terminal state")
                    if check_first:
                        validate_prepared_inputs(descriptor.inputs)
                    # Every usage seen so far is in the ledger; the turn continues from it.
                    ledger.observe(lease, offered.evidence.usage)
                    evidence.usage = offered.evidence.usage
                    evidence.cost = offered.evidence.session_cost
                    reason, complete = "launch", False
                    decoded = await _correct_citations(
                        offered, descriptor, rail, lease, ledger=ledger, directory=directory,
                        artifact_directory=artifact_directory, executable=executable,
                        runtime=runtime, capability=capability, evidence=evidence,
                        deadline=deadline, record=correction, capacity=capacity,
                        settings=settings,
                        trace_timeout=run_config.findings.trace_correction_timeout_seconds)
                    reason = "protocol"
                    answered = correction["outcome"] not in ("retained", "timed_out")
                    # At the one-turn cap nare may also bill a summary. Only mark that
                    # terminal error accounted when both cost events reconciled.
                    trace_summary_accounted = (
                        isinstance(offered, TraceCorrectionOffered)
                        and decoded.stop_reason == "max_turns" and first.turns is not None
                        and decoded.turns == first.turns + 2)
                if checked and decoded.status is not None:
                    if seen is None:
                        raise SessionProtocolError("session: invalid citation check evidence")
                    check_state = seen
                    if seen["outcome"] == "no_verdict":
                        raise SessionProtocolError("citation check: no verdict")
                    if seen["outcome"] == "reads_required":
                        raise SessionProtocolError("citation check: cited files not read")
                    if seen["outcome"] == "refused":
                        # The budget ran out on the check: the session fails as the
                        # post-session validator fails the same answer.
                        from scrutare.findings.citation_check import refusal as refused
                        codes = seen["refusal"]
                        assert isinstance(codes, list)
                        citation_reason = refused(codes)[1]
                        if citation_reason is not None:
                            raise CitationValidationError(citation_reason)
                        raise SessionProtocolError("citation check: refused answer")
            if decoded.status is not None and (
                    decoded.nare_version != capability.version
                    or decoded.contract != capability.contract):
                raise SessionProtocolError("capability: saved session differs from runtime")
            if (decoded.status in ("done", "blocked") and decoded.stop_reason == "budget"
                    and not decoded.partial):
                raise SessionProtocolError("status: unsupported terminal budget stop")
            reported = decoded.capacity
            if reported is not None and _unasked_capacity(
                    capacity, queued=reported.refusals > 0 or reported.wait_seconds > 0,
                    limited=reported.limit is not None or reported.slot_wait_seconds > 0):
                # The same rule for nare's own counters as for its records.
                raise SessionProtocolError("session: unrequested capacity evidence")
            ledger.observe(lease, decoded.usage)
            evidence.usage = decoded.usage
            if decoded.status is not None:
                # nare's cumulative figure for the session is the one to keep.
                evidence.cost = decoded.cost
            complete = (decoded.status != "error" or decoded.stop_reason == "budget"
                        or trace_summary_accounted)
            if timed_answer is not None:
                # The resumed answer reconciles reported usage. A signal cannot prove
                # that another request was not already in flight. Seal the ledger.
                status, reason, complete = "partial", SOFT_DEADLINE, False
            elif correction is not None and correction["outcome"] == "timed_out":
                # An in-flight request may have consumed more than it reported.
                status, reason, complete = "partial", TRACE_TIMEOUT, False
            elif (correction_key == "trace_correction" and correction is not None
                    and correction["outcome"] == "retained"
                    and (decoded.status != "done" or capped and decoded.cut_off)):
                # Discovery completed. A failed optional repair cannot erase the original.
                status, reason = "partial", EARLY_STOP
            elif capped and decoded.cut_off:
                # A response cut off at the configured cap is never an answer, whatever nare
                # kept from earlier turns (decoding discarded it). It reported its usage. The
                # cap is the reason even when the same turn also exhausted the budget: the
                # cut-off is not an overrun, so no overrun fallback applies to it.
                status, reason, complete = "failed", "output_cap", True
            elif decoded.status == "done" and _early_stop(decoded.stop_reason):
                # A finished answer to a budget wrap-up turn: used, and marked stopped early,
                # even when the wrap-up turn itself crossed the allowance.
                status, reason = "partial", EARLY_STOP
            elif decoded.status == "done" and decoded.partial:
                status, reason = "partial", "budget"
            elif decoded.status == "done":
                status, reason = "complete", "done"
            elif decoded.status == "error" and decoded.stop_reason == "budget":
                status, reason = "partial", "budget"
            elif (decoded.status == "error" and decoded.stop_reason is not None
                    and decoded.stop_reason not in _REFUSED_STOPS
                    and decoded.output_available and not decoded.cut_off):
                # Any other named stop that still returned a valid structured answer (a
                # budget wrap-up turn, or a stop reason this version does not know) keeps
                # it: the answer parsed against the schema above, and nare's result
                # reconciled the session's usage with every turn's cost event. An error
                # without a stop reason is a failed request, never an answer.
                status, reason, complete = "partial", EARLY_STOP, True
            elif decoded.status == "blocked":
                reason = "blocked"
            else:
                reason = "not_started" if decoded.status is None else "provider"
            validate_prepared_inputs(descriptor.inputs)
            if (isinstance(descriptor, PersonaReviewInput) and descriptor.batch is not None
                    and isinstance(decoded, DecodedSession) and status in ("complete", "partial")):
                selection = prepared_root / f"batch-{descriptor.batch}.json"
                selected = json.loads(selection.read_bytes())
                if any(f.anchor.file not in selected for f in decoded.findings):
                    # Preserve the raw answer and its accounting, but do not count it as
                    # coverage of its assigned files or as independent corroboration.
                    reason, status = "batch_scope", "failed"
            if answered and correction is not None and status in ("complete", "partial"):
                correction["outcome"] = "corrected"
    except asyncio.CancelledError:
        cancelled, reason, complete = True, "cancelled", not evidence.started
    except asyncio.TimeoutError:
        reason, complete = "timeout", False
    except ReviewInputError:
        reason = "inputs"
        status = "failed"
    except SessionArtifactError:
        reason = "artifacts"
        status = "failed"
    except SessionRuntimeError:
        status = "failed"
    except OSError:
        # Spawn errors cannot have completed a model turn. Capture write/read errors can.
        if not evidence.started:
            complete = True
        status = "failed"
    except CitationValidationError as error:
        reason, status, complete = "citation_validation", "failed", False
        if prepared_root is not None:
            try:
                write_owned_json(artifact_directory / "citation-validation.json", {
                    "schema_version": 2, "status": "unsupported", "reason": error.reason,
                    "claim_truth": "not_assessed",
                }, prepared_root=prepared_root)
            except SessionArtifactError:
                reason = "artifacts"
    except (SessionProtocolError, ValueError, TypeError, OverflowError, RecursionError):
        reason, status, complete = "protocol", "failed", False
    ended = asyncio.get_running_loop().time()
    queue: CapacityUsage | None = None
    if capacity and invoked:
        # Recorded for every session whose invocation asked to queue, and only those. nare's
        # own counters when its result reported them; otherwise what the streams showed.
        queue = (decoded.capacity if decoded is not None and decoded.capacity is not None
                 else capacity_events(evidence.stdout + b"\n" + evidence.correction_stdout))
    outcome = _outcome(lease, artifact_directory, evidence, status=status, reason=reason,
                       complete=complete, decoded=decoded, exit_code=exit_code, purpose=purpose,
                       capacity=queue)
    ledger.settle(lease, evidence.usage, complete, outcome.cost)
    if prepared_root is not None:
        try:
            structured: dict[str, object] = {}
            if isinstance(rail, ModelRail) and rail.structured_output is not None:
                if constrained is None and evidence.started:
                    # A session that stopped before decoding counts the constrained turns nare
                    # recorded; each is recorded before its request, so one may not have finished.
                    constrained = constrained_turns(evidence.stdout, rail.structured_output,
                                                    strict=False)
                structured = {"structured_output": {"mode": rail.structured_output,
                                                    "constrained_turns": constrained}}
            if isinstance(rail, ModelRail) and rail.max_output_tokens is not None:
                structured["max_output_tokens"] = {"limit": rail.max_output_tokens,
                                                   "reached": outcome.reason == "output_cap"}
            if isinstance(rail, ModelRail) and rail.request_retries is not None:
                # Resends seen in the retained streams; a session that never started saw none.
                structured["request_retries"] = {
                    "limit": rail.request_retries,
                    "retried": evidence.retries if evidence.started else None}
            if isinstance(rail, ModelRail) and rail.cache_breakpoints is not None:
                structured["cache_breakpoints"] = {"enabled": rail.cache_breakpoints}
            if isinstance(rail, ModelRail) and rail.effort is not None:
                structured["effort"] = {"level": rail.effort}
            if correction is not None:
                structured[correction_key] = correction
            if timed_answer is not None:
                structured["deadline"] = timed_answer
            if checked:
                structured["citation_check"] = check_state
            if launched is not None and isinstance(rail, ModelRail):
                # Before result.json, so a session whose record could not be written has
                # neither, as an unwritable result always left it.
                streams = evidence.stdout + b"\n" + evidence.correction_stdout
                retries, retry_wait = retry_events(streams)
                write_owned_json(artifact_directory / TIMING_FILE, SessionTiming(
                    rail.provider, rail.model,
                    1 + any(os.path.lexists(artifact_directory / f"{stem}.stdout.jsonl")
                            for stem in ("correction", "deadline")),
                    max(0.0, ended - launched), outcome.usage.total, outcome.usage.output,
                    retries, retry_wait, queue.wait_seconds if queue is not None else 0.0,
                    queue.slot_wait_seconds if queue is not None else 0.0,
                    # nare's per-request timing from each result line the streams kept.
                    request_timing_events(streams),
                ).to_dict(), prepared_root=prepared_root)
            write_owned_json(artifact_directory / "result.json", {
                "schema_version": 1, "scrutare_version": __version__,
                "nare_version": capability.version, "contract": capability.contract,
                "session_key": lease.session_key, **binding, **outcome.to_dict(), **structured,
            }, prepared_root=prepared_root)
        except (SessionArtifactError, AttributeError, TimingError):
            outcome = _outcome(lease, artifact_directory, evidence, status="failed",
                               reason="artifacts", complete=complete, decoded=decoded,
                               exit_code=exit_code, purpose=purpose, capacity=queue)
    if cancelled:
        raise asyncio.CancelledError
    return outcome


async def run_persona_session(
    descriptor: PersonaReviewInput, rail: ModelRail, lease: BudgetLease, *,
    ledger: ReviewBudgetLedger, artifact_directory: Path, runtime: NareRuntime,
    capability: NareCapability,
) -> SessionOutcome:
    """Execute one fresh review lease through the common private lifecycle."""
    outcome = await _run_session(
        descriptor, rail, lease, ledger=ledger, artifact_directory=artifact_directory,
        runtime=runtime, capability=capability, purpose="review",
    )
    assert isinstance(outcome, SessionOutcome)
    return outcome


async def run_reanchor_session(
    descriptor: PersonaReanchorInput, rail: ModelRail, lease: BudgetLease, *,
    ledger: ReviewBudgetLedger, artifact_directory: Path, runtime: NareRuntime,
    capability: NareCapability,
) -> ReanchorOutcome:
    """Execute anchor-only corrections with a zero baseline and the M1 correction identity.

    The caller must supply attempt-0002 and the session key persona/attempt-0002.
    Correction scheduling and admission remain the caller's responsibility.
    """
    outcome = await _run_session(
        descriptor, rail, lease, ledger=ledger, artifact_directory=artifact_directory,
        runtime=runtime, capability=capability, purpose="reanchor",
    )
    assert isinstance(outcome, ReanchorOutcome)
    return outcome
