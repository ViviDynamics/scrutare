"""Pure verdict derivation and canonical serialization of surviving evidence."""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from scrutare.config import Category, Strategy, VerdictSettings
from scrutare.findings.dedupe import GROUPINGS, Grouping, MergedFinding
from scrutare.findings.models import FindingError

# The attribution of a finding a deterministic check raised before the panel, not a model.
# The colon keeps it apart from every persona name, which is a lowercase slug.
CHECK_PERSONA = "check:artifacts"


def is_check(group: MergedFinding) -> bool:
    """Whether a finding group came from the deterministic artifact check."""
    return all(source.persona == CHECK_PERSONA and source.evidence is None
               for source in group.sources)


@dataclass(frozen=True)
class Exhaustion:
    """Captured strategy evidence of reaching the bound without convergence."""

    strategy: Strategy
    rounds_completed: int
    round_limit: int
    converged: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.strategy, str) or self.strategy not in (
            "panel", "iterative", "debate"
        ):
            raise FindingError("exhaustion.strategy: expected panel, iterative or debate")
        if type(self.round_limit) is not int or self.round_limit <= 0:
            raise FindingError("exhaustion.round_limit: expected a positive integer")
        if type(self.rounds_completed) is not int or self.rounds_completed != self.round_limit:
            raise FindingError("exhaustion.rounds_completed: expected the exact round limit")
        if self.converged is not False:
            raise FindingError("exhaustion.converged: expected False")


_FALLBACK_STAGES = {"assessment": "anchor_validated", "discussion": "pre_round_assessment"}


