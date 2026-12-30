"""Strict contract-1/2/3/4 decoding of nare evidence and caller-attributed candidates."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from scrutare.config import CATEGORIES, VerdictSettings
from scrutare.engine.assessment_inputs import AssessmentInput
from scrutare.engine.debate_inputs import DebateInput
from scrutare.engine.persona_inputs import PersonaReanchorInput
from scrutare.engine.reanchor import parse_reanchor_output
from scrutare.engine.session_models import CapacityUsage, SessionCost, TokenUsage
from scrutare.engine.timing import RequestTiming, total_requests
from scrutare.findings.citation_correction import (
    CitationDefect,
    apply_citation_correction,
    citation_defects,
)
from scrutare.findings.evidence import CitationValidationError
from scrutare.findings.models import Finding, FindingError, parse_finding
from scrutare.findings.protocol_correction import ProtocolContext, ProtocolDefect
from scrutare.findings.read_evidence import ReadSpan, verified_reads
from scrutare.findings.trace_correction import (
    TraceDefect,
    match_trace_lines,
    trace_defects,
    trace_repair_request,
)
from scrutare.findings.verification import ReanchorCorrection


class SessionProtocolError(ValueError):
    """A protocol diagnostic that never incorporates untrusted model or provider text."""


@dataclass(frozen=True)
class DecodedSession:
    session_id: str | None
    status: str | None
    stop_reason: str | None
    exit_code: int
    usage: TokenUsage
    findings: tuple[Finding, ...]
    output_available: bool
    budget_limit: int
    partial: bool
    nare_version: str | None
    contract: int | None
    turns: int | None
    cut_off: bool = False
    # Resent model requests over the session's life, when nare reports the count.
    retries: int | None = None
    cost: SessionCost = SessionCost()
    # nare's capacity counters, when its result reports them (nare 2026.11.95 and newer).
    capacity: CapacityUsage | None = None


@dataclass(frozen=True)
class DecodedReanchorSession:
    session_id: str | None
    status: str | None
    stop_reason: str | None
    exit_code: int
    usage: TokenUsage
    corrections: tuple[ReanchorCorrection, ...]
    output_available: bool
    budget_limit: int
    partial: bool
    nare_version: str | None
    contract: int | None
    turns: int | None
    cut_off: bool = False
    # Resent model requests over the session's life, when nare reports the count.
    retries: int | None = None
    cost: SessionCost = SessionCost()
    # nare's capacity counters, when its result reports them (nare 2026.11.95 and newer).
    capacity: CapacityUsage | None = None


@dataclass(frozen=True)
class _Usage:
    """Nare's observed counters, total charge and optional subtotal."""

    tokens: TokenUsage
    cost: float | None
    incomplete: bool = False
    known_cost: float | None = None

    def agrees_with(self, other: _Usage) -> bool:
        return (self.tokens == other.tokens and self.incomplete == other.incomplete
                and _same_cost(self.cost, other.cost)
                and _same_cost(self.known_cost, other.known_cost))


@dataclass(frozen=True)
class _DecodedEvidence:
    session_id: str | None
    status: str | None
    stop_reason: str | None
    exit_code: int
    receipt: _Usage
    output_available: bool
    budget_limit: int
    partial: bool
    nare_version: str | None
    contract: int | None
    turns: int | None
    output: object
    saved_output: object
    cut_off: bool = False
    retries: int | None = None
    # Whether nare says the backend reported every dollar of `cost` (none calculated).
    reported: bool = False
    capacity: CapacityUsage | None = None
    # Seconds the streams' own queue and slot records add up to over the session's life,
    # unrounded, so a resumed turn reconciles against the same sums nare keeps.
    queue_seconds: float = 0.0
    slot_seconds: float = 0.0
    reads: tuple[ReadSpan, ...] = ()

    @property
    def usage(self) -> TokenUsage:
        return self.receipt.tokens

    @property
    def session_cost(self) -> SessionCost:
        return _cost(self.receipt.cost, self.reported)


class CitationCorrectionOffered(Exception):
    """A discovery answer refused only for correctable citation defects (opt-in, #91).

    Not a ValueError, so no decoding path mistakes it for a refusal. It carries the
    session's first evidence, so the correction can continue that session's accounting.
    """

    def __init__(self, defects: tuple[CitationDefect, ...], reason: str,
                 citation_reason: str | None, evidence: _DecodedEvidence) -> None:
        super().__init__("citation correction offered")
        self.defects = defects
        self.reason = reason
        self.citation_reason = citation_reason
        self.evidence = evidence


class TraceCorrectionOffered(Exception):
    """A checked discovery answer with weak references, retained if the repair fails."""

    reason = "insufficient_evidence"
    citation_reason = None

    def __init__(self, defects: tuple[TraceDefect, ...], evidence: _DecodedEvidence,
                 original: tuple[Finding, ...], *, root: Path, require_statement_quotes: bool,
                 match_blank_lines: bool = False, match_off_patch_lines: bool = False,
                 match_corrected_lines: bool = False) -> None:
        super().__init__("trace correction offered")
        self.defects, self.evidence, self.original = defects, evidence, original
        self.require_statement_quotes = require_statement_quotes
        self.match_blank_lines = match_blank_lines
        self.match_off_patch_lines = match_off_patch_lines
        self.reads = evidence.reads if match_corrected_lines else ()
        self.request = trace_repair_request(
            defects, original, root, strict=require_statement_quotes)


