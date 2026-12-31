"""Immutable configuration settings and YAML loading."""

import copy
import math
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from scrutare.personas.definition import PersonaDefinition as PersonaDefinition
from scrutare.personas.names import DEFAULT_PERSONA_NAMES, SELECTABLE_PERSONA_NAMES
from scrutare.profiles import PROFILES, RAIL_PREFIX, profile_values

Strategy = Literal["panel", "iterative", "debate"]
STRATEGIES: tuple[Strategy, ...] = ("panel", "iterative", "debate")
Provider = Literal["anthropic", "openai"]
StructuredOutput = Literal["json_schema", "json_object", "tool_call"]
STRUCTURED_OUTPUT_MODES: tuple[StructuredOutput, ...] = ("json_schema", "json_object", "tool_call")
# Answer encodings nare offers on its openai rail only (nare 2026.11.107).
OPENAI_STRUCTURED_OUTPUT_MODES: tuple[StructuredOutput, ...] = ("json_object", "tool_call")
Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORT_LEVELS: tuple[Effort, ...] = ("low", "medium", "high", "xhigh", "max")
# Longest wait between one request's resends when a rail opts in to request retries and
# sets no bound of its own. Passed explicitly, so a nare default never decides it.
REQUEST_RETRY_SECONDS = 60
# Most resends of one request a rail may ask for. nare itself takes any nonnegative count;
# past a handful the waits between resends already exceed any sensible bound.
REQUEST_RETRIES_MAX = 10
# Most cut-off replies (output cap or repetition) one nare invocation may correct when a rail
# opts in. Each correction is another full reply at the output cap, so the cap stays small.
MAX_CUTOFFS_MAX = 3
# Seconds one nare session may run when the configuration names no bound, and the most it
# may name: the App's longest job deadline, so no session can outlive every deadline.
SESSION_TIMEOUT_SECONDS = 600.0
SESSION_TIMEOUT_MAX_SECONDS = 21600
# Opt-in rail fields in recorded order. Each stays out of every record until a rail sets it.
RAIL_OPTIONS = ("structured_output", "max_output_tokens", "proxy_num_retries",
                "request_retries", "request_retry_seconds", "cache_breakpoints", "effort",
                "max_cutoffs")
PostMode = Literal["review", "comment"]
InlineComments = Literal["all", "blocking"]
Category = Literal["correctness", "security", "regression", "style", "consistency", "docs"]
CATEGORIES: tuple[Category, ...] = (
    "correctness",
    "security",
    "regression",
    "style",
    "consistency",
    "docs",
)


class ConfigError(ValueError):
    """An invalid configuration with a safe field-path diagnostic."""


@dataclass(frozen=True)
class RoundSettings:
    max: int = 3


# The share of a session's token budget at which nare (2026.12.1 and later) makes its next
# turn the final answer turn, tools disabled, so a persona near its budget answers with what
# it found instead of stopping with nothing (#194). nare's own command-line default, sent
# explicitly so a later default change cannot move it.
BUDGET_WRAPUP = 0.85


@dataclass(frozen=True)
class BudgetSettings:
    per_persona_tokens: int = 100000
    review_max_tokens: int = 500000
    # The final answer turn's share of each session budget, or None for no final turn.
    wrapup: float | None = BUDGET_WRAPUP

    def record(self) -> dict[str, Any]:
        """The normalized record; the share appears only when it differs from the default."""
        result: dict[str, Any] = {"per_persona_tokens": self.per_persona_tokens,
                                  "review_max_tokens": self.review_max_tokens}
        if self.wrapup != BUDGET_WRAPUP:
            result["wrapup"] = False if self.wrapup is None else self.wrapup
        return result


# With repository context on, a persona reads related files as well as the diff, and every
# turn re-reads the growing transcript. nare's budget counts those cache reads in full, so the
# plain defaults ran out on ordinary pull requests. Unset budgets scale by this factor then.
CONTEXT_BUDGET_FACTOR = 3


def default_budgets(context_enabled: bool) -> BudgetSettings:
    """The budgets a configuration gets for fields it leaves unset."""
    plain = BudgetSettings()
    if not context_enabled:
        return plain
    return BudgetSettings(plain.per_persona_tokens * CONTEXT_BUDGET_FACTOR,
                          plain.review_max_tokens * CONTEXT_BUDGET_FACTOR)


@dataclass(frozen=True)
class ModelRail:
    provider: Provider
    base_url: str | None
    model: str
    # Opt-in answer encoding (json_schema, or json_object and tool_call on openai), sent where
    # the inspected nare advertises that mode for the rail's provider.
    structured_output: StructuredOutput | None = None
    # Opt-in per-request output token cap, passed to nare as --max-tokens on every request.
    max_output_tokens: int | None = None
    proxy_num_retries: int | None = None
    # Opt-in resends of one model request after a transient failure (nare --request-retries).
    # Unset keeps the pinned 0: the first transient failure ends the session.
    request_retries: int | None = None
    # Longest wait between one request's resends; only with request_retries above 0.
    request_retry_seconds: int | float | None = None
    # Opt-in prompt-cache breakpoints on the openai rail (nare --cache-breakpoints).
    cache_breakpoints: bool | None = None
    # Opt-in reasoning effort (nare --effort).
    effort: Effort | None = None
    # Opt-in corrections of replies cut off at the output cap or by repetition, per nare
    # invocation (nare --max-cutoffs). Unset keeps the pinned 0: the first cut ends the session.
    max_cutoffs: int | None = None

    def __post_init__(self) -> None:
        _structured_output(self.structured_output, self.provider, "structured_output")
        _max_output_tokens(self.max_output_tokens, "max_output_tokens")
        _proxy_num_retries(self.proxy_num_retries, self.provider, "proxy_num_retries")
        _request_retries(self.request_retries, "request_retries")
        _request_retry_seconds(self.request_retry_seconds, self.request_retries,
                               "request_retry_seconds")
        _cache_breakpoints(self.cache_breakpoints, self.provider, "cache_breakpoints")
        _effort(self.effort, "effort")
        _max_cutoffs(self.max_cutoffs, "max_cutoffs")

    def record(self, **explicit: bool) -> dict[str, Any]:
        """The rail as recorded; each opt-in field appears only when it is set or requested."""
        record: dict[str, Any] = {"provider": self.provider, "base_url": self.base_url,
                                  "model": self.model}
        for name in RAIL_OPTIONS:
            if explicit.get(name) or getattr(self, name) is not None:
                record[name] = getattr(self, name)
        return record


CapacityMode = Literal["off", "fixed", "adaptive"]
CAPACITY_MODES: tuple[CapacityMode, ...] = ("off", "fixed", "adaptive")
_CAPACITY_VALUES = ("wait_seconds", "refusals", "ceiling", "floor", "quiet_seconds")
_CAPACITY_FIELDS: dict[str, tuple[str, ...]] = {
    "off": (), "fixed": ("wait_seconds", "refusals"), "adaptive": _CAPACITY_VALUES}
# The most each value may be, with the unit its refusal names. The wait also bounds how far
# queueing can move a session's deadline. nare itself accepts more in every case.
CAPACITY_BOUNDS = {"wait_seconds": 3600, "refusals": 1000, "ceiling": 64, "quiet_seconds": 3600}
_CAPACITY_UNITS = {"wait_seconds": "seconds", "refusals": "queued refusals",
                   "ceiling": "requests in flight", "quiet_seconds": "seconds"}


@dataclass(frozen=True)
class CapacitySettings:
    """Opt-in nare capacity queueing on openai rails; ``off`` changes nothing.

    ``fixed`` waits out a provider capacity refusal and resends the same request.
    ``adaptive`` also shares one in-flight limit among the sessions of a review run.
    Every value a mode uses is explicit: Scrutare inherits none of nare's defaults.
    """

    mode: CapacityMode = "off"
    # Most seconds one request may spend queued, and most refusals one nare invocation
    # queues (a resumed correction turn is its own invocation).
    wait_seconds: int | float | None = None
    refusals: int | None = None
    # Adaptive only: the limit's bounds, and the seconds without a refusal before it rises.
    ceiling: int | None = None
    floor: int | None = None
    quiet_seconds: int | float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, str) or self.mode not in CAPACITY_MODES:
            raise ConfigError(f"models.capacity.mode: expected one of {', '.join(CAPACITY_MODES)}")
        used = _CAPACITY_FIELDS[self.mode]
        for name in _CAPACITY_VALUES:
            value = getattr(self, name)
            path = f"models.capacity.{name}"
            if name not in used:
                if value is not None:
                    raise ConfigError(f"{path}: not used by mode {self.mode}")
                continue
            if name in ("wait_seconds", "quiet_seconds"):
                if (type(value) not in (int, float) or not math.isfinite(value)
                        or value <= 0):
                    raise ConfigError(f"{path}: expected a positive finite number")
            elif type(value) is not int or value <= 0:
                raise ConfigError(f"{path}: expected a positive integer")
            if name in CAPACITY_BOUNDS and value > CAPACITY_BOUNDS[name]:
                raise ConfigError(f"{path}: expected at most {CAPACITY_BOUNDS[name]} "
                                  f"{_CAPACITY_UNITS[name]}")
        if self.mode == "adaptive":
            assert self.floor is not None and self.ceiling is not None
            if self.floor > self.ceiling:
                raise ConfigError("models.capacity.floor: must not exceed ceiling")

    def record(self) -> dict[str, Any]:
        return {"mode": self.mode, **{name: getattr(self, name)
                                      for name in _CAPACITY_FIELDS[self.mode]}}


