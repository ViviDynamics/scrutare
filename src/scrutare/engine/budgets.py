"""Synchronous event-loop-owned admission and high-water token accounting."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from scrutare.config import BudgetSettings
from scrutare.engine.session_models import (
    SessionCost,
    TokenUsage,
    _boolean,
    _integer,
    _persona,
    _text,
)


@dataclass(frozen=True)
class BudgetLease:
    """One admitted invocation with a cumulative nare token threshold."""

    persona: str
    session_key: str
    baseline: TokenUsage
    limit_tokens: int
    allocated_tokens: int

    def __post_init__(self) -> None:
        _persona(self.persona)
        _text(self.session_key, "session_key")
        if not isinstance(self.baseline, TokenUsage):
            raise ValueError("baseline: expected TokenUsage")
        _integer(self.limit_tokens, "limit_tokens", positive=True)
        _integer(self.allocated_tokens, "allocated_tokens", positive=True)
        if self.limit_tokens != self.baseline.total + self.allocated_tokens:
            raise ValueError("limit_tokens: expected baseline total plus allocation")


def _add(left: TokenUsage, right: TokenUsage) -> TokenUsage:
    return TokenUsage(
        left.input + right.input,
        left.output + right.output,
        left.cache_read + right.cache_read,
        left.cache_write + right.cache_write,
    )


def _delta(current: TokenUsage, previous: TokenUsage) -> TokenUsage:
    if not isinstance(current, TokenUsage):
        raise ValueError("usage: expected TokenUsage")
    values = (
        current.input - previous.input,
        current.output - previous.output,
        current.cache_read - previous.cache_read,
        current.cache_write - previous.cache_write,
    )
    if any(value < 0 for value in values):
        raise ValueError("usage: cumulative counters must not decrease")
    return TokenUsage(*values)


class ReviewBudgetLedger:
    """Fixed fair quotas, with reservations and actual usage across attempts."""

    def __init__(self, persona_names: tuple[str, ...], settings: BudgetSettings, *,
                 reserved_allocations: Mapping[str, int] | None = None,
                 phase_allowances: Mapping[str, int] | None = None,
                 protect_reservations: bool = False) -> None:
        if not isinstance(persona_names, tuple) or not persona_names:
            raise ValueError("persona_names: expected a nonempty tuple")
        for persona in persona_names:
            _persona(persona)
        if len(set(persona_names)) != len(persona_names):
            raise ValueError("persona_names: duplicate persona")
        if not isinstance(settings, BudgetSettings):
            raise ValueError("settings: expected BudgetSettings")
        _integer(settings.per_persona_tokens, "per_persona_tokens", positive=True)
        _integer(settings.review_max_tokens, "review_max_tokens", positive=True)
        self._names = persona_names
        self._settings = settings
        reserved = dict(reserved_allocations or {})
        for name, allocation in reserved.items():
            if name not in persona_names:
                raise ValueError("reservation: expected configured persona")
            _integer(allocation, "reservation", positive=True)
        phases = dict(phase_allowances or {})
        for phase, allowance in phases.items():
            _text(phase, "phase")
            _integer(allowance, "phase allowance", positive=True)
        ordinary = tuple(name for name in persona_names if name not in reserved)
        remaining = settings.review_max_tokens - sum(reserved.values()) - sum(phases.values())
        if not ordinary or remaining <= 0:
            raise ValueError("reservation: must leave discovery capacity")
        total = min(remaining, len(ordinary) * settings.per_persona_tokens)
        quotient, remainder = divmod(total, len(ordinary))
        self._allocations = {
            name: quotient + (index < remainder) for index, name in enumerate(ordinary)
        } | reserved
        self._persona_usage = dict.fromkeys(persona_names, TokenUsage())
        # Phase allowances are separate pools: their sessions never spend a persona's grant.
        self._phases = phases
        self._phase_usage = dict.fromkeys(phases, TokenUsage())
        self._session_phase: dict[str, str] = {}
        # Opt-in (implied by a phase allowance): another participant's overshoot past its own
        # grant cannot shrink a later grant. Every grant stays within its share of the ceiling.
        self._protected = bool(protect_reservations or phases)
        self._sessions: dict[str, tuple[str, TokenUsage]] = {}
        # What each settled session's backend reported in dollars; absent means unknown.
        self._costs: dict[str, SessionCost] = {}
        self._active: dict[str, BudgetLease] = {}
        self._usage = TokenUsage()
        self._accounting_complete = True
        # Sessions whose real usage may exceed what they reported, until charged in full.
        self._uncertain: set[str] = set()
        # The unreported remainder charged for such a session: (persona, tokens).
        self._charged: dict[str, tuple[str, int]] = {}

    @property
    def allocations(self) -> Mapping[str, int]:
        return MappingProxyType(self._allocations)

    @property
    def usage(self) -> TokenUsage:
        return self._usage

    @property
    def cost(self) -> SessionCost:
        """Reported dollars across every session that used tokens, or unknown.

        One session with usage and no reported cost makes the whole review unknown: a
        partial sum would read as a total. A review that used nothing has nothing reported.
        """
        total: SessionCost | None = None
        for key, (_, usage) in sorted(self._sessions.items()):
            if usage.total == 0:
                continue
            cost = self._costs.get(key, SessionCost())
            total = cost if total is None else total + cost
        return SessionCost() if total is None else total

    @property
    def exhausted(self) -> bool:
        return self._usage.total >= self._settings.review_max_tokens

    @property
    def accounting_complete(self) -> bool:
        return self._accounting_complete

    def admits(self, *, continuing: bool = False) -> bool:
        """Whether what is known about past usage allows any new session."""
        return self._accounting_complete or (continuing and not self._uncertain)

    def _room(self) -> int:
        """Ceiling capacity left for a new grant, net of live leases."""
        held = (sum(self._remaining(lease) for lease in self._active.values())
                + sum(tokens for _, tokens in self._charged.values()))
        if not self._protected:
            return self._settings.review_max_tokens - self.usage.total - held
        entitled = sum(min(self._persona_usage[name].total, self._allocations[name])
                       for name in self._names) + sum(
            min(self._phase_usage[phase].total, allowance)
            for phase, allowance in self._phases.items())
        return self._settings.review_max_tokens - entitled - held

    def _remaining(self, lease: BudgetLease) -> int:
        return max(0, lease.limit_tokens - self._sessions[lease.session_key][1].total)

    def admit(
        self, persona: str, session_key: str, baseline: TokenUsage = TokenUsage(), *,
        remaining_tasks: int = 1, continuing: bool = False,
    ) -> BudgetLease | None:
        """Grant one session its share, or None when nothing more may start.

        Uncertain usage normally ends admission. ``continuing`` accepts it when each
        uncertain session was charged its whole allowance, so the ceiling still holds.
        """
        _integer(remaining_tasks, "remaining_tasks", positive=True)
        _persona(persona)
        if persona not in self._allocations:
            raise ValueError("persona: expected a configured persona")
        _text(session_key, "session_key")
        if not isinstance(baseline, TokenUsage):
            raise ValueError("baseline: expected TokenUsage")
        previous = self._sessions.get(session_key)
        if previous is None:
            if baseline != TokenUsage():
                raise ValueError("baseline: a fresh session must start at zero")
        elif previous != (persona, baseline):
            raise ValueError("baseline: expected this persona's exact session high-water vector")
        if session_key in self._session_phase:
            raise ValueError("session_key: a phase session is admitted only from its phase")
        if (not self.admits(continuing=continuing) or (self.exhausted and not self._protected)
                or persona in self._active):
            return None
        available = (self._allocations[persona] - self._persona_usage[persona].total
                     - sum(tokens for name, tokens in self._charged.values() if name == persona))
        grant = min(available, max(0, self._room()))
        if grant <= 0:
            return None
        # An unused share is available to later tasks. Round up the first share.
        grant = (grant + remaining_tasks - 1) // remaining_tasks
        lease = BudgetLease(persona, session_key, baseline, baseline.total + grant, grant)
        self._sessions[session_key] = (persona, baseline)
        self._active[persona] = lease
        return lease

    def admit_phase(
        self, phase: str, requests: tuple[tuple[str, str], ...]
    ) -> tuple[BudgetLease, ...] | None:
        """Admit fresh concurrent sessions from one phase allowance, all or none.

        The unreserved remainder is split evenly in request order (remainder to the earlier
        request), bounded by the review ceiling. A session past its share is measured, not
        refunded, so a later admission sees only what is actually left.
        """
        if phase not in self._phases:
            raise ValueError("phase: expected a configured phase allowance")
        if not isinstance(requests, tuple) or not requests:
            raise ValueError("requests: expected a nonempty tuple")
        personas = []
        for request in requests:
            if not isinstance(request, tuple) or len(request) != 2:
                raise ValueError("requests: expected (persona, session_key) pairs")
            persona, session_key = request
            _persona(persona)
            if persona not in self._allocations:
                raise ValueError("persona: expected a configured persona")
            _text(session_key, "session_key")
            if session_key in self._sessions:
                raise ValueError("session_key: a phase session must be fresh")
            personas.append(persona)
        if len(set(personas)) != len(personas):
            raise ValueError("requests: duplicate persona")
        if (not self.accounting_complete
                or any(persona in self._active for persona in personas)):
            return None
        in_phase = sum(self._remaining(lease) for lease in self._active.values()
                       if self._session_phase.get(lease.session_key) == phase)
        pool = min(self._phases[phase] - self._phase_usage[phase].total - in_phase,
                   self._room())
        if pool <= 0:
            return None
        quotient, remainder = divmod(pool, len(requests))
        if quotient <= 0:
            return None
        leases = []
        for index, (persona, session_key) in enumerate(requests):
            grant = quotient + (index < remainder)
            lease = BudgetLease(persona, session_key, TokenUsage(), grant, grant)
            self._sessions[session_key] = (persona, TokenUsage())
            self._session_phase[session_key] = phase
            self._active[persona] = lease
            leases.append(lease)
        return tuple(leases)

    def _validate_lease(self, lease: BudgetLease) -> None:
        if not isinstance(lease, BudgetLease) or self._active.get(lease.persona) is not lease:
            raise ValueError("lease: expected the active ledger-issued lease")

    def mark_uncertain(self, lease: BudgetLease) -> None:
        """Seal new admission immediately, without invalidating admitted accounting."""
        self._validate_lease(lease)
        self._accounting_complete = False
        self._uncertain.add(lease.session_key)

    def observe(self, lease: BudgetLease, cumulative_usage: TokenUsage) -> None:
        self._validate_lease(lease)
        previous = self._sessions[lease.session_key][1]
        delta = _delta(cumulative_usage, previous)
        self._sessions[lease.session_key] = (lease.persona, cumulative_usage)
        phase = self._session_phase.get(lease.session_key)
        if phase is None:
            self._persona_usage[lease.persona] = _add(self._persona_usage[lease.persona], delta)
        else:
            self._phase_usage[phase] = _add(self._phase_usage[phase], delta)
        self._usage = _add(self._usage, delta)

    def settle(
        self, lease: BudgetLease, final_usage: TokenUsage, accounting_complete: bool,
        cost: SessionCost | None = None,
    ) -> None:
        self._validate_lease(lease)
        _boolean(accounting_complete, "accounting_complete")
        if cost is not None and not isinstance(cost, SessionCost):
            raise ValueError("cost: expected SessionCost")
        self.observe(lease, final_usage)
        # Cumulative for the session, like its usage: a resumed attempt replaces it.
        self._costs[lease.session_key] = SessionCost() if cost is None else cost
        del self._active[lease.persona]
        self._accounting_complete = self._accounting_complete and accounting_complete
        if not accounting_complete:
            self._uncertain.add(lease.session_key)

    def charge_in_full(self, lease: BudgetLease) -> None:
        """Count a settled, uncertain session as having used its whole allowance.

        Reported usage and ``accounting_complete`` stay as they were. Only the capacity
        left for later grants shrinks, so a session that spent more than it reported
        cannot push the review past its ceiling.
        """
        if lease.session_key not in self._uncertain or lease in self._active.values():
            raise ValueError("lease: expected a settled lease with uncertain usage")
        self._uncertain.remove(lease.session_key)
        self._charged[lease.session_key] = (lease.persona, self._remaining(lease))

    def snapshot(self) -> dict[str, object]:
        document = self._snapshot()
        if self._charged:
            document["charged_in_full"] = [
                {"session_key": key, "persona": persona, "unreported_tokens": tokens}
                for key, (persona, tokens) in sorted(self._charged.items())
            ]
        if self._phases:
            # Only a configured phase allowance changes the established snapshot shape.
            configured = document["configured"]
            assert isinstance(configured, dict)
            configured["phase_allowances"] = dict(self._phases)
            document["phases"] = [
                {
                    "phase": phase,
                    "allocated_tokens": allowance,
                    "usage": self._phase_usage[phase].to_dict(),
                    "exhausted": self._phase_usage[phase].total >= allowance,
                    "overshoot_tokens": max(0, self._phase_usage[phase].total - allowance),
                }
                for phase, allowance in self._phases.items()
            ]
            sessions = document["sessions"]
            assert isinstance(sessions, list)
            for session in sessions:
                if (phase := self._session_phase.get(session["session_key"])) is not None:
                    session["phase"] = phase
        return document

    def _snapshot(self) -> dict[str, object]:
        return {
            "configured": {
                "review_max_tokens": self._settings.review_max_tokens,
                "per_persona_tokens": self._settings.per_persona_tokens,
            },
            "allocations": dict(self._allocations),
            "usage": self.usage.to_dict(),
            "cost": self.cost.to_dict(),
            "personas": [
                {
                    "persona": name,
                    "allocated_tokens": self._allocations[name],
                    "usage": self._persona_usage[name].to_dict(),
                    "exhausted": self._persona_usage[name].total >= self._allocations[name],
                    "overshoot_tokens": max(
                        0, self._persona_usage[name].total - self._allocations[name]
                    ),
                }
                for name in self._names
            ],
            "sessions": [
                {"session_key": key, "persona": persona, "usage": usage.to_dict(),
                 "cost": self._costs.get(key, SessionCost()).to_dict()}
                for key, (persona, usage) in sorted(self._sessions.items())
            ],
            "active_reservations": [
                {
                    "persona": name,
                    "session_key": lease.session_key,
                    "baseline": lease.baseline.to_dict(),
                    "allocated_tokens": lease.allocated_tokens,
                    "limit_tokens": lease.limit_tokens,
                    "remaining_tokens": self._remaining(lease),
                }
                for name in self._names
                if (lease := self._active.get(name)) is not None
            ],
            "accounting_complete": self.accounting_complete,
            "exhausted": self.exhausted,
            "overshoot_tokens": max(0, self.usage.total - self._settings.review_max_tokens),
        }