class ProtocolCorrectionOffered(Exception):
    """A complete answer refused only for enumerated deterministic protocol defects."""

    def __init__(self, defects: tuple[ProtocolDefect, ...], reason: str,
                 citation_reason: str | None, evidence: _DecodedEvidence,
                 context: ProtocolContext) -> None:
        super().__init__("protocol correction offered")
        self.defects, self.reason, self.citation_reason = defects, reason, citation_reason
        self.evidence, self.context = evidence, context


# nare's error event for a turn cut off at max_tokens (nare 2026.10.12 loop._UNFINISHED; the
# exact text is nare's contract, not provider text). A cut-off ends the session.
CUT_OFF = "the model's turn was cut off at max_tokens"


def cut_off_at_max_tokens(events: list[Any], status: object, stop: object) -> bool:
    """Whether nare's last turn was cut off at max_tokens; ``events`` precede the result.

    A cut-off session stops with ``max_tokens``. When the cut-off turn also exhausts the
    token budget, nare's after-turn budget check appends its own error event and replaces
    the stop with ``budget`` (nare 2026.10.12), so the cut-off is read from the stream:
    its error event immediately followed by nare's budget error record, in status error.
    nare writes nothing between or after the two.
    """
    if stop == "max_tokens":
        return True
    if stop != "budget" or status != "error" or len(events) < 2:
        return False
    cut, budget = events[-2:]
    detail = budget.get("detail") if isinstance(budget, dict) else None
    return (isinstance(cut, dict) and cut.get("type") == "error" and cut.get("text") == CUT_OFF
            and isinstance(detail, dict) and budget.get("type") == "error"
            and isinstance(detail.get("budget"), dict) and isinstance(detail.get("usage"), dict))


def findings_schema(*, evidence_version: int = 1, failure_path: bool = False) -> dict[str, object]:
    """Return a fresh schema using only nare-supported JSON Schema keywords."""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string"},
                        "line": {"type": "integer"},
                        "side": {"type": "string", "enum": ["LEFT", "RIGHT"]},
                        "category": {"type": "string", "enum": list(CATEGORIES)},
                        "problem": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["file", "line", "category", "problem", "reason"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["findings"],
        "additionalProperties": False,
    }

    if evidence_version == 2:
        from scrutare.findings.evidence import evidence_schema
        item = schema["properties"]["findings"]["items"]
        item["properties"]["evidence"] = evidence_schema(failure_path=failure_path)
        item["required"].append("evidence")
    elif evidence_version != 1:
        raise ValueError("Unsupported evidence version")
    return schema


def _fail() -> NoReturn:
    raise SessionProtocolError(
        "Session evidence is invalid or inconsistent; inspect private capture."
    )


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for key, value in items:
        if key in document:
            _fail()
        document[key] = value
    return document


def _number(value: object) -> float:
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or value < 0):
        _fail()
    return float(value)


def _float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        _fail()
    return result


def _constant(value: str) -> None:
    _fail()


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail()
    assert isinstance(value, dict)
    return value


def _json(data: bytes) -> dict[str, Any]:
    return _object(json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                              parse_constant=_constant, parse_float=_float))


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail()
    assert isinstance(value, str)
    value.encode("utf-8")
    return value


def _integer(value: object, *, positive: bool = False) -> int:
    if type(value) is not int or value < (1 if positive else 0):
        _fail()
    assert isinstance(value, int)
    return value


def _usage(value: object) -> _Usage:
    document = _object(value)
    counters = [_integer(document[field])
                for field in ("input", "output", "cache_read", "cache_write")]
    if "total" in document and _integer(document["total"]) != sum(counters):
        _fail()
    cost = document["cost"]
    incomplete = document.get("incomplete", False)
    if type(incomplete) is not bool:
        _fail()
    subtotal = _number(document["known_cost"]) if "known_cost" in document else None
    if subtotal is not None and (cost is not None or subtotal == 0):
        _fail()
    return _Usage(TokenUsage(*counters), None if cost is None else _number(cost),
                  incomplete, subtotal)


def _reported(value: object) -> bool:
    """Whether a usage record says its cost came from the backend and none was calculated.

    nare marks `estimated` true when any part was calculated from prices. A record without
    the field (an older nare) does not say, so its cost is not taken as reported.
    """
    return isinstance(value, dict) and value.get("estimated") is False


def _cost(usd: float | None, reported: bool) -> SessionCost:
    """A reported amount, or unknown: a missing or calculated cost is never an amount."""
    return SessionCost(usd, "provider_reported") if usd is not None and reported else SessionCost()


def _envelope(document: dict[str, Any]) -> str:
    kind = _text(document["type"])
    # A terminal result has its own contract rather than an event envelope.
    if kind != "result":
        if not isinstance(document["text"], str):
            _fail()
        document["text"].encode("utf-8")
        _object(document["detail"])
        _text(document["timestamp"])
    return kind