# Seconds one preflight check may take when the block names none, and the most it may name.
PREFLIGHT_TIMEOUT_SECONDS = 30
PREFLIGHT_MAX_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class PreflightSettings:
    """Opt-in checks that each rail's route answers before a review claims anything.

    ``route`` asks an openai rail's ``base_url`` for ``GET /models`` and requires the
    configured model in the answer; it is not a model request. ``request`` sends one tiny
    schema-bound request through nare with the rail's own options, which is a model call.
    Both off (the default) changes nothing and is never recorded.
    """

    route: bool = False
    request: bool = False
    timeout_seconds: int | float | None = None

    def __post_init__(self) -> None:
        for name in ("route", "request"):
            if type(getattr(self, name)) is not bool:
                raise ConfigError(f"models.preflight.{name}: expected a boolean")
        seconds = self.timeout_seconds
        if seconds is None:
            if self.enabled:
                # Explicit once enabled, so equal settings record and compare equal.
                object.__setattr__(self, "timeout_seconds", PREFLIGHT_TIMEOUT_SECONDS)
            return
        if not self.enabled:
            raise ConfigError("models.preflight.timeout_seconds: requires route or request")
        if (type(seconds) not in (int, float) or not math.isfinite(seconds)
                or seconds <= 0):
            raise ConfigError("models.preflight.timeout_seconds: expected a positive finite "
                              "number")
        if seconds > PREFLIGHT_MAX_TIMEOUT_SECONDS:
            raise ConfigError("models.preflight.timeout_seconds: expected at most "
                              f"{PREFLIGHT_MAX_TIMEOUT_SECONDS} seconds")

    @property
    def enabled(self) -> bool:
        return self.route or self.request

    @property
    def seconds(self) -> float:
        """The bound each check runs under."""
        return float(PREFLIGHT_TIMEOUT_SECONDS if self.timeout_seconds is None
                     else self.timeout_seconds)

    def record(self) -> dict[str, Any]:
        return {"route": self.route, "request": self.request,
                "timeout_seconds": self.timeout_seconds}


@dataclass(frozen=True)
class ModelSettings:
    default: ModelRail
    overrides: tuple[tuple[str, ModelRail], ...] = ()
    capacity: CapacitySettings = CapacitySettings()
    preflight: PreflightSettings = PreflightSettings()
    # Opt-in bound on each nare session of the review, in seconds; unset keeps 600.
    session_timeout_seconds: int | float | None = None
    session_wrapup_seconds: int | float | None = None
    session_wrapup_turns: int | None = None
    reserve_final_turn: bool = False
    enforce_wrapup_seconds: bool = False

    def __post_init__(self) -> None:
        seconds = self.session_timeout_seconds
        if seconds is not None and (type(seconds) not in (int, float)
                                    or not math.isfinite(seconds) or seconds <= 0):
            raise ConfigError("models.session_timeout_seconds: expected a positive finite "
                              "number or null")
        if seconds is not None and seconds > SESSION_TIMEOUT_MAX_SECONDS:
            raise ConfigError("models.session_timeout_seconds: expected at most "
                              f"{SESSION_TIMEOUT_MAX_SECONDS} seconds")
        soft = self.session_wrapup_seconds
        if soft is not None and (type(soft) not in (int, float)
                                 or not 0 < soft < self.session_seconds):
            raise ConfigError("models.session_wrapup_seconds: expected a positive number "
                              "below the session timeout or null")
        turns = self.session_wrapup_turns
        if turns is not None and (type(turns) is not int or turns < 1):
            raise ConfigError("models.session_wrapup_turns: expected a positive integer or null")
        if type(self.reserve_final_turn) is not bool:
            raise ConfigError("models.reserve_final_turn: expected a boolean")
        if self.reserve_final_turn and (turns is None or turns < 2):
            raise ConfigError("models.reserve_final_turn: requires session_wrapup_turns >= 2")
        if type(self.enforce_wrapup_seconds) is not bool:
            raise ConfigError("models.enforce_wrapup_seconds: expected a boolean")
        if self.enforce_wrapup_seconds and soft is None:
            raise ConfigError("models.enforce_wrapup_seconds: requires session_wrapup_seconds")

    @property
    def read_turn_limit(self) -> int | None:
        """Turn whose next read request hands off to the tool-free answer."""
        turns = self.session_wrapup_turns
        return turns - 1 if self.reserve_final_turn and turns is not None else turns

    @property
    def session_seconds(self) -> float:
        """The bound each session of the review runs under."""
        return float(SESSION_TIMEOUT_SECONDS if self.session_timeout_seconds is None
                     else self.session_timeout_seconds)

    def wrapup_after(self, timeout: float) -> float | None:
        """A shorter session (such as a batch) keeps the same fraction for answering."""
        if self.session_wrapup_seconds is None:
            return None
        return self.session_wrapup_seconds * min(1.0, timeout / self.session_seconds)

    def for_persona(self, name: str) -> ModelRail:
        return next((rail for persona, rail in self.overrides if persona == name), self.default)

    @property
    def rails(self) -> tuple[ModelRail, ...]:
        return (self.default, *(rail for _, rail in self.overrides))

    @property
    def structured_output(self) -> bool:
        """Whether any rail opts in; then every rail records the field explicitly."""
        return any(rail.structured_output is not None for rail in self.rails)

    @property
    def caps_output(self) -> bool:
        """Whether any rail caps its output; then every rail records the field explicitly."""
        return any(rail.max_output_tokens is not None for rail in self.rails)

    def rail_record(self, rail: ModelRail, explicit: tuple[str, ...] = ()) -> dict[str, Any]:
        """One rail recorded with every opt-in field any rail of these settings uses.

        ``explicit`` names fields recorded on every rail even where none sets them: a
        profile's fields, so that a cleared value is not filled again when parsed back.
        """
        return rail.record(**{name: name in explicit or any(getattr(other, name) is not None
                                                            for other in self.rails)
                              for name in RAIL_OPTIONS})

    def record(self, explicit: tuple[str, ...] = (), *,
               preflight: bool = False) -> dict[str, Any]:
        return {"default": self.rail_record(self.default, explicit),
                "overrides": {name: self.rail_record(rail, explicit)
                              for name, rail in self.overrides},
                # Off is never recorded, so configurations without it keep their bytes.
                **({"capacity": self.capacity.record()}
                   if self.capacity.mode != "off" else {}),
                **({"preflight": self.preflight.record()}
                   if self.preflight.enabled or preflight else {}),
                # Unset is never recorded, so configurations without it keep their bytes.
                **({"session_timeout_seconds": self.session_timeout_seconds}
                   if self.session_timeout_seconds is not None else {}),
                **({"session_wrapup_seconds": self.session_wrapup_seconds}
                   if self.session_wrapup_seconds is not None else {}),
                **({"session_wrapup_turns": self.session_wrapup_turns}
                   if self.session_wrapup_turns is not None else {}),
                **({"reserve_final_turn": True} if self.reserve_final_turn else {}),
                **({"enforce_wrapup_seconds": True} if self.enforce_wrapup_seconds else {})}


@dataclass(frozen=True)
class VerdictSettings:
    blocking_categories: tuple[Category, ...] = ("correctness", "security", "regression")
    advisory_categories: tuple[Category, ...] = ("style", "consistency", "docs")
    require_anchor_evidence: bool = False
    require_failure_path: bool = False
    require_statement_quotes: bool = False
    escalate_dropped_blockers: bool = False
    require_verified_examples: bool = False

    def __post_init__(self) -> None:
        if type(self.require_anchor_evidence) is not bool:
            raise ConfigError("verdict.require_anchor_evidence: expected boolean")
        if type(self.require_failure_path) is not bool:
            raise ConfigError("verdict.require_failure_path: expected boolean")
        if self.require_failure_path and not self.require_anchor_evidence:
            raise ConfigError("verdict.require_failure_path: requires require_anchor_evidence")
        if type(self.require_statement_quotes) is not bool:
            raise ConfigError("verdict.require_statement_quotes: expected boolean")
        if self.require_statement_quotes and not self.require_failure_path:
            raise ConfigError("verdict.require_statement_quotes: requires require_failure_path")
        if type(self.require_verified_examples) is not bool:
            raise ConfigError("verdict.require_verified_examples: expected boolean")
        if self.require_verified_examples and not self.require_statement_quotes:
            raise ConfigError("verdict.require_verified_examples: "
                              "requires require_statement_quotes")
        if type(self.escalate_dropped_blockers) is not bool:
            raise ConfigError("verdict.escalate_dropped_blockers: expected boolean")
        if self.escalate_dropped_blockers and not self.require_anchor_evidence:
            raise ConfigError("verdict.escalate_dropped_blockers: requires require_anchor_evidence")
        blocking = _categories(self.blocking_categories, "verdict.blocking_categories")
        advisory = _categories(self.advisory_categories, "verdict.advisory_categories")
        if set(blocking) & set(advisory):
            raise ConfigError(
                "verdict: blocking_categories and advisory_categories must not overlap"
            )
        missing = set(CATEGORIES) - set(blocking) - set(advisory)
        if missing:
            raise ConfigError(f"verdict: category partition missing: {', '.join(sorted(missing))}")
        object.__setattr__(self, "blocking_categories", blocking)
        object.__setattr__(self, "advisory_categories", advisory)

    def record(self) -> dict[str, Any]:
        return {"blocking_categories": list(self.blocking_categories),
                "advisory_categories": list(self.advisory_categories),
                **({"require_anchor_evidence": True} if self.require_anchor_evidence else {}),
                **({"require_failure_path": True} if self.require_failure_path else {}),
                **({"require_statement_quotes": True} if self.require_statement_quotes else {}),
                **({"require_verified_examples": True} if self.require_verified_examples else {}),
                **({"escalate_dropped_blockers": True} if self.escalate_dropped_blockers else {})}


# Files that are most of a diff's lines and carry almost nothing to review. Each lock file's
# manifest (package.json, Gemfile, go.mod and so on) is not here, so a version bump is still
# reviewed. An explicit github.paths.exclude replaces this whole list.
DEFAULT_EXCLUDE: tuple[str, ...] = (
    "docs/**", "*.md",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Gemfile.lock", "poetry.lock",
    "uv.lock", "Cargo.lock", "go.sum",
    "**/vendor/**", "**/node_modules/**",
    "*.min.js", "*.min.css", "*.snap",
)
# The documentation patterns among the defaults. With github.paths.review_docs_with_code, a
# file these alone exclude is reviewed when the same change has code to review (#169).
DOCS_PATTERNS: tuple[str, ...] = ("docs/**", "*.md")