@dataclass(frozen=True)
class Degradation:
    """A measured phase overrun answered by the last complete stage, never by approval."""

    phase: Literal["assessment", "discussion"]
    round: int | None
    allowance_tokens: int | None
    grant_tokens: int
    usage_tokens: int
    overrun_tokens: int
    fallback_stage: Literal["anchor_validated", "pre_round_assessment"]

    def __post_init__(self) -> None:
        if not isinstance(self.phase, str) or self.phase not in _FALLBACK_STAGES:
            raise FindingError("degraded.phase: expected assessment or discussion")
        if self.fallback_stage != _FALLBACK_STAGES[self.phase]:
            raise FindingError("degraded.fallback_stage: expected the phase's last complete stage")
        if self.phase == "assessment":
            if self.round is not None:
                raise FindingError("degraded.round: assessment has no discussion round")
        elif type(self.round) is not int or self.round <= 0:
            raise FindingError("degraded.round: expected a positive discussion round")
        if self.allowance_tokens is not None and (
                type(self.allowance_tokens) is not int or self.allowance_tokens <= 0):
            raise FindingError("degraded.allowance_tokens: expected a positive integer or null")
        for name in ("grant_tokens", "usage_tokens", "overrun_tokens"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise FindingError(f"degraded.{name}: expected a nonnegative integer")

    def to_dict(self) -> dict[str, Any]:
        return {"phase": self.phase, "round": self.round,
                "allowance_tokens": self.allowance_tokens, "grant_tokens": self.grant_tokens,
                "usage_tokens": self.usage_tokens, "overrun_tokens": self.overrun_tokens,
                "fallback_stage": self.fallback_stage}


@dataclass(frozen=True)
class MissingPersona:
    """A persona whose review did not finish, so its share of the review is absent.

    With ``kept_findings`` the persona stopped early but still returned a valid answer
    (a budget wrap-up turn, for example): its findings are in the verdict, and its share
    is incomplete rather than absent.
    """

    persona: str
    status: str
    reason: str
    kept_findings: bool = False

    def __post_init__(self) -> None:
        for name in ("persona", "status", "reason"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise FindingError(f"incomplete_coverage.{name}: expected a nonempty string")
        if type(self.kept_findings) is not bool:
            raise FindingError("incomplete_coverage.kept_findings: expected a boolean")

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"persona": self.persona, "status": self.status,
                                   "reason": self.reason}
        if self.kept_findings:
            # Absent for a persona that returned nothing, so earlier records keep their bytes.
            data["kept_findings"] = True
        return data


@dataclass(frozen=True)
class Verdict:
    """Immutable evidence and policy, with status determined only by their rule."""

    findings: tuple[MergedFinding, ...]
    config: VerdictSettings
    exhaustion: Exhaustion | None = None
    evidence_version: int | None = None
    unresolved_candidates: tuple[str, ...] = ()
    degradation: Degradation | None = None
    # How the findings were grouped; recorded so replay groups the sources the same way.
    grouping: Grouping = "exact"
    # Personas that did not finish; the verdict covers only the others and never approves.
    missing: tuple[MissingPersona, ...] = ()
    # No persona finished or returned anything: every persona is missing, there are no
    # findings, and the review says so instead of posting nothing.
    none_finished: bool = False
    # Findings the deterministic artifact check raised before the panel (#195). Kept apart
    # from the model findings, so they carry no evidence contract and never reach the
    # findings.json the panel produced; the verdict records them first in its findings.
    checks: tuple[MergedFinding, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.checks, tuple) or any(
                not isinstance(group, MergedFinding) or not is_check(group)
                for group in self.checks):
            raise FindingError("checks: expected evidence-free deterministic check findings")
        if isinstance(self.findings, tuple) and any(
                source.persona == CHECK_PERSONA for group in self.findings
                if isinstance(group, MergedFinding) for source in group.sources):
            raise FindingError("findings: a check finding belongs in checks")
        if not isinstance(self.grouping, str) or self.grouping not in GROUPINGS:
            raise FindingError(
                "grouping: expected exact, concurring, concurring_v2 or concurring_v3")
        if (not isinstance(self.missing, tuple)
                or any(not isinstance(entry, MissingPersona) for entry in self.missing)
                or len({entry.persona for entry in self.missing}) != len(self.missing)):
            raise FindingError("incomplete_coverage: expected distinct MissingPersona values")
        if type(self.none_finished) is not bool:
            raise FindingError("incomplete_coverage.none_finished: expected a boolean")
        if self.none_finished and (not self.missing or self.findings or any(
                entry.kept_findings for entry in self.missing)):
            raise FindingError(
                "incomplete_coverage.none_finished: expected only missing personas, no findings")
        if self.missing and self.exhaustion is not None:
            # Only a single panel pass records missing personas; an exhausted escalation
            # would render without them.
            raise FindingError("incomplete_coverage: cannot combine with exhaustion")
        if not isinstance(self.findings, tuple) or any(
            not isinstance(finding, MergedFinding) for finding in self.findings
        ):
            raise FindingError("findings: expected a tuple of MergedFinding values")
        if len({source.evidence is None for group in self.findings
                for source in group.sources}) > 1:
            raise FindingError("findings: mixed evidence versions")
        if any(citation.validation != "valid" for group in self.findings
               for source in group.sources if source.evidence is not None
               for citation in source.evidence.citations):
            raise FindingError("findings: unvalidated citations cannot feed a verdict")
        versions = {1 if source.evidence is None else 2
                    for group in self.findings for source in group.sources}
        version = self.evidence_version
        if version is None:
            version = next(iter(versions), 1)
            object.__setattr__(self, "evidence_version", version)
        if type(version) is not int or version not in (1, 2) or versions - {version}:
            raise FindingError("findings: evidence contract disagrees with verdict schema")
        if (not isinstance(self.unresolved_candidates, tuple)
                or any(not isinstance(identifier, str) or not identifier.strip()
                       for identifier in self.unresolved_candidates)
                or len(set(self.unresolved_candidates)) != len(self.unresolved_candidates)
                or (self.unresolved_candidates and version != 2)):
            raise FindingError("assessment: expected distinct v2 unresolved identifiers")
        if not isinstance(self.config, VerdictSettings):
            raise FindingError("config: expected VerdictSettings")
        if self.exhaustion is not None and not isinstance(self.exhaustion, Exhaustion):
            raise FindingError("exhaustion: expected Exhaustion or None")
        if self.degradation is not None and (
                not isinstance(self.degradation, Degradation) or version != 2):
            raise FindingError("degraded: expected a v2 Degradation or None")

    def _blocking_categories(self, finding: MergedFinding) -> tuple[Category, ...]:
        return tuple(
            category
            for category in finding.categories
            if category in self.config.blocking_categories
        )

    @property
    def verdict(self) -> Literal["approve", "changes_requested", "escalated"]:
        """Escalate exhaustion, otherwise apply the configured blocking categories.

        A degraded fallback or a review missing a persona is never an approval: without a
        blocking finding it escalates.
        """
        if self.exhaustion is not None or self.unresolved_candidates:
            return "escalated"
        if any(self._blocking_categories(finding) for finding in self.checks + self.findings):
            return "changes_requested"
        if self.degradation is not None or self.missing:
            return "escalated"
        return "approve"

    @property
    def rule(self) -> Literal[
        "any_blocking_finding", "no_blocking_findings", "rounds_exhausted_without_convergence",
        "unresolved_semantic_assessment", "phase_overrun_fallback", "incomplete_coverage"
    ]:
        """Name the evidence rule that produced this verdict."""
        if self.exhaustion is not None:
            return "rounds_exhausted_without_convergence"
        if self.unresolved_candidates:
            return "unresolved_semantic_assessment"
        if self.verdict == "changes_requested":
            return "any_blocking_finding"
        if self.degradation is not None:
            return "phase_overrun_fallback"
        if self.missing:
            return "incomplete_coverage"
        return "no_blocking_findings"

    def to_dict(self) -> dict[str, Any]:
        """Return fresh artifact data retaining every group and source in order."""
        findings = []
        # Check findings come first, as the check ran first. A verdict without any keeps
        # its bytes.
        for finding in self.checks + self.findings:
            blocking = self._blocking_categories(finding)
            findings.append(
                finding.to_dict() | {
                    "blocking": bool(blocking),
                    "blocking_categories": list(blocking),
                }
            )
        data: dict[str, Any] = {
            "schema_version": self.evidence_version,
            "verdict": self.verdict,
            "rule": self.rule,
            "config": {
                "blocking_categories": list(self.config.blocking_categories),
                "advisory_categories": list(self.config.advisory_categories),
            },
            "findings": findings,
        }
        if self.exhaustion is not None:
            data["exhaustion"] = {
                "strategy": self.exhaustion.strategy,
                "rounds_completed": self.exhaustion.rounds_completed,
                "round_limit": self.exhaustion.round_limit,
                "converged": self.exhaustion.converged,
            }
        if self.unresolved_candidates:
            data["assessment_uncertainty"] = {
                "candidate_ids": list(self.unresolved_candidates),
                "attempts_completed": 1, "attempt_limit": 1,
            }
        if self.degradation is not None:
            data["degraded"] = self.degradation.to_dict()
        if self.grouping != "exact":
            # Absent for exact grouping, so every earlier verdict keeps its bytes.
            data["grouping"] = self.grouping
        if self.missing:
            # Absent for full coverage, so every earlier verdict keeps its bytes.
            data["incomplete_coverage"] = {
                "personas": [entry.to_dict() for entry in self.missing]}
            if self.none_finished:
                data["incomplete_coverage"]["none_finished"] = True
        return data

    def to_bytes(self) -> bytes:
        """Encode deterministic sorted JSON as UTF-8 with a final newline."""
        data = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, indent=2)
        return (data + "\n").encode("utf-8")


def derive_verdict(
    findings: Iterable[MergedFinding], config: VerdictSettings, *,
    exhaustion: Exhaustion | None = None, evidence_version: int | None = None,
    unresolved_candidates: tuple[str, ...] = (), degradation: Degradation | None = None,
    grouping: Grouping = "exact",
    missing: tuple[MissingPersona, ...] = (),
    none_finished: bool = False,
    checks: tuple[MergedFinding, ...] = (),
) -> Verdict:
    """Snapshot already verified, deduplicated findings and apply the category policy."""
    if not isinstance(findings, Iterable) or isinstance(findings, (str, bytes, Mapping)):
        raise FindingError("findings: expected an iterable of MergedFinding values")
    return Verdict(tuple(findings), config, exhaustion, evidence_version, unresolved_candidates,
                   degradation, grouping, missing, none_finished, checks)