def constrained_turns(stdout: bytes, mode: str | None, *, strict: bool = True) -> int:
    """Count nare's schema-constrained answer turns, which an unconstrained session never has.

    Strict decoding refuses a malformed record or one on a session that did not ask for the
    constraint. Tolerant counting, for evidence a failed session leaves, skips unreadable lines.
    """
    count = 0
    for line in stdout.split(b"\n"):
        if not line.strip():
            continue
        try:
            document = _json(line)
            if _envelope(document) != "progress" or "structured_output" not in document["detail"]:
                continue
            record = document["detail"]["structured_output"]
            # Additive fields are ignored, as nare's contract asks of callers.
            if (mode is None or not isinstance(record, dict) or not {
                    "mode", "tools_withheld"} <= set(record) or record["mode"] != mode
                    or type(record["tools_withheld"]) is not bool):
                _fail()
            count += 1
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            if strict:
                raise SessionProtocolError(
                    "Invalid constrained-answer evidence; inspect private capture.") from None
    return count


def require_sent_effort(session_document: bytes | None, effort: str | None) -> None:
    """Refuse a saved session that records another reasoning effort than the rail asked for.

    nare records what each invocation sent, null when nothing. A session file from before
    nare recorded it has no field and proves nothing either way.
    """
    if session_document is None:
        return
    try:
        saved = _json(session_document)
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise SessionProtocolError("Invalid saved session; inspect private capture.") from None
    if "effort" in saved and saved["effort"] != effort:
        raise SessionProtocolError("effort: saved session records another reasoning effort")


def _retry(document: dict[str, Any]) -> bool:
    """Whether an event is nare's record of one resent model request."""
    return document["type"] == "progress" and isinstance(document["detail"].get("retry"), dict)


class _CapacityRecord(NamedTuple):
    """What one event says about capacity: nothing, a queued refusal, or the route's limit."""

    queue_wait: float | None = None
    slot_wait: float | None = None
    limit: int | None = None


def _capacity_record(document: dict[str, Any]) -> _CapacityRecord:
    """Decode nare's capacity records strictly; any other event carries none.

    A queue record (`detail.capacity`) is written before nare sleeps and announces the wait.
    A limit record (`detail.capacity_limit`) carries the route's limit; with reason `slot`
    it reports a wait for a request slot that has already ended. A refused request was never
    dispatched, so neither record is a resend or a turn, and neither carries usage.
    """
    if document["type"] != "progress":
        return _CapacityRecord()
    detail = document["detail"]
    if "capacity" in detail:
        return _CapacityRecord(queue_wait=_number(_object(detail["capacity"])["wait"]))
    if "capacity_limit" in detail:
        record = _object(detail["capacity_limit"])
        limit = _integer(record["limit"], positive=True)
        waited = _number(record["waited"]) if record.get("reason") == "slot" else None
        return _CapacityRecord(slot_wait=waited, limit=limit)
    return _CapacityRecord()


class LiveEvent(NamedTuple):
    """What one streamed event contributes while a session is still running."""

    usage: TokenUsage | None = None
    resent: bool = False
    cost: SessionCost | None = None
    # Seconds nare announced it is about to wait on a queued capacity refusal.
    queue_wait: float | None = None
    # Seconds nare reports it waited for a request slot, after that wait ended.
    slot_wait: float | None = None
    # The adaptive limit a limit record carries.
    limit: int | None = None


def decode_live_event(line: bytes) -> LiveEvent:
    """One event's turn counters and cost, if it is a cost event, whether it is a resend,
    and what it says about capacity.

    A resent request has no cost event of its own: nare reports usage for completed replies
    only, so a retry never adds counters, and neither does a request a provider refused for
    capacity before dispatch. Other additive event types are ignored.
    """
    try:
        document = _json(line)
        kind = _envelope(document)
        if kind == "result":
            return LiveEvent()
        if kind != "cost":
            return LiveEvent(None, _retry(document), None, *_capacity_record(document))
        usage = _usage(document["detail"])
        return LiveEvent(usage.tokens, False, _cost(usage.cost, _reported(document["detail"])))
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise SessionProtocolError("Invalid nare event; inspect private capture.") from None


def decode_cost_event(line: bytes) -> TokenUsage | None:
    """Decode a single event's disjoint turn counters, ignoring additive event types."""
    return decode_live_event(line).usage


def interrupted_trace(first: _DecodedEvidence, original: tuple[Finding, ...],
                      stream: bytes) -> DecodedSession:
    """Keep only the checked answer. Interrupted repairs contribute receipts, never edits."""
    counters = first.usage.to_dict()
    for line in stream.split(b"\n"):
        if line.strip():
            usage = decode_cost_event(line)
            if usage is not None:
                for name, count in usage.to_dict().items():
                    counters[name] += count
    del counters["total"]
    return DecodedSession(
        first.session_id, first.status, first.stop_reason, first.exit_code,
        TokenUsage(**counters), original, True, first.budget_limit, True,
        first.nare_version, first.contract, first.turns)


# nare reports seconds rounded to milliseconds, so sums of its own records may differ from
# its totals by that rounding.
_SECONDS_TOLERANCE = 0.001