@dataclass(frozen=True)
class PathSettings:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = DEFAULT_EXCLUDE
    # Also leave out files the head's root .gitattributes marks linguist-generated.
    exclude_generated: bool = True
    # Review a file that only DOCS_PATTERNS exclude when another changed file is reviewed.
    # A configuration that leaves github.paths.exclude unset turns this on; an explicit list
    # keeps it off unless the file sets it. Recorded only when on, so earlier records and
    # explicit lists keep their bytes and meaning.
    review_docs_with_code: bool = False

    def __post_init__(self) -> None:
        if type(self.exclude_generated) is not bool:
            raise ConfigError("github.paths.exclude_generated: expected a boolean")
        if type(self.review_docs_with_code) is not bool:
            raise ConfigError("github.paths.review_docs_with_code: expected a boolean")


DEFAULT_CHECKS_TIMEOUT = 3600
MAX_CHECKS_TIMEOUT = 86400
MAX_REQUIRED_CHECKS = 20
MAX_CHECK_NAME = 200
MAX_QUIET_SECONDS = 3600


@dataclass(frozen=True)
class GitHubSettings:
    post_mode: PostMode = "comment"
    human_reviewers: tuple[str, ...] = ()
    paths: PathSettings = PathSettings()
    # The posted summary's review time and token line. Recorded only when turned off.
    timing_footer: bool = True
    # Holds (#111), all off by default and recorded only when set. `False` gives a draft
    # pull request no review until it is marked ready.
    review_drafts: bool = True
    # Check run names that must all pass before the App reviews a head. A head whose named
    # check failed is never reviewed; one still pending or missing is held for at most
    # `checks_timeout_seconds`. Read by the App only.
    require_checks: tuple[str, ...] = ()
    checks_timeout_seconds: int = DEFAULT_CHECKS_TIMEOUT
    # Push bursts (#112), read by the App only and recorded only when set. The worker starts
    # a push's review this long after the push, and a newer push restarts the wait.
    quiet_seconds: int = 0
    # Stop a running review when a newer push arrives, before it posts anything.
    stop_superseded: bool = False
    # In blocking mode, advisory findings appear together in the review summary.
    inline_comments: InlineComments = "all"

    def __post_init__(self) -> None:
        if self.inline_comments not in ("all", "blocking"):
            raise ConfigError("github.inline_comments: expected all or blocking")
        if type(self.review_drafts) is not bool:
            raise ConfigError("github.review_drafts: expected a boolean")
        names = self.require_checks
        if (len(names) > MAX_REQUIRED_CHECKS or len(set(names)) != len(names)
                or any(len(name) > MAX_CHECK_NAME for name in names)):
            raise ConfigError(
                f"github.require_checks: expected at most {MAX_REQUIRED_CHECKS} distinct "
                f"check run names of at most {MAX_CHECK_NAME} characters")
        seconds = self.checks_timeout_seconds
        if type(seconds) is not int or not 0 < seconds <= MAX_CHECKS_TIMEOUT:
            raise ConfigError("github.checks_timeout_seconds: expected an integer from 1 to "
                              f"{MAX_CHECKS_TIMEOUT}")
        quiet = self.quiet_seconds
        if type(quiet) is not int or not 0 <= quiet <= MAX_QUIET_SECONDS:
            raise ConfigError("github.quiet_seconds: expected an integer from 0 to "
                              f"{MAX_QUIET_SECONDS}")
        if type(self.stop_superseded) is not bool:
            raise ConfigError("github.stop_superseded: expected a boolean")


@dataclass(frozen=True)
class CrossReferenceSettings:
    """Opt-in excerpts of unchanged files that enumerate a new name's siblings (#195)."""

    enabled: bool = False
    # Names taken from added lines, unchanged files excerpted, head blobs searched (and
    # their total bytes), and lines quoted per excerpted file.
    max_names: int = 12
    max_files: int = 6
    max_scan_files: int = 200
    max_scan_bytes: int = 4194304
    max_excerpt_lines: int = 30

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("context.cross_reference.enabled: expected a boolean")
        for name in ("max_names", "max_files", "max_scan_files", "max_scan_bytes",
                     "max_excerpt_lines"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ConfigError(f"context.cross_reference.{name}: expected a positive integer")


@dataclass(frozen=True)
class ContextSettings:
    enabled: bool = False
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    related_paths: tuple[str, ...] = ()
    max_file_bytes: int = 65536
    max_total_bytes: int = 1048576
    max_files: int = 128
    max_tree_requests: int = 256
    line_counts: bool = False
    cross_reference: CrossReferenceSettings = CrossReferenceSettings()
    tests_and_contracts: bool = False

    def __post_init__(self) -> None:
        if type(self.tests_and_contracts) is not bool:
            raise ConfigError("context.tests_and_contracts: expected a boolean")
        if self.tests_and_contracts and not self.enabled:
            raise ConfigError("context.tests_and_contracts: requires context.enabled")
        if self.cross_reference.enabled and not self.enabled:
            raise ConfigError("context.cross_reference.enabled: requires context.enabled")

    def record(self) -> dict[str, Any]:
        """Settings as persisted; opt-in keys exist only when chosen."""
        result = asdict(self)
        if not self.line_counts:
            del result["line_counts"]
        if not self.tests_and_contracts:
            del result["tests_and_contracts"]
        if self.cross_reference == CrossReferenceSettings():
            del result["cross_reference"]
        return result


@dataclass(frozen=True)
class AnalysisSettings:
    enabled: bool = False


@dataclass(frozen=True)
class InspectionSettings:
    procedures: Literal["baseline", "v1"] = "baseline"
    batch_lines: int | None = None
    compact_context: bool = False
    targeted: bool = False
    short_paths: bool = False
    compare_behavior: bool = False
    generated_shell_checks: bool = False
    # Opt-in: a batch that stops with uncertain usage is charged its whole allowance, and
    # the remaining batches still run. Unset, it ends the review's admissions.
    continue_batches: bool = False

    def __post_init__(self) -> None:
        if self.batch_lines is not None:
            _positive(self.batch_lines, "inspection.batch_lines")
        if type(self.compact_context) is not bool:
            raise ConfigError("inspection.compact_context: expected a boolean")
        if type(self.targeted) is not bool:
            raise ConfigError("inspection.targeted: expected a boolean")
        if type(self.short_paths) is not bool:
            raise ConfigError("inspection.short_paths: expected a boolean")
        if self.short_paths and not self.compact_context:
            raise ConfigError("inspection.short_paths: requires inspection.compact_context")
        if type(self.compare_behavior) is not bool:
            raise ConfigError("inspection.compare_behavior: expected a boolean")
        if self.compare_behavior and not self.targeted:
            raise ConfigError("inspection.compare_behavior: requires inspection.targeted")
        if type(self.generated_shell_checks) is not bool:
            raise ConfigError("inspection.generated_shell_checks: expected a boolean")
        if self.generated_shell_checks and not self.targeted:
            raise ConfigError("inspection.generated_shell_checks: requires inspection.targeted")
        if type(self.continue_batches) is not bool:
            raise ConfigError("inspection.continue_batches: expected a boolean")
        if self.continue_batches and self.batch_lines is None:
            raise ConfigError("inspection.continue_batches: requires inspection.batch_lines")


OverrunPolicy = Literal["void", "fallback"]


def _overrun(value: object, path: str) -> None:
    if not isinstance(value, str) or value not in ("void", "fallback"):
        raise ConfigError(f"{path}: expected void or fallback")


@dataclass(frozen=True)
class AssessmentSettings:
    enabled: bool = False
    tokens: int = 2000
    # What a measured assessor overrun does: void the review (default), or fall back to the
    # anchor-validated findings as a degraded, never-approving verdict.
    overrun: OverrunPolicy = "void"

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("findings.assessment.enabled: expected boolean")
        if type(self.tokens) is not int or self.tokens <= 0:
            raise ConfigError("findings.assessment.tokens: expected positive integer")
        _overrun(self.overrun, "findings.assessment.overrun")
        if self.overrun != "void" and not self.enabled:
            raise ConfigError("findings.assessment.overrun: requires enabled assessment")

    def record(self) -> dict[str, Any]:
        """Canonical form; the opt-in policy is omitted at its default."""
        result: dict[str, Any] = {"enabled": self.enabled, "tokens": self.tokens}
        if self.overrun != "void":
            result["overrun"] = self.overrun
        return result


@dataclass(frozen=True)
class DiscussionSettings:
    enabled: bool = False
    # A separate discussion allowance reserved before discovery. None reuses the remaining
    # discovery and assessor grants, the original policy.
    tokens: int | None = None
    overrun: OverrunPolicy = "void"

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("findings.discussion.enabled: expected boolean")
        if self.tokens is not None and (type(self.tokens) is not int or self.tokens <= 0):
            raise ConfigError("findings.discussion.tokens: expected positive integer")
        _overrun(self.overrun, "findings.discussion.overrun")
        if (self.tokens is not None or self.overrun != "void") and not self.enabled:
            raise ConfigError("findings.discussion: allowance and overrun require enabled")

    def record(self) -> dict[str, Any]:
        result: dict[str, Any] = {"enabled": self.enabled}
        if self.tokens is not None:
            result["tokens"] = self.tokens
        if self.overrun != "void":
            result["overrun"] = self.overrun
        return result


@dataclass(frozen=True)
class ArtifactSettings:
    """The deterministic check for committed binaries, generated output and runtime state.

    On by default: it runs no model and spends no tokens. `allow` lists path patterns
    (the github.paths pattern rules) for files that are meant to be committed.
    """

    enabled: bool = True
    allow: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("findings.artifacts.enabled: expected boolean")
        if not isinstance(self.allow, tuple) or len(set(self.allow)) != len(self.allow):
            raise ConfigError("findings.artifacts.allow: expected unique patterns")
        for pattern in self.allow:
            if (not isinstance(pattern, str) or not pattern.strip() or pattern.startswith("/")
                    or "\\" in pattern or "\x00" in pattern
                    or any(part in ("", ".", "..") for part in pattern.split("/"))):
                raise ConfigError(
                    "findings.artifacts.allow: expected safe repository-relative patterns")

    def record(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "allow": list(self.allow)}


# nare's correction budget for a discovery session carrying the citation check: the schema
# correction a session always had, plus one for citations; and the most a review may set.
SESSION_CORRECTIONS = 2
MAX_SESSION_CORRECTIONS = 3


@dataclass(frozen=True)
class FindingSettings:
    evidence: Literal["legacy", "v2"] = "legacy"
    assessment: AssessmentSettings = AssessmentSettings()
    discussion: DiscussionSettings = DiscussionSettings()
    # Opt-in: one tool-free turn to correct machine-describable citation defects (#91).
    citation_correction: bool = False
    protocol_correction: bool = False
    # Opt-in: run the citation validator inside the discovery session as nare's check
    # command (#130), with nare's correction budget for those sessions and, optionally, a
    # hold until every cited file was read.
    citation_check: Literal["post_session", "session"] = "post_session"
    max_corrections: int | None = None
    cited_reads: bool = False
    # On by default: the deterministic committed-artifact check (#195).
    artifacts: ArtifactSettings = ArtifactSettings()
    trace_correction: bool = False
    match_trace_lines: bool = False
    match_deleted_lines: bool = False
    match_blank_lines: bool = False
    match_off_patch_lines: bool = False
    match_deleted_blocks: bool = False
    match_reanchored_lines: bool = False
    match_corrected_lines: bool = False
    trace_correction_timeout_seconds: int | float | None = None

    @property
    def session_corrections(self) -> int:
        """nare's correction budget for a discovery session: the pinned 1 without the check."""
        if self.citation_check != "session":
            return 1
        return SESSION_CORRECTIONS if self.max_corrections is None else self.max_corrections

    def __post_init__(self) -> None:
        if self.citation_check not in ("post_session", "session"):
            raise ConfigError("findings.citation_check: expected post_session or session")
        if self.max_corrections is not None and (
                type(self.max_corrections) is not int
                or not 1 <= self.max_corrections <= MAX_SESSION_CORRECTIONS):
            raise ConfigError("findings.max_corrections: expected an integer from 1 to "
                              f"{MAX_SESSION_CORRECTIONS}, or null")
        if type(self.cited_reads) is not bool:
            raise ConfigError("findings.cited_reads: expected boolean")
        if type(self.trace_correction) is not bool:
            raise ConfigError("findings.trace_correction: expected boolean")
        if self.trace_correction and not self.cited_reads:
            raise ConfigError("findings.trace_correction: requires cited_reads")
        seconds = self.trace_correction_timeout_seconds
        if seconds is not None:
            if not self.trace_correction:
                raise ConfigError("findings.trace_correction_timeout_seconds: "
                                  "requires trace_correction")
            if type(seconds) not in (int, float) or not 0 < seconds <= SESSION_TIMEOUT_MAX_SECONDS:
                raise ConfigError("findings.trace_correction_timeout_seconds: expected a positive "
                                  f"number up to {SESSION_TIMEOUT_MAX_SECONDS} seconds")
        if type(self.match_trace_lines) is not bool:
            raise ConfigError("findings.match_trace_lines: expected boolean")
        if self.match_trace_lines and not self.trace_correction:
            raise ConfigError("findings.match_trace_lines: requires trace_correction")
        if type(self.match_deleted_lines) is not bool:
            raise ConfigError("findings.match_deleted_lines: expected boolean")
        if self.match_deleted_lines and not self.match_trace_lines:
            raise ConfigError("findings.match_deleted_lines: requires match_trace_lines")
        if type(self.match_blank_lines) is not bool:
            raise ConfigError("findings.match_blank_lines: expected boolean")
        if self.match_blank_lines and not self.match_trace_lines:
            raise ConfigError("findings.match_blank_lines: requires match_trace_lines")
        if type(self.match_off_patch_lines) is not bool:
            raise ConfigError("findings.match_off_patch_lines: expected boolean")
        if self.match_off_patch_lines and not self.match_trace_lines:
            raise ConfigError("findings.match_off_patch_lines: requires match_trace_lines")
        if type(self.match_deleted_blocks) is not bool:
            raise ConfigError("findings.match_deleted_blocks: expected boolean")
        if self.match_deleted_blocks and not self.match_deleted_lines:
            raise ConfigError("findings.match_deleted_blocks: requires match_deleted_lines")
        if type(self.match_reanchored_lines) is not bool:
            raise ConfigError("findings.match_reanchored_lines: expected boolean")
        if self.match_reanchored_lines and not self.match_trace_lines:
            raise ConfigError("findings.match_reanchored_lines: requires match_trace_lines")
        if type(self.match_corrected_lines) is not bool:
            raise ConfigError("findings.match_corrected_lines: expected boolean")
        if self.match_corrected_lines and not self.match_trace_lines:
            raise ConfigError("findings.match_corrected_lines: requires match_trace_lines")
        if self.citation_check != "session":
            for name in ("max_corrections", "cited_reads"):
                if getattr(self, name) not in (None, False):
                    raise ConfigError(f"findings.{name}: requires citation_check session")
        elif self.evidence != "v2":
            raise ConfigError("findings.citation_check: requires evidence v2")
        elif self.citation_correction is True or self.protocol_correction is True:
            # The check covers what either turn corrects, inside the session; a session that
            # spends its corrections has no answer left for a resumed turn to correct.
            raise ConfigError("findings.citation_check: session excludes citation_correction "
                              "and protocol_correction")
        if type(self.protocol_correction) is not bool:
            raise ConfigError("findings.protocol_correction: expected boolean")
        if self.protocol_correction and self.evidence != "v2":
            raise ConfigError("findings.protocol_correction: requires evidence v2")
        if self.evidence not in ("legacy", "v2"):
            raise ConfigError("findings.evidence: expected legacy or v2")
        if type(self.citation_correction) is not bool:
            raise ConfigError("findings.citation_correction: expected boolean")
        if self.citation_correction and self.evidence != "v2":
            raise ConfigError("findings.citation_correction: requires evidence v2")


@dataclass(frozen=True)
class RoutingRule:
    persona: str | PersonaDefinition
    paths: tuple[str, ...]


@dataclass(frozen=True)
class RoutingGroup:
    name: str
    implementation: tuple[str, ...] = ()
    callers: tuple[str, ...] = ()
    contracts: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoutingSettings:
    enabled: bool = False
    mode: Literal["auto", "manual"] = "auto"
    force: tuple[str, ...] = ()
    rules: tuple[RoutingRule, ...] = ()
    groups: tuple[RoutingGroup, ...] = ()


@dataclass(frozen=True)
class ReplySettings:
    """Who may contest a posted finding by replying, and whether Scrutare answers."""

    enabled: bool = False
    trust: Literal["write", "anyone"] = "write"

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("replies.enabled: expected boolean")
        if self.trust not in ("write", "anyone"):
            raise ConfigError("replies.trust: expected one of write, anyone")


@dataclass(frozen=True)
class ReviewConfig:
    strategy: Strategy
    rounds: RoundSettings
    personas: tuple[str | PersonaDefinition, ...]
    budgets: BudgetSettings
    models: ModelSettings
    verdict: VerdictSettings
    github: GitHubSettings
    inspection: InspectionSettings = InspectionSettings()
    context: ContextSettings = ContextSettings()
    findings: FindingSettings = FindingSettings()
    analysis: AnalysisSettings = AnalysisSettings()
    routing: RoutingSettings = RoutingSettings()
    replies: ReplySettings = ReplySettings()
    # The ``NAME@VERSION`` profile whose values filled the fields the file left unset, or
    # None. Recorded with every field it covers, so the record parses back to these settings.
    profile: str | None = None
    # The strategy the App operator's default filled because the file named none (#110), or
    # None. Recorded beside ``strategy``, so a replay sees which default applied.
    default_strategy: Strategy | None = None

    def __post_init__(self) -> None:
        if self.profile is not None:
            _profile_reference(self.profile)
        if self.default_strategy is not None and self.default_strategy != self.strategy:
            raise ConfigError("operator_defaults.strategy: applies only when the file sets "
                              "no strategy")
        if self.inspection.batch_lines is not None and (
                self.strategy != "panel" or len(self.personas) != 1 or self.routing.enabled
                or self.findings.assessment.enabled):
            raise ConfigError("inspection.batch_lines: requires one panel reviewer without "
                              "routing or independent assessment")
        if self.replies.enabled and self.strategy != "iterative":
            # Only iterative keeps the finding pool and round bound a contest needs.
            raise ConfigError("replies.enabled: requires strategy iterative")
        if self.verdict.require_anchor_evidence and self.findings.evidence != "v2":
            raise ConfigError("verdict.require_anchor_evidence: requires findings.evidence v2")
        if self.verdict.escalate_dropped_blockers and (
                self.strategy != "panel" or self.findings.assessment.enabled):
            raise ConfigError("verdict.escalate_dropped_blockers: requires a panel without "
                              "assessment")
        if self.findings.match_reanchored_lines and (
                self.strategy != "panel" or self.findings.assessment.enabled):
            raise ConfigError("findings.match_reanchored_lines: requires a panel without "
                              "assessment")
        if self.findings.evidence == "v2" and not self.context.enabled:
            raise ConfigError("findings.evidence: v2 requires context.enabled")
        if self.inspection.compact_context and not self.context.enabled:
            raise ConfigError("inspection.compact_context: requires context.enabled")
        if self.inspection.targeted and (
                not self.context.enabled or self.strategy != "panel"
                or self.github.post_mode != "comment"):
            raise ConfigError("inspection.targeted: requires context.enabled, strategy panel "
                              "and github.post_mode comment")
        if self.findings.assessment.enabled:
            if self.findings.evidence != "v2":
                raise ConfigError("findings.assessment: requires evidence v2")
            if (self.findings.assessment.tokens + (self.findings.discussion.tokens or 0)
                    >= self.budgets.review_max_tokens):
                raise ConfigError("findings.assessment.tokens: must leave discovery capacity")
            if self.findings.assessment.overrun != "void" and self.strategy == "iterative":
                # Iterative re-derives its verdict from assessment state kept across pushes.
                raise ConfigError("findings.assessment.overrun: requires strategy panel or debate")
        if self.findings.discussion.enabled and (
                self.strategy != "debate" or not self.findings.assessment.enabled):
            raise ConfigError("findings.discussion: requires assessed v2 debate")
        if (self.models.session_wrapup_seconds is not None
                or self.models.session_wrapup_turns is not None) and (
                self.strategy != "panel" or self.findings.assessment.enabled
                or any(rail.provider != "openai" for rail in self.models.rails)):
            field = ("session_wrapup_turns" if self.models.session_wrapup_turns is not None
                     else "session_wrapup_seconds")
            raise ConfigError(f"models.{field}: requires a panel without "
                              "assessment and provider openai on every model rail")
        if self.verdict.require_verified_examples and not self.inspection.compare_behavior:
            raise ConfigError("verdict.require_verified_examples: requires "
                              "inspection.compare_behavior")
        if self.findings.trace_correction and not self.verdict.require_failure_path:
            raise ConfigError("findings.trace_correction: requires verdict.require_failure_path")
        if self.findings.match_deleted_lines and not self.verdict.require_statement_quotes:
            raise ConfigError("findings.match_deleted_lines: requires "
                              "verdict.require_statement_quotes")
        if self.findings.match_blank_lines and not self.verdict.require_statement_quotes:
            raise ConfigError("findings.match_blank_lines: requires "
                              "verdict.require_statement_quotes")
        if self.findings.match_off_patch_lines and not self.verdict.require_statement_quotes:
            raise ConfigError("findings.match_off_patch_lines: requires "
                              "verdict.require_statement_quotes")
        if self.findings.match_reanchored_lines and not self.verdict.require_statement_quotes:
            raise ConfigError("findings.match_reanchored_lines: requires "
                              "verdict.require_statement_quotes")
        if self.findings.match_corrected_lines and not self.verdict.require_statement_quotes:
            raise ConfigError("findings.match_corrected_lines: requires "
                              "verdict.require_statement_quotes")
        if self.findings.trace_correction and any(
                rail.provider != "openai" for rail in self.models.rails):
            raise ConfigError("findings.trace_correction: requires provider openai on every "
                              "model rail")
        if self.findings.citation_correction and any(
                rail.provider != "openai"
                for rail in (self.models.default, *(rail for _, rail in self.models.overrides))):
            # The correction resumes a transcript holding tool_use blocks with no tools offered,
            # which Anthropic refuses; nare's OpenAI rail omits the empty tool list.
            raise ConfigError("findings.citation_correction: requires provider openai on every "
                              "model rail")
        if self.findings.protocol_correction and any(
                rail.provider != "openai"
                for rail in (self.models.default, *(rail for _, rail in self.models.overrides))):
            # The correction resumes a transcript holding tool_use blocks with no tools offered,
            # which Anthropic refuses; nare's OpenAI rail omits the empty tool list.
            raise ConfigError("findings.protocol_correction: requires provider openai on every "
                              "model rail")

    def to_dict(self) -> dict[str, Any]:
        covered = ({value.path for value in profile_values(self.profile)}
                   if self.profile is not None else set())
        rail_fields = tuple(name for name in RAIL_OPTIONS if RAIL_PREFIX + name in covered)
        result: dict[str, Any] = {
            # Absent without a profile, so every earlier configuration keeps its bytes.
            **({"profile": self.profile} if self.profile is not None else {}),
            # Absent unless the App operator's default filled the strategy.
            **({"operator_defaults": {"strategy": self.default_strategy}}
               if self.default_strategy is not None else {}),
            "strategy": self.strategy,
            "rounds": asdict(self.rounds),
            "personas": [
                asdict(p) if isinstance(p, PersonaDefinition) else p for p in self.personas
            ],
            "budgets": self.budgets.record(),
            "models": self.models.record(rail_fields,
                                         preflight="models.preflight.route" in covered),
            "verdict": self.verdict.record(),
            "github": {
                "post_mode": self.github.post_mode,
                "human_reviewers": list(self.github.human_reviewers),
                "paths": {
                    "include": list(self.github.paths.include),
                    "exclude": list(self.github.paths.exclude),
                },
            },
        }
        if not self.github.timing_footer:
            result["github"]["timing_footer"] = False
        if self.github.inline_comments != "all":
            result["github"]["inline_comments"] = self.github.inline_comments
        if not self.github.paths.exclude_generated:
            result["github"]["paths"]["exclude_generated"] = False
        if self.github.paths.review_docs_with_code:
            result["github"]["paths"]["review_docs_with_code"] = True
        if not self.github.review_drafts:
            result["github"]["review_drafts"] = False
        if self.github.require_checks:
            result["github"]["require_checks"] = list(self.github.require_checks)
        if self.github.checks_timeout_seconds != DEFAULT_CHECKS_TIMEOUT:
            result["github"]["checks_timeout_seconds"] = self.github.checks_timeout_seconds
        if self.github.quiet_seconds:
            result["github"]["quiet_seconds"] = self.github.quiet_seconds
        if self.github.stop_superseded:
            result["github"]["stop_superseded"] = True
        if self.context != ContextSettings():
            result["context"] = self.context.record()
            for field in ("include", "exclude", "related_paths"):
                result["context"][field] = list(result["context"][field])
            if "context.line_counts" in covered:
                result["context"]["line_counts"] = self.context.line_counts
        if self.inspection != InspectionSettings():
            result["inspection"] = {key: value for key, value in asdict(self.inspection).items()
                                    if value is not None and value is not False}
        if self.findings != FindingSettings():
            result["findings"] = {"evidence": self.findings.evidence}
            if self.findings.assessment != AssessmentSettings():
                result["findings"]["assessment"] = self.findings.assessment.record()
            if self.findings.discussion != DiscussionSettings():
                result["findings"]["discussion"] = self.findings.discussion.record()
            if (self.findings.protocol_correction
                    or "findings.protocol_correction" in covered):
                result["findings"]["protocol_correction"] = self.findings.protocol_correction
            if self.findings.citation_correction:
                result["findings"]["citation_correction"] = True
            if self.findings.citation_check != "post_session":
                result["findings"]["citation_check"] = self.findings.citation_check
            if self.findings.max_corrections is not None:
                result["findings"]["max_corrections"] = self.findings.max_corrections
            if self.findings.cited_reads:
                result["findings"]["cited_reads"] = True
            if self.findings.trace_correction:
                result["findings"]["trace_correction"] = True
            if self.findings.trace_correction_timeout_seconds is not None:
                result["findings"]["trace_correction_timeout_seconds"] = (
                    self.findings.trace_correction_timeout_seconds)
            if self.findings.match_trace_lines:
                result["findings"]["match_trace_lines"] = True
            if self.findings.match_deleted_lines:
                result["findings"]["match_deleted_lines"] = True
            if self.findings.match_blank_lines:
                result["findings"]["match_blank_lines"] = True
            if self.findings.match_off_patch_lines:
                result["findings"]["match_off_patch_lines"] = True
            if self.findings.match_deleted_blocks:
                result["findings"]["match_deleted_blocks"] = True
            if self.findings.match_reanchored_lines:
                result["findings"]["match_reanchored_lines"] = True
            if self.findings.match_corrected_lines:
                result["findings"]["match_corrected_lines"] = True
            if self.findings.artifacts != ArtifactSettings():
                # Absent at the default, so every earlier configuration keeps its bytes.
                result["findings"]["artifacts"] = self.findings.artifacts.record()
        if self.analysis.enabled:
            result["analysis"] = asdict(self.analysis)
        if self.routing != RoutingSettings():
            result["routing"] = {
                "enabled": self.routing.enabled, "mode": self.routing.mode,
                "force": list(self.routing.force),
                "rules": [{"persona": asdict(rule.persona)
                           if isinstance(rule.persona, PersonaDefinition) else rule.persona,
                           "paths": list(rule.paths)} for rule in self.routing.rules],
                "groups": [{"name": group.name, **{role: list(getattr(group, role))
                            for role in ("implementation", "callers", "contracts", "tests")}}
                           for group in self.routing.groups],
            }
        if self.replies != ReplySettings():
            result["replies"] = asdict(self.replies)
        return result


def _finding_settings(value: object) -> FindingSettings:
    fields = _mapping(value, "findings", ("evidence", "assessment", "discussion",
                                          "citation_correction", "protocol_correction",
                                          "citation_check", "max_corrections", "cited_reads",
                                          "artifacts", "trace_correction", "match_trace_lines",
                                          "match_deleted_lines", "match_blank_lines",
                                          "match_off_patch_lines", "match_deleted_blocks",
                                          "match_reanchored_lines", "match_corrected_lines",
                                          "trace_correction_timeout_seconds"))
    assessment = _mapping(fields.get("assessment", {}), "findings.assessment",
                          ("enabled", "tokens", "overrun"))
    artifacts = _mapping(fields.get("artifacts", {}), "findings.artifacts", ("enabled", "allow"))
    return FindingSettings(cast(Literal["legacy", "v2"], _choice(
        fields.get("evidence", "legacy"), "findings.evidence", ("legacy", "v2"))),
        AssessmentSettings(**assessment), DiscussionSettings(**_mapping(
            fields.get("discussion", {}), "findings.discussion",
            ("enabled", "tokens", "overrun"))),
        fields.get("citation_correction", False), fields.get("protocol_correction", False),
        fields.get("citation_check", "post_session"), fields.get("max_corrections"),
        fields.get("cited_reads", False),
        ArtifactSettings(artifacts.get("enabled", True),
                         _strings(artifacts.get("allow", []), "findings.artifacts.allow")),
        fields.get("trace_correction", False), fields.get("match_trace_lines", False),
        fields.get("match_deleted_lines", False), fields.get("match_blank_lines", False),
        fields.get("match_off_patch_lines", False), fields.get("match_deleted_blocks", False),
        fields.get("match_reanchored_lines", False), fields.get("match_corrected_lines", False),
        fields.get("trace_correction_timeout_seconds"))


def _analysis_settings(value: object, context: ContextSettings) -> AnalysisSettings:
    fields = _mapping(value, "analysis", ("enabled",))
    enabled = fields.get("enabled", False)
    if type(enabled) is not bool or (enabled and not context.enabled):
        raise ConfigError("analysis.enabled: expected boolean; enabled analysis requires context")
    return AnalysisSettings(enabled)


def _context_settings(value: object) -> ContextSettings:
    fields = _mapping(value, "context", tuple(ContextSettings.__dataclass_fields__))
    defaults = ContextSettings()
    enabled = fields.get("enabled", False)
    if type(enabled) is not bool:
        raise ConfigError("context.enabled: expected a boolean")
    paths = {}
    for name in ("include", "exclude", "related_paths"):
        entries = _strings(fields.get(name, []), f"context.{name}")
        for entry in entries:
            if (entry.startswith("/") or "\\" in entry or "\x00" in entry
                    or any(part in ("", ".", "..") for part in entry.split("/"))):
                raise ConfigError(f"context.{name}: expected safe repository-relative paths")
            if name == "related_paths" and any(char in entry for char in "*?["):
                raise ConfigError("context.related_paths: expected explicit paths, not patterns")
        if len(set(entries)) != len(entries):
            raise ConfigError(f"context.{name}: duplicate path")
        paths[name] = entries
    limits = {name: _positive(fields.get(name, getattr(defaults, name)), f"context.{name}")
              for name in ("max_file_bytes", "max_total_bytes", "max_files", "max_tree_requests")}
    line_counts = fields.get("line_counts", False)
    if type(line_counts) is not bool:
        raise ConfigError("context.line_counts: expected a boolean")
    cross = _mapping(fields.get("cross_reference", {}), "context.cross_reference",
                     tuple(CrossReferenceSettings.__dataclass_fields__))
    return ContextSettings(enabled, paths["include"], paths["exclude"], paths["related_paths"],
                           limits["max_file_bytes"], limits["max_total_bytes"],
                           limits["max_files"], limits["max_tree_requests"], line_counts,
                           CrossReferenceSettings(**cross),
                           fields.get("tests_and_contracts", False))



def _mapping(value: object, path: str, fields: tuple[str, ...] | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{path or 'config'}: expected a mapping")
    for key in value:
        if not isinstance(key, str):
            raise ConfigError(f"{path or 'config'}: field keys must be strings")
        if fields is not None and key not in fields:
            raise ConfigError(f"{_field(path, key)}: unknown field; allowed: {', '.join(fields)}")
    return value


def _field(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _string(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: expected a nonempty string")
    return value


def _choice(value: object, path: str, choices: tuple[str, ...]) -> str:
    value = _string(value, path)
    if value not in choices:
        raise ConfigError(f"{path}: expected one of {', '.join(choices)}")
    return value


def _positive(value: object, path: str) -> int:
    if type(value) is not int or value <= 0:
        raise ConfigError(f"{path}: expected a positive integer")
    return value


def _wrapup(value: object, path: str) -> float | None:
    """A share above 0 and at most 1, or ``false`` (YAML ``off`` reads the same) for none."""
    if value is False:
        return None
    if (type(value) not in (int, float) or not math.isfinite(cast(float, value))
            or not 0 < cast(float, value) <= 1):
        raise ConfigError(f"{path}: expected a number above 0 and at most 1, or false")
    return float(cast(float, value))


def _list(value: object, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ConfigError(f"{path}: expected a list")
    return value


def _strings(value: object, path: str) -> tuple[str, ...]:
    return tuple(_string(item, f"{path}[{i}]") for i, item in enumerate(_list(value, path)))


def _personas(value: object) -> tuple[str | PersonaDefinition, ...]:
    items = _list(value, "personas")
    if not items:
        raise ConfigError("personas: expected at least one persona")
    result: list[str | PersonaDefinition] = []
    seen = set[str]()
    for i, item in enumerate(items):
        path = f"personas[{i}]"
        if isinstance(item, str):
            name = _choice(item, path, SELECTABLE_PERSONA_NAMES)
            persona: str | PersonaDefinition = name
        else:
            definition = _mapping(item, path, ("name", "system_prompt"))
            path += ".name"
            name = _string(definition.get("name"), path)
            if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name):
                raise ConfigError(
                    f"{path}: expected a lowercase slug using letters, digits and hyphens"
                )
            persona = PersonaDefinition(
                name, _string(definition.get("system_prompt"), f"personas[{i}].system_prompt")
            )
        if name in seen:
            raise ConfigError(f"{path}: duplicate persona name")
        seen.add(name)
        result.append(persona)
    return tuple(result)


def _structured_output(value: object, provider: str, path: str) -> None:
    if value is None:
        return
    # Either rail may ask for json_schema; whether the installed nare can send a mode is
    # decided at inspection. The other encodings exist on nare's openai rail only.
    if not isinstance(value, str) or value not in STRUCTURED_OUTPUT_MODES:
        raise ConfigError(f"{path}: expected one of {', '.join(STRUCTURED_OUTPUT_MODES)} or null")
    if value in OPENAI_STRUCTURED_OUTPUT_MODES and provider != "openai":
        raise ConfigError(f"{path}: {value} requires provider openai")


def _max_output_tokens(value: object, path: str) -> None:
    if value is not None and (type(value) is not int or value <= 0):
        raise ConfigError(f"{path}: expected a positive integer or null")


def _proxy_num_retries(value: object, provider: str, path: str) -> None:
    if value is None:
        return
    if type(value) is not int or value < 0:
        raise ConfigError(f"{path}: expected a nonnegative integer or null")
    if provider != "openai":
        raise ConfigError(f"{path}: requires provider openai")


def _request_retries(value: object, path: str) -> None:
    if value is None:
        return
    if type(value) is not int or value < 0:
        raise ConfigError(f"{path}: expected a nonnegative integer or null")
    if value > REQUEST_RETRIES_MAX:
        raise ConfigError(f"{path}: expected at most {REQUEST_RETRIES_MAX} resends of one "
                          "request")


def _request_retry_seconds(value: object, retries: object, path: str) -> None:
    if value is None:
        return
    if (type(value) not in (int, float) or not math.isfinite(cast(float, value))
            or cast(float, value) <= 0):
        raise ConfigError(f"{path}: expected a positive finite number or null")
    if type(retries) is not int or retries <= 0:
        raise ConfigError(f"{path}: requires request_retries above 0")


def _cache_breakpoints(value: object, provider: str, path: str) -> None:
    if value is None:
        return
    if type(value) is not bool:
        raise ConfigError(f"{path}: expected a boolean or null")
    if provider != "openai":
        raise ConfigError(f"{path}: requires provider openai")


def _effort(value: object, path: str) -> None:
    if value is not None and (not isinstance(value, str) or value not in EFFORT_LEVELS):
        raise ConfigError(f"{path}: expected one of {', '.join(EFFORT_LEVELS)} or null")


def _max_cutoffs(value: object, path: str) -> None:
    if value is None:
        return
    if type(value) is not int or not 0 <= value <= MAX_CUTOFFS_MAX:
        raise ConfigError(f"{path}: expected an integer from 0 to {MAX_CUTOFFS_MAX} or null")


def _rail(value: object, path: str, default: ModelRail | None = None) -> ModelRail:
    fields = _mapping(value, path, ("provider", "base_url", "model", *RAIL_OPTIONS))
    provider = cast(
        Provider,
        _choice(
            fields.get("provider", default.provider if default else "anthropic"),
            f"{path}.provider",
            ("anthropic", "openai"),
        ),
    )
    model = _string(fields.get("model", default.model if default else None), f"{path}.model")
    base_url = fields.get("base_url", default.base_url if default else None)
    if base_url is not None:
        base_url = _string(base_url, f"{path}.base_url")
        try:
            parsed = urlsplit(base_url)
            valid = (
                parsed.scheme in ("http", "https")
                and bool(parsed.hostname)
                and not any(char.isspace() for char in base_url)
            )
            parsed.port  # Validate an optional port without changing the URL.
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError(f"{path}.base_url: expected an HTTP(S) URL with a host or null")
    def inherited(name: str, *, unless: bool = False) -> object:
        """This rail's own value, else the default rail's unless that is not to be inherited."""
        return fields.get(name, getattr(default, name) if default and not unless else None)

    def checked(name: str, value: object, check: Callable[[object, str, str], None]) -> None:
        """Validate one provider-bound field, saying so when the refused value was inherited."""
        try:
            check(value, provider, f"{path}.{name}")
        except ConfigError as error:
            if name in fields or default is None:
                raise
            raise ConfigError(f"{error} (inherited from models.default; set it to null "
                              "to clear it)") from None

    structured = inherited("structured_output")
    checked("structured_output", structured, _structured_output)
    cap = inherited("max_output_tokens")
    _max_output_tokens(cap, f"{path}.max_output_tokens")
    retries = inherited("proxy_num_retries")
    checked("proxy_num_retries", retries, _proxy_num_retries)
    request_retries = inherited("request_retries")
    _request_retries(request_retries, f"{path}.request_retries")
    # The wait bound belongs to the resends, so a rail that makes none does not inherit it.
    retry_seconds = inherited("request_retry_seconds", unless=not request_retries)
    _request_retry_seconds(retry_seconds, request_retries, f"{path}.request_retry_seconds")
    breakpoints = inherited("cache_breakpoints")
    checked("cache_breakpoints", breakpoints, _cache_breakpoints)
    effort = inherited("effort")
    _effort(effort, f"{path}.effort")
    cutoffs = inherited("max_cutoffs")
    _max_cutoffs(cutoffs, f"{path}.max_cutoffs")
    return ModelRail(provider, base_url, model, cast("StructuredOutput | None", structured),
                     cast("int | None", cap), cast("int | None", retries),
                     cast("int | None", request_retries),
                     cast("int | float | None", retry_seconds),
                     cast("bool | None", breakpoints), cast("Effort | None", effort),
                     cast("int | None", cutoffs))


def _capacity(value: object) -> CapacitySettings:
    fields = _mapping(value, "models.capacity", ("mode", *_CAPACITY_VALUES))
    mode = fields.get("mode", "off")
    # YAML 1.1 reads an unquoted `off` as false.
    mode = _choice("off" if mode is False else mode, "models.capacity.mode", CAPACITY_MODES)
    return CapacitySettings(cast(CapacityMode, mode),
                            *(fields.get(name) for name in _CAPACITY_VALUES))


def _preflight(value: object) -> PreflightSettings:
    fields = _mapping(value, "models.preflight", ("route", "request", "timeout_seconds"))
    return PreflightSettings(fields.get("route", False), fields.get("request", False),
                             fields.get("timeout_seconds"))


def _models(value: object, personas: tuple[str | PersonaDefinition, ...]) -> ModelSettings:
    fields = _mapping(value, "models", ("default", "overrides", "capacity", "preflight",
                                        "session_timeout_seconds", "session_wrapup_seconds",
                                        "session_wrapup_turns", "reserve_final_turn",
                                        "enforce_wrapup_seconds"))
    default = _rail(fields.get("default", {}), "models.default")
    overrides = _mapping(fields.get("overrides", {}), "models.overrides", None)
    names = {p.name if isinstance(p, PersonaDefinition) else p for p in personas}
    result = []
    for name, rail in sorted(overrides.items()):
        path = f"models.overrides.{name}"
        if name not in names:
            raise ConfigError(f"{path}: expected a configured persona name")
        result.append((name, _rail(rail, path, default)))
    capacity = _capacity(fields.get("capacity", {}))
    if capacity.mode != "off" and all(
            rail.provider != "openai" for rail in (default, *(rail for _, rail in result))):
        # Only nare's openai rail declares a capacity marker; elsewhere the block does nothing.
        raise ConfigError("models.capacity.mode: requires provider openai on at least one rail")
    preflight = _preflight(fields.get("preflight", {}))
    if preflight.route and all(
            rail.provider != "openai" for rail in (default, *(rail for _, rail in result))):
        # Only an openai rail's route is listed; the anthropic rail is skipped.
        raise ConfigError("models.preflight.route: requires provider openai on at least one rail")
    return ModelSettings(default, tuple(result), capacity, preflight,
                         fields.get("session_timeout_seconds"),
                         fields.get("session_wrapup_seconds"), fields.get("session_wrapup_turns"),
                         fields.get("reserve_final_turn", False),
                         fields.get("enforce_wrapup_seconds", False))


def _categories(value: object, path: str) -> tuple[Category, ...]:
    if not isinstance(value, tuple):
        raise ConfigError(f"{path}: expected a tuple")
    result = []
    for i, item in enumerate(value):
        item_path = f"{path}[{i}]"
        category = _choice(item, item_path, CATEGORIES)
        if category in result:
            raise ConfigError(f"{item_path}: duplicate category")
        result.append(category)
    return tuple(category for category in CATEGORIES if category in result)


def _verdict(value: object) -> VerdictSettings:
    fields = _mapping(value, "verdict", ("blocking_categories", "advisory_categories",
                                         "require_anchor_evidence", "require_failure_path",
                                         "require_statement_quotes", "escalate_dropped_blockers",
                                         "require_verified_examples"))
    defaults = VerdictSettings()
    blocking = tuple(
        _list(
            fields.get("blocking_categories", list(defaults.blocking_categories)),
            "verdict.blocking_categories",
        )
    )
    advisory = tuple(
        _list(
            fields.get("advisory_categories", list(defaults.advisory_categories)),
            "verdict.advisory_categories",
        )
    )
    return VerdictSettings(blocking, advisory, fields.get("require_anchor_evidence", False),
                           fields.get("require_failure_path", False),
                           fields.get("require_statement_quotes", False),
                           fields.get("escalate_dropped_blockers", False),
                           fields.get("require_verified_examples", False))


def _github(value: object) -> GitHubSettings:
    fields = _mapping(value, "github", ("post_mode", "human_reviewers", "paths",
                                        "timing_footer", "review_drafts", "require_checks",
                                        "checks_timeout_seconds", "quiet_seconds",
                                        "stop_superseded", "inline_comments"))
    paths = _mapping(fields.get("paths", {}), "github.paths",
                     ("include", "exclude", "exclude_generated", "review_docs_with_code"))
    footer = fields.get("timing_footer", True)
    if type(footer) is not bool:
        raise ConfigError("github.timing_footer: expected a boolean")
    return GitHubSettings(
        cast(
            PostMode,
            _choice(fields.get("post_mode", GitHubSettings().post_mode), "github.post_mode",
                    ("review", "comment")),
        ),
        _strings(fields.get("human_reviewers", []), "github.human_reviewers"),
        PathSettings(
            _strings(paths.get("include", []), "github.paths.include"),
            _strings(paths.get("exclude", list(DEFAULT_EXCLUDE)), "github.paths.exclude"),
            paths.get("exclude_generated", True),
            paths.get("review_docs_with_code", "exclude" not in paths),
        ),
        footer,
        fields.get("review_drafts", True),
        _strings(fields.get("require_checks", []), "github.require_checks"),
        fields.get("checks_timeout_seconds", DEFAULT_CHECKS_TIMEOUT),
        fields.get("quiet_seconds", 0),
        fields.get("stop_superseded", False),
        fields.get("inline_comments", "all"),
    )


def _check_yaml(node: Node, path: str, ancestors: set[int], checked: set[int]) -> None:
    node_id = id(node)
    if node_id in ancestors:
        raise ConfigError("config: recursive YAML aliases are not supported")
    if node_id in checked:
        return
    ancestors.add(node_id)
    if isinstance(node, MappingNode):
        seen = set[str]()
        for key, value in node.value:
            if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise ConfigError(f"{path or 'config'}: field keys must be strings")
            child_path = _field(path, key.value)
            if key.value in seen:
                raise ConfigError(f"{child_path}: duplicate key")
            seen.add(key.value)
            _check_yaml(value, child_path, ancestors, checked)
    elif isinstance(node, SequenceNode):
        for i, item in enumerate(node.value):
            _check_yaml(item, f"{path}[{i}]", ancestors, checked)
    ancestors.remove(node_id)
    checked.add(node_id)


def _load_yaml(data: bytes | str) -> object:
    loader = None
    try:
        loader = yaml.SafeLoader(data)
        node = loader.get_single_node()
        if node is None:
            return None
        _check_yaml(node, "", set(), set())
        try:
            return loader.construct_document(node)
        except (ValueError, KeyError, IndexError, AttributeError):
            # Native YAML scalar constructors sometimes bypass YAMLError.
            raise ConfigError("config: invalid YAML scalar") from None
    except yaml.YAMLError as error:
        location = ""
        if isinstance(error, yaml.MarkedYAMLError) and error.problem_mark is not None:
            mark = error.problem_mark
            location = f" at line {mark.line + 1}, column {mark.column + 1}"
        raise ConfigError(f"config: invalid or unsupported YAML{location}") from None
    except RecursionError:
        raise ConfigError("config: YAML nesting is too deep") from None
    finally:
        if loader is not None:
            loader.dispose()


_SECTIONS = ("profile", "operator_defaults", "strategy", "rounds", "personas", "budgets",
             "models", "verdict", "github", "inspection", "context", "findings", "analysis",
             "routing", "replies")
_PROFILE_REFERENCE = re.compile(r"([a-z][a-z0-9]*(?:-[a-z0-9]+)*)@([1-9][0-9]*)")
# Whether a profile value applies, judged on the file's own settings (scrutare.profiles).
_PROFILE_CONDITIONS: dict[str, Callable[["ReviewConfig"], bool]] = {
    "always": lambda config: True,
    "evidence_v2": lambda config: config.findings.evidence == "v2",
    "post_session_v2": lambda config: (config.findings.evidence == "v2"
                                       and config.findings.citation_check == "post_session"),
    "assessment": lambda config: config.findings.assessment.enabled,
}


def parse_config(data: bytes | str) -> ReviewConfig:
    """Validate safe YAML and resolve defaults without any external requests.

    This reads any configuration, including a run's own ``config.yaml`` and ``config.json``,
    which may record ``operator_defaults``. A repository's file is read with
    :func:`parse_repository_config` instead, which refuses that record.
    """
    raw = _mapping(_load_yaml(data), "", _SECTIONS)
    if "profile" not in raw:
        return _parse(raw)
    return _resolve_profile(raw)[0]


def parse_saved_config(data: bytes, resolved: object) -> ReviewConfig:
    """Recover the former implicit post mode only for saved evidence.

    Callers still compare the entire resolved snapshot. Never use this to
    select a new delivery mode from a repository configuration.
    """
    config = parse_config(data)
    github = resolved.get("github") if isinstance(resolved, dict) else None
    if (config.github.post_mode == "comment" and isinstance(github, dict)
            and github.get("post_mode") == "review"):
        raw = _mapping(_load_yaml(data), "", _SECTIONS)
        if "post_mode" not in raw.get("github", {}):
            return replace(config, github=replace(config.github, post_mode="review"))
    return config


def parse_repository_config(data: bytes | str) -> ReviewConfig:
    """A repository's configuration file, which may not claim an operator default (#171)."""
    return parse_config(apply_operator_defaults(
        data.encode("utf-8") if isinstance(data, str) else data, None))


def apply_operator_defaults(data: bytes, strategy: Strategy | None) -> bytes:
    """A repository file with the App operator's default strategy filled in (#110).

    A file that contains ``operator_defaults`` is refused: only the operator supplies it,
    after the file is read (#171). Otherwise the file comes back unchanged when there is no
    default, when it names a strategy, when it is refused on its own, or when its settings
    refuse the default, so a default never changes whether a file is accepted. Otherwise
    ``operator_defaults: {strategy: ...}`` is added, which sets the strategy and is recorded
    in the run's resolved configuration.

    The record is added in front of the file's own text, so nothing else is written again.
    The result must load as exactly the file's own settings plus that record. When it does
    not (a flow mapping or a document marker, say), a YAML rewrite is tried under the same
    check, and when neither holds the file comes back unchanged.
    """
    try:
        raw = _mapping(_load_yaml(data), "", _SECTIONS)
    except ConfigError:
        return data  # Refused as before, by the review that reads it.
    if "operator_defaults" in raw:
        raise ConfigError("operator_defaults: set by the App operator, not the repository")
    if strategy is None or "strategy" in raw:
        return data
    try:
        parse_config(data)
    except ConfigError:
        # A default must not make a refused file valid: replies.enabled, for one, needs
        # the repository itself to name strategy iterative.
        return data
    expected = {"operator_defaults": {"strategy": strategy}, **raw}
    candidates = []
    try:
        candidates.append(f"operator_defaults: {{strategy: {strategy}}}\n"
                          + data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        pass  # Another encoding YAML accepts; only the rewrite can carry it.
    candidates.append(yaml.safe_dump(expected, sort_keys=False, allow_unicode=True))
    for candidate in candidates:
        try:
            # Compared as loaded values, so a rewrite that alters any setting is refused.
            if not _same_value(_load_yaml(candidate), expected):
                continue
            parse_config(candidate)
        except ConfigError:
            continue
        return candidate.encode("utf-8")
    return data


def _same_value(left: object, right: object) -> bool:
    """Equal and of the same types throughout, so ``1`` never stands in for ``true``."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        assert isinstance(right, dict)
        return left.keys() == right.keys() and all(
            _same_value(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        assert isinstance(right, list)
        return len(left) == len(right) and all(map(_same_value, left, right))
    return left == right


def explain_config(data: bytes | str) -> dict[str, Any]:
    """The resolved configuration, and each profile option with its value and source.

    A source is ``profile`` (filled), ``file`` (the file sets it, so the profile does not)
    or ``inactive`` (the value's condition does not hold, so the field keeps its default).
    An override rail's field the override does not set has the default rail's source.
    """
    raw = _mapping(_load_yaml(data), "", _SECTIONS)
    if "profile" not in raw:
        return {"profile": None, "options": [], "config": _parse(raw).to_dict()}
    config, sources = _resolve_profile(raw)
    assert config.profile is not None
    overrides = raw["models"].get("overrides", {})
    options = []
    for item in profile_values(config.profile):
        value: Any = config
        for name in item.path.split("."):
            value = getattr(value, name)
        options.append({"path": item.path, "value": value, "source": sources[item.path]})
        if item.path.startswith(RAIL_PREFIX):
            field = item.path[len(RAIL_PREFIX):]
            for persona, rail in config.models.overrides:
                options.append({"path": f"models.overrides.{persona}.{field}",
                                "value": getattr(rail, field),
                                "source": ("file" if field in overrides[persona]
                                           else sources[item.path])})
    return {"profile": config.profile, "options": options, "config": config.to_dict()}


def _profile_reference(value: object) -> str:
    """A known ``NAME@VERSION``; refusals name the known profiles, never the given value."""
    known = ", ".join(f"{name}@{version}" for name, versions in PROFILES.items()
                      for version in versions)
    match = _PROFILE_REFERENCE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ConfigError(f"profile: expected NAME@VERSION, one of {known}")
    name, version = match.group(1), int(match.group(2))
    if name not in PROFILES:
        raise ConfigError(f"profile: unknown profile name; expected one of {known}")
    if version not in PROFILES[name]:
        raise ConfigError(f"profile: unknown version of {name}; expected one of {known}")
    return cast(str, value)


def _resolve_profile(raw: dict[str, Any]) -> tuple["ReviewConfig", dict[str, str]]:
    """Fill each profile value the file leaves unset, and say where each value came from.

    The file is validated on its own first, so its own errors read as before. A key the
    file sets, null and false included, is kept. Overrides then inherit a filled default
    rail field like any other.
    """
    reference = _profile_reference(raw["profile"])
    plain = {key: value for key, value in raw.items() if key != "profile"}
    own = _parse(plain)
    for path, rail in (("models.default", own.models.default),
                       *((f"models.overrides.{name}", rail)
                         for name, rail in own.models.overrides)):
        if rail.provider != "openai":
            # Its rail values include options nare offers on the openai rail only.
            raise ConfigError(f"profile: {reference} requires provider openai on every rail; "
                              f"{path} is {rail.provider}")
    filled = copy.deepcopy(plain)
    sources: dict[str, str] = {}
    for item in profile_values(reference):
        if not _PROFILE_CONDITIONS[item.when](own):
            sources[item.path] = "inactive"
            continue
        *parents, leaf = item.path.split(".")
        section = filled
        for key in parents:
            section = section.setdefault(key, {})
        if leaf in section:
            sources[item.path] = "file"
        else:
            section[leaf] = item.value
            sources[item.path] = "profile"
    try:
        return _parse(filled, reference), sources
    except ConfigError as error:
        if sources.get(str(error).partition(":")[0]) == "profile":
            raise ConfigError(f"{error} (value from profile {reference}; set the field in "
                              "the file to override it)") from None
        raise


def _parse(raw: dict[str, Any], profile: str | None = None) -> ReviewConfig:
    default = _operator_defaults(raw.get("operator_defaults"))
    strategy = cast(
        Strategy,
        _choice(raw.get("strategy", default or "panel"), "strategy", STRATEGIES),
    )
    rounds = _mapping(raw.get("rounds", {}), "rounds", ("max",))
    budgets = _mapping(
        raw.get("budgets", {}), "budgets", ("per_persona_tokens", "review_max_tokens", "wrapup")
    )
    personas = _personas(raw.get("personas", list(DEFAULT_PERSONA_NAMES)))
    inspection = _mapping(raw.get("inspection", {}), "inspection",
                          tuple(InspectionSettings.__dataclass_fields__))
    context = _context_settings(raw.get("context", {}))
    budget_defaults = default_budgets(context.enabled)
    return ReviewConfig(
        strategy,
        RoundSettings(_positive(rounds.get("max", 3), "rounds.max")),
        personas,
        BudgetSettings(
            _positive(budgets.get("per_persona_tokens", budget_defaults.per_persona_tokens),
                      "budgets.per_persona_tokens"),
            _positive(budgets.get("review_max_tokens", budget_defaults.review_max_tokens),
                      "budgets.review_max_tokens"),
            _wrapup(budgets.get("wrapup", BUDGET_WRAPUP), "budgets.wrapup"),
        ),
        _models(raw.get("models", {}), personas),
        _verdict(raw.get("verdict", {})),
        _github(raw.get("github", {})),
        InspectionSettings(cast(Literal["baseline", "v1"], _choice(
            inspection.get("procedures", "baseline"), "inspection.procedures",
            ("baseline", "v1"),
        )), inspection.get("batch_lines"), inspection.get("compact_context", False),
            inspection.get("targeted", False), inspection.get("short_paths", False),
            inspection.get("compare_behavior", False),
            inspection.get("generated_shell_checks", False),
            inspection.get("continue_batches", False)),
        context,
        _finding_settings(raw.get("findings", {})),
        _analysis_settings(raw.get("analysis", {}), context),
        _routing(raw.get("routing", {})),
        _replies(raw.get("replies", {})),
        profile,
        default,
    )


def _operator_defaults(value: object) -> Strategy | None:
    if value is None:
        return None
    fields = _mapping(value, "operator_defaults", ("strategy",))
    return cast(Strategy, _choice(fields.get("strategy"), "operator_defaults.strategy",
                                  STRATEGIES))


def _replies(value: object) -> ReplySettings:
    fields = _mapping(value, "replies", ("enabled", "trust"))
    return ReplySettings(fields.get("enabled", False), cast(
        Literal["write", "anyone"],
        _choice(fields.get("trust", "write"), "replies.trust", ("write", "anyone"))))


def read_config_file(config: Path) -> bytes:
    """The configuration file's exact bytes or a safe diagnostic."""
    try:
        if not config.is_file():
            raise OSError("not a regular file")
        return config.read_bytes()
    except (OSError, ValueError):
        raise ConfigError("cannot read config file; provide an accessible regular file.") from None


def load_config(path: Path) -> ReviewConfig:
    """Read and validate one config file, exposing only safe diagnostics."""
    try:
        data = path.read_bytes()
    except (OSError, ValueError):
        raise ConfigError("config: cannot read configuration file") from None
    return parse_config(data)


def _routing(value: object) -> RoutingSettings:
    fields = _mapping(value, "routing", ("enabled", "mode", "force", "rules", "groups"))
    enabled = fields.get("enabled", False)
    if type(enabled) is not bool:
        raise ConfigError("routing.enabled: expected boolean")
    mode = cast(Literal["auto", "manual"], _choice(
        fields.get("mode", "auto"), "routing.mode", ("auto", "manual")))
    rules = []
    names = set[str]()
    for i, item in enumerate(_list(fields.get("rules", []), "routing.rules")):
        path = f"routing.rules[{i}]"
        rule = _mapping(item, path, ("persona", "paths"))
        try:
            persona = _personas([rule.get("persona")])[0]
        except ConfigError:
            raise ConfigError(f"{path}.persona: expected builtin or inline procedure") from None
        name = persona if isinstance(persona, str) else persona.name
        if name in names:
            raise ConfigError(f"{path}.persona: duplicate routed procedure")
        names.add(name)
        patterns = _routing_patterns(rule.get("paths", []), path + ".paths")
        if not patterns:
            raise ConfigError(f"{path}.paths: expected at least one pattern")
        rules.append(RoutingRule(persona, patterns))
    force = _strings(fields.get("force", []), "routing.force")
    if (len(set(force)) != len(force)
            or set(force) - (set(SELECTABLE_PERSONA_NAMES) | names)):
        raise ConfigError("routing.force: expected unique declared procedure names")
    groups = []
    seen = set[str]()
    roles = ("implementation", "callers", "contracts", "tests")
    for i, item in enumerate(_list(fields.get("groups", []), "routing.groups")):
        path = f"routing.groups[{i}]"
        group = _mapping(item, path, ("name", *roles))
        name = _string(group.get("name"), path + ".name")
        if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name) or name in seen:
            raise ConfigError(f"{path}.name: expected unique lowercase slug")
        seen.add(name)
        groups.append(RoutingGroup(name, *(_routing_patterns(group.get(role, []), path + "." + role)
                                         for role in roles)))
    return RoutingSettings(enabled, mode, force, tuple(rules), tuple(groups))


def _routing_patterns(value: object, path: str) -> tuple[str, ...]:
    patterns = _strings(value, path)
    for pattern in patterns:
        if (pattern.startswith("/") or "\\" in pattern or "\x00" in pattern
                or any(p in ("", ".", "..") for p in pattern.split("/"))):
            raise ConfigError(f"{path}: expected safe repository-relative patterns")
    return patterns