def _capacity(result: dict[str, Any], saved: dict[str, Any],
              baseline: CapacityUsage | None) -> CapacityUsage | None:
    """nare's capacity counters (2026.11.95+), apart from usage, turns and retries.

    The result line reports seconds rounded to milliseconds; the saved session keeps the
    unrounded totals, which must round to the same values. Absent fields are an older
    runtime, which reports none. Over a resumed session the counters only grow.
    """
    if "capacity_refusals" not in result and "capacity_limit" not in result:
        if any(name in saved for name in ("capacity_refusals", "capacity_wait",
                                          "capacity_limit", "capacity_slot_wait")):
            _fail()
        return None
    refusals, wait, limit, slot = 0, 0.0, None, 0.0
    if "capacity_refusals" in result or "capacity_wait_seconds" in result:
        refusals = _integer(result["capacity_refusals"])
        wait = _number(result["capacity_wait_seconds"])
        if ("capacity_refusals" in saved
                and (_integer(saved["capacity_refusals"]) != refusals
                     or round(_number(saved["capacity_wait"]), 3) != wait)):
            _fail()
    if "capacity_limit" in result or "capacity_slot_wait_seconds" in result:
        limit = result["capacity_limit"]
        if limit is not None:
            limit = _integer(limit, positive=True)
        slot = _number(result["capacity_slot_wait_seconds"])
        if "capacity_limit" in saved and (
                saved["capacity_limit"] != limit or type(saved["capacity_limit"]) is bool
                or round(_number(saved["capacity_slot_wait"]), 3) != slot):
            _fail()
    if baseline is not None and (refusals < baseline.refusals or wait < baseline.wait_seconds
                                 or slot < baseline.slot_wait_seconds):
        _fail()
    return CapacityUsage(refusals, wait, limit, slot)


# What nare says when a check command gave no verdict (nare 2026.11.102 contract text).
CHECK_FAILED = "check raised CheckCommandFailed: "


def citation_check_record(stdout: bytes) -> dict[str, Any]:
    """What the in-session citation check did in one finished stream (#130).

    ``corrections`` lists each correction nare made, in order: its kind (``domain`` for the
    check, ``schema`` or ``reads``), whether it was charged, and for a check correction the
    checker's error codes (Scrutare's own vocabulary; no schema message is kept, since one
    can name model text). ``outcome`` is ``passed`` or ``corrected`` for an accepted answer,
    ``refused`` when the budget ran out on a check refusal (``refusal`` holds its codes),
    ``reads_required`` when it ran out on an unread citation (cited reads), ``no_verdict``
    when the check command failed, and null when no answer reached the check or the budget
    ran out on a schema refusal. The stream must agree with nare's
    result, or the evidence is refused.
    """
    from scrutare.findings.citation_check import CODES

    records = [_json(line.encode("utf-8")) for line in stdout.decode("utf-8").split("\n")
               if line.strip()]
    if not records or records[-1].get("type") != "result":
        _fail()
    result = records[-1]
    corrections: list[dict[str, Any]] = []
    refusal: list[str] | None = None
    for record in records[:-1]:
        kind = _envelope(record)
        detail = record["detail"]
        found = detail.get("errors")
        named = [key for key in ("schema_correction", "read_correction") if key in detail]
        if kind == "progress" and named:
            granted = _object(detail[named[0]])
            entry: dict[str, Any] = {"kind": _text(granted["kind"]),
                                     "charged": granted["charged"]}
            # nare reports a read hold as a read correction, every other as a schema one.
            if (len(named) != 1 or type(entry["charged"]) is not bool
                    or (entry["kind"] == "reads") != (named[0] == "read_correction")
                    or entry["kind"] not in ("domain", "schema", "reads")):
                _fail()
            if entry["kind"] == "domain":
                if not isinstance(found, list) or not found:
                    _fail()
                entry["codes"] = list(dict.fromkeys(_text(_object(e)["code"]) for e in found))
                if any(code not in CODES for code in entry["codes"]):
                    _fail()
            corrections.append(entry)
        elif kind == "error" and isinstance(found, list) and found:
            codes = list(dict.fromkeys(_text(_object(e)["code"]) for e in found))
            ours = [code in CODES for code in codes]
            if any(ours) and not all(ours):
                _fail()
            refusal = codes if all(ours) else None
    listed = result.get("corrections", [])
    if not isinstance(listed, list) or [
            (_object(item)["kind"], item["charged"]) for item in listed] != [
            (entry["kind"], entry["charged"]) for entry in corrections]:
        _fail()
    status, stop, error = result["status"], result["stop_reason"], result["error"]
    outcome: str | None = None
    if status == "done" and result["output"] is not None:
        outcome = "corrected" if any(e["kind"] == "domain" for e in corrections) else "passed"
    elif status == "error" and stop == "schema_violation" and refusal is not None:
        outcome = "refused"
    elif status == "error" and stop is None and isinstance(error, str) and error.startswith(
            CHECK_FAILED):
        outcome = "no_verdict"
    elif status == "error" and stop == "reads_required":
        outcome = "reads_required"
    if outcome != "refused":
        refusal = None
    return {"outcome": outcome, "corrections": corrections, "refusal": refusal}


def capacity_events(stdout: bytes) -> CapacityUsage:
    """Capacity counters from streams that ended without nare's result, read tolerantly.

    Each queued refusal leaves a queue record, and each completed slot wait or change of the
    limit a limit record. Unreadable lines and malformed records are skipped, and so is a
    record whose seconds cannot be added to the sum so far: this runs outside the session's
    error handling and must not raise.
    """
    refusals, wait, limit, slot = 0, 0.0, None, 0.0
    for line in stdout.split(b"\n"):
        if not line.strip():
            continue
        try:
            document = _json(line)
            if _envelope(document) == "result":
                continue
            record = _capacity_record(document)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            continue
        if record.queue_wait is not None and math.isfinite(wait + record.queue_wait):
            refusals += 1
            wait += record.queue_wait
        if record.limit is not None and math.isfinite(slot + (record.slot_wait or 0.0)):
            limit = record.limit
            slot += record.slot_wait or 0.0
    return CapacityUsage(refusals, round(wait, 3), limit, round(slot, 3), "events")


def retry_events(stdout: bytes) -> tuple[int, float]:
    """Resent model requests in retained streams, with the seconds nare announced waiting.

    nare writes one `progress` record with `detail.retry` per resend, naming the wait it
    takes before the next attempt. Read tolerantly, like `capacity_events`: unreadable lines
    and malformed records are skipped, so this never raises. Seconds are rounded to
    milliseconds.
    """
    count, wait = 0, 0.0
    for line in stdout.split(b"\n"):
        if not line.strip():
            continue
        try:
            document = _json(line)
            if _envelope(document) == "result" or not _retry(document):
                continue
            seconds = _number(document["detail"]["retry"]["wait"])
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            continue
        if math.isfinite(wait + seconds):
            count += 1
            wait += seconds
    return count, round(wait, 3)


def request_timing_events(stdout: bytes) -> RequestTiming | None:
    """nare's per-request timing over retained streams: the sum of each result's sums.

    Each invocation's `result` line carries `request_timing`, its requests' timing summed;
    a session with a resumed correction turn has two. Read tolerantly, like `retry_events`:
    unreadable lines, other records and a malformed or absent field are skipped, so this
    never raises. Null when no result line carried the field (an older nare, or a session
    that ended without its result line).
    """
    blocks: list[RequestTiming | None] = []
    for line in stdout.split(b"\n"):
        if not line.strip():
            continue
        try:
            document = _json(line)
            if _envelope(document) != "result":
                continue
            blocks.append(RequestTiming.from_dict(document["request_timing"]))
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            continue
    return total_requests(blocks)


def _budget(value: object, expected_limit: int, usage: TokenUsage | None = None,
            cost: float | None = None) -> None:
    document = _object(value)
    if _integer(document["tokens"], positive=True) != expected_limit or "usd" in document:
        _fail()
    if usage is not None:
        if _integer(document["used_tokens"]) != usage.total:
            _fail()
        used_cost = document["used_usd"]
        if used_cost is not None:
            used_cost = _number(used_cost)
        if not _same_cost(used_cost, cost):
            _fail()


def _same_cost(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return left is right
    return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)


def _reconcile_usage(total: _Usage, turns: list[_Usage], baseline: _DecodedEvidence | None,
                     *, may_have_interrupted: bool) -> None:
    """Check all reported tokens and charges, including a resumed session's prior usage."""
    parts = turns if baseline is None else [baseline.receipt, *turns]
    summed = TokenUsage(*(sum(getattr(part.tokens, field) for part in parts)
                          for field in ("input", "output", "cache_read", "cache_write")))
    # An interrupted request adds no cost event. Even a later successful retry
    # leaves the total unknown. Missing token counts alone can still have a receipt.
    interrupted = may_have_interrupted and total.incomplete and total.cost is None
    if total.tokens != summed or total.incomplete != (
            interrupted or any(part.incomplete for part in parts)):
        _fail()
    known = sum(part.cost if part.cost is not None else part.known_cost or 0.0
                for part in parts)
    unknown = interrupted or any(part.cost is None for part in parts)
    if not _same_cost(total.cost, None if unknown else known):
        _fail()
    # Older releases omit subtotals even when only some turns have prices.
    if unknown and (total.incomplete or total.known_cost is not None):
        if not _same_cost(total.known_cost, known or None):
            _fail()


def _findings(
    value: object, persona: str, *, evidence_version: int = 1,
    expected_root: Path | None = None, candidate_namespace: str = "",
) -> tuple[Finding, ...]:
    document = _object(value)
    if set(document) != {"findings"} or not isinstance(document["findings"], list):
        _fail()
    from scrutare.findings.evidence import validate_evidence
    findings = []
    for index, item in enumerate(document["findings"]):
        identifier = sha256(f"{candidate_namespace}:{persona}:{index}".encode()).hexdigest()
        finding = parse_finding(_object(item), persona=persona, evidence_version=evidence_version,
                                candidate_id=identifier if evidence_version == 2 else None)
        if evidence_version == 2:
            if expected_root is None:
                _fail()
            assert expected_root is not None
            finding = validate_evidence(finding, expected_root)
        findings.append(finding)
    return tuple(findings)


def _decode_evidence(
    stdout: bytes, session_document: bytes | None, *, exit_code: int,
    expected_limit: int, expected_root: Path, baseline: _DecodedEvidence | None = None,
    tool_free: bool = False,
) -> _DecodedEvidence:
    """Reconcile fresh execution and saved evidence independently of the typed payload.

    With ``baseline``, the stream continues that session (a resumed, tool-free correction
    turn): nare's usage is cumulative, so the result equals the baseline plus this stream.
    """
    try:
        _integer(expected_limit, positive=True)
        if (type(exit_code) is not int or exit_code not in (0, 1, 2)
                or not isinstance(expected_root, Path) or not expected_root.is_absolute()):
            _fail()
        if exit_code == 2 and stdout == b"" and session_document is None:
            return _DecodedEvidence(None, None, None, 2, _Usage(TokenUsage(), None), False,
                                    expected_limit, False, None, None, None, None, None)
        if exit_code == 2 or session_document is None:
            _fail()
        assert session_document is not None
        records = [_json(line.encode("utf-8")) for line in stdout.decode("utf-8").split("\n")
                   if line.strip()]
        if not records or records[-1].get("type") != "result":
            _fail()
        turns: list[_Usage] = []
        for record in records[:-1]:
            kind = _envelope(record)
            if kind == "result":
                _fail()
            if kind == "cost":
                turns.append(_usage(record["detail"]))
        result = records[-1]
        identity = _text(result["session_id"])
        status = _text(result["status"])
        if {"done": 0, "blocked": 0, "error": 1}.get(status) != exit_code:
            _fail()
        stop = result["stop_reason"]
        if stop is not None:
            stop = _text(stop)
        contract = _integer(result["contract"], positive=True)
        if contract not in (1, 2, 3, 4):
            _fail()
        version = _text(result["nare"])
        count = _integer(result["turns"])
        questions = result["questions"]
        if not isinstance(questions, list) or any(not isinstance(q, str) for q in questions):
            _fail()
        error = result["error"]
        if error is not None and not isinstance(error, str):
            _fail()
        total = _usage(result["usage"])
        resent = sum(_retry(record) for record in records[:-1])
        _reconcile_usage(total, turns, baseline,
                         may_have_interrupted=status == "error" or resent > 0)
        _budget(result["budget"], expected_limit, total.tokens, total.cost)
        for record in records[:-1]:
            if record["type"] == "error":
                detail = record["detail"]
                if "budget" in detail or "usage" in detail:
                    if not total.agrees_with(_usage(detail["usage"])):
                        _fail()
                    _budget(detail["budget"], expected_limit, total.tokens, total.cost)
        # Each resend leaves one retry event, and nare counts them over the session's life.
        retries = result.get("retries")
        if retries is None:
            if resent:
                _fail()
        elif _integer(retries) != resent + ((baseline.retries or 0) if baseline else 0):
            _fail()
        output = result["output"]
        if output is None and status == "done":
            _fail()
        saved = _json(session_document)
        # Capacity: nare's result against its saved session, then the stream's own records
        # against both. A queued refusal leaves one queue record and a completed slot wait
        # one limit record, counted apart from resends, turns and usage, and cumulative
        # over a resumed turn.
        capacity = _capacity(result, saved, None if baseline is None else baseline.capacity)
        found = [_capacity_record(record) for record in records[:-1]]
        waits = [record.queue_wait for record in found if record.queue_wait is not None]
        queue_seconds = sum(waits) + (baseline.queue_seconds if baseline else 0.0)
        slot_seconds = (sum(record.slot_wait or 0.0 for record in found)
                        + (baseline.slot_seconds if baseline else 0.0))
        limited = any(record.limit is not None for record in found)
        if capacity is None:
            # A runtime that reports no counters cannot have queued or limited anything.
            if waits or limited:
                _fail()
        else:
            before = (baseline.capacity.refusals
                      if baseline is not None and baseline.capacity is not None else 0)
            if (capacity.refusals != len(waits) + before
                    or abs(capacity.wait_seconds - queue_seconds) > _SECONDS_TOLERANCE
                    or abs(capacity.slot_wait_seconds - slot_seconds) > _SECONDS_TOLERANCE
                    or (limited and capacity.limit is None)):
                _fail()
        if "retries" in saved and _integer(saved["retries"]) != (retries or 0):
            _fail()
        if (_text(saved["id"]) != identity or _text(saved["status"]) != status
                or saved["stop_reason"] != stop
                or _integer(saved["contract"], positive=True) != contract
                or _text(saved["nare"]) != version or saved["output"] != output):
            _fail()
        if not total.agrees_with(_usage(saved["usage"])):
            _fail()
        _budget(saved["budget"], expected_limit)
        policy = _object(saved["policy"])
        # Corrections and standalone regression proposals have no tools.
        if (policy["tools"] != ([] if baseline is not None or tool_free else ["read"])
                or policy["root"] != str(expected_root)):
            _fail()
        if tool_free and (count != len(turns) or any(r["type"] == "tool_use" for r in records)):
            _fail()
        if "turns" in saved and _integer(saved["turns"]) != count:
            _fail()
        # --max-turns 1 allows one correction. Newer nare can then make one
        # accounted, tool-free summary request, retaining error/max_turns. Its
        # output is never a successful correction; every completed turn must
        # have its own cost event and remain within this session's budget.
        max_correction_turns = 2 if status == "error" and stop == "max_turns" else 1
        if baseline is not None and (
                identity != baseline.session_id or version != baseline.nare_version
                or contract != baseline.contract or baseline.turns is None
                or not baseline.turns <= count <= baseline.turns + max_correction_turns
                or count - baseline.turns != len(turns)):
            _fail()
        if (baseline is not None and len(turns) == 2
                and baseline.usage.total + turns[0].tokens.total >= expected_limit):
            # Nare checks cumulative usage before admitting its summary; only
            # the final admitted request may cross the ceiling.
            _fail()
        return _DecodedEvidence(identity, status, stop, exit_code, total,
                                output is not None, expected_limit,
                                (status == "error" and stop == "budget")
                                or total.tokens.total > expected_limit,
                                version, contract, count, output, saved["output"],
                                cut_off_at_max_tokens(records[:-1], status, stop),
                                retries, _reported(result["usage"]), capacity,
                                queue_seconds, slot_seconds, verified_reads(records, saved))
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise SessionProtocolError(
            "Session evidence is invalid or inconsistent; inspect private capture."
        ) from None


def decode_session(
    stdout: bytes, session_document: bytes | None, *, persona: str, exit_code: int,
    expected_limit: int, expected_root: Path,
    descriptor: DebateInput | AssessmentInput | None = None,
    evidence_version: int = 1, candidate_namespace: str = "",
    discard_cut_off: bool = False, offer_citation_correction: bool = False,
    protocol_context: ProtocolContext | None = None, trace_policy: VerdictSettings | None = None,
    match_lines: bool = False, match_deleted_lines: bool = False,
    match_blank_lines: bool = False, match_off_patch_lines: bool = False,
    match_corrected_lines: bool = False,
    match_deleted_blocks: bool = False,
    baseline: _DecodedEvidence | None = None, recorded_root: Path | None = None,
) -> DecodedSession:
    """Reconcile fresh findings evidence, attributing candidates only to the caller.

    With ``discard_cut_off`` (a rail with an output cap), a session whose last turn was cut
    off at max_tokens yields no answer: whatever document nare kept is not parsed or
    validated.

    With ``offer_citation_correction`` (opt-in discovery), a finished answer within its
    budget whose only refusals are correctable citation defects raises
    CitationCorrectionOffered instead of failing; every other outcome is unchanged.
    """
    try:
        if (not isinstance(persona, str)
                or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", persona)):
            _fail()
        evidence = _decode_evidence(stdout, session_document, exit_code=exit_code,
                                    expected_limit=expected_limit, baseline=baseline,
                                    expected_root=recorded_root or expected_root)
        parser = (descriptor.parse_output if descriptor is not None
                  else lambda value: _findings(value, persona, evidence_version=evidence_version,
                                             expected_root=expected_root,
                                             candidate_namespace=candidate_namespace))
        discarded = discard_cut_off and evidence.cut_off
        try:
            findings = () if evidence.output is None or discarded else parser(evidence.output)
        except (ValueError, TypeError, KeyError) as error:
            if (protocol_context is not None and evidence.status == "done" and not discarded
                    and evidence.usage.total < expected_limit):
                from scrutare.findings.protocol_correction import protocol_defects
                protocol_found = protocol_defects(evidence.output, expected_root, protocol_context)
                if protocol_found is not None:
                    # Both saved and streamed documents must have the same typed semantics,
                    # including at refused fields (JSON bool/int equality is insufficient).
                    if json.dumps(evidence.output, sort_keys=True) != json.dumps(
                            evidence.saved_output, sort_keys=True):
                        _fail()
                    raise ProtocolCorrectionOffered(
                        protocol_found,
                        "citation_validation" if isinstance(error, CitationValidationError)
                        else "protocol",
                        error.reason if isinstance(error, CitationValidationError) else None,
                        evidence, protocol_context) from None
            # nare refuses to start a turn once usage reaches the limit, so a session with no
            # budget left is never offered one.
            if (offer_citation_correction and descriptor is None and evidence_version == 2
                    and evidence.status == "done" and not discarded
                    and evidence.usage.total < expected_limit):
                defects = citation_defects(evidence.output, expected_root, parse=parser)
                if defects is not None:
                    refused = isinstance(error, CitationValidationError)
                    raise CitationCorrectionOffered(
                        defects, "citation_validation" if refused else "protocol",
                        error.reason if isinstance(error, CitationValidationError) else None,
                        evidence) from None
            raise
        # Validate saved semantics independently: bool/int equality can conceal corruption.
        if evidence.saved_output is not None and not discarded:
            parser(evidence.saved_output)
        if (trace_policy is not None and descriptor is None and evidence_version == 2
                and evidence.status == "done" and evidence.stop_reason == "end_turn"
                and not discarded and evidence.usage.total < expected_limit):
            if match_lines:
                findings = match_trace_lines(findings, trace_policy, expected_root,
                                             match_deleted_lines=match_deleted_lines,
                                             match_deleted_blocks=match_deleted_blocks,
                                             match_off_patch_lines=match_off_patch_lines)
            weak = trace_defects(findings, trace_policy)
            if weak:
                raise TraceCorrectionOffered(
                    weak, evidence, findings, root=expected_root,
                    require_statement_quotes=trace_policy.require_statement_quotes,
                    match_blank_lines=match_blank_lines,
                    match_off_patch_lines=match_off_patch_lines,
                    match_corrected_lines=match_corrected_lines)
        return DecodedSession(
            evidence.session_id, evidence.status, evidence.stop_reason, evidence.exit_code,
            evidence.usage, findings, evidence.output_available and not discarded,
            evidence.budget_limit,
            evidence.partial, evidence.nare_version, evidence.contract, evidence.turns,
            evidence.cut_off, evidence.retries, evidence.session_cost, evidence.capacity,
        )
    except CitationValidationError:
        raise
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise SessionProtocolError(
            "Session evidence is invalid or inconsistent; inspect private capture."
        ) from None


def decode_citation_correction(
    stdout: bytes, session_document: bytes | None, *,
    offered: CitationCorrectionOffered | ProtocolCorrectionOffered | TraceCorrectionOffered,
    persona: str, exit_code: int, expected_limit: int, expected_root: Path,
    candidate_namespace: str = "", discard_cut_off: bool = False,
) -> DecodedSession:
    """Reconcile a resumed correction turn and validate the corrected answer as before.

    A correction that ended without an answer (nare not done, or cut off at the cap)
    yields no findings. Otherwise the corrected answer is the original document with the
    model's values in exactly the named citations; its refusal raises CitationValidationError
    or FindingError, exactly as an uncorrected answer's would.
    """
    try:
        if (not isinstance(persona, str)
                or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", persona)):
            _fail()
        first = offered.evidence
        evidence = _decode_evidence(stdout, session_document, exit_code=exit_code,
                                    expected_limit=expected_limit, expected_root=expected_root,
                                    baseline=first)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise SessionProtocolError(
            "Session evidence is invalid or inconsistent; inspect private capture."
        ) from None
    # A correction run that never started reported nothing; the session's usage stands.
    usage = first.usage if evidence.status is None else evidence.usage
    cost = first.session_cost if evidence.status is None else evidence.session_cost
    capacity = first.capacity if evidence.status is None else evidence.capacity
    answered = evidence.status == "done" and not (discard_cut_off and evidence.cut_off)
    findings: tuple[Finding, ...] = ()
    if (isinstance(offered, ProtocolCorrectionOffered)
            and evidence.status in ("done", "blocked") and evidence.stop_reason == "budget"
            and not evidence.partial):
        raise SessionProtocolError("protocol correction: invalid native terminal state")
    if isinstance(offered, TraceCorrectionOffered):
        # Never replace a usable, nonblocking claim with an empty answer. A rejected
        # repair still incurs the resumed turn's full usage and goes to human review.
        findings = offered.original
        if answered:
            try:
                findings = offered.request.resolve(
                    offered.original, offered.defects, evidence.output, evidence.saved_output,
                    expected_root, strict=offered.require_statement_quotes,
                    match_blank_lines=offered.match_blank_lines,
                    match_off_patch_lines=offered.match_off_patch_lines, reads=offered.reads)
            except FindingError:
                pass
    elif answered:
        try:
            if isinstance(offered, ProtocolCorrectionOffered):
                assert isinstance(offered, ProtocolCorrectionOffered)
                findings = offered.context.parse(evidence.output, expected_root, persona,
                                                  candidate_namespace)
                offered.context.parse(evidence.saved_output, expected_root, persona,
                                       candidate_namespace)
                return DecodedSession(
                    evidence.session_id, evidence.status, evidence.stop_reason, evidence.exit_code,
                    usage, findings, answered, evidence.budget_limit, evidence.partial,
                    evidence.nare_version, evidence.contract, evidence.turns, evidence.cut_off,
                    evidence.retries, cost, capacity)
            corrected = apply_citation_correction(first.output, offered.defects, evidence.output)
            findings = _findings(corrected, persona, evidence_version=2,
                                 expected_root=expected_root,
                                 candidate_namespace=candidate_namespace)
            # Validate saved semantics independently: bool/int equality can conceal corruption.
            _findings(apply_citation_correction(first.saved_output, offered.defects,
                                                evidence.saved_output),
                      persona, evidence_version=2, expected_root=expected_root,
                      candidate_namespace=candidate_namespace)
        except (CitationValidationError, FindingError):
            raise
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise FindingError("citation correction: corrected answer is invalid") from None
    return DecodedSession(
        evidence.session_id, evidence.status, evidence.stop_reason, evidence.exit_code,
        usage, findings, answered, evidence.budget_limit, evidence.partial,
        evidence.nare_version, evidence.contract, evidence.turns, evidence.cut_off,
        evidence.retries, cost, capacity,
    )


def decode_reanchor_session(
    stdout: bytes, session_document: bytes | None, *, descriptor: PersonaReanchorInput,
    exit_code: int, expected_limit: int, discard_cut_off: bool = False,
) -> DecodedReanchorSession:
    """Reconcile fresh anchor-only evidence against the descriptor's exact originals."""
    try:
        if not isinstance(descriptor, PersonaReanchorInput):
            _fail()
        descriptor.__post_init__()
        evidence = _decode_evidence(
            stdout, session_document, exit_code=exit_code, expected_limit=expected_limit,
            expected_root=descriptor.inputs.root,
        )
        discarded = discard_cut_off and evidence.cut_off
        corrections = () if evidence.output is None or discarded else parse_reanchor_output(
            evidence.output, descriptor.requests,
        )
        if evidence.saved_output is not None and not discarded:
            parse_reanchor_output(evidence.saved_output, descriptor.requests)
        return DecodedReanchorSession(
            evidence.session_id, evidence.status, evidence.stop_reason, evidence.exit_code,
            evidence.usage, corrections, evidence.output_available and not discarded,
            evidence.budget_limit,
            evidence.partial, evidence.nare_version, evidence.contract, evidence.turns,
            evidence.cut_off, evidence.retries, evidence.session_cost, evidence.capacity,
        )
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise SessionProtocolError(
            "Session evidence is invalid or inconsistent; inspect private capture."
        ) from None
