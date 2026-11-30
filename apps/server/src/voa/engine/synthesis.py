"""Synthesis: a second layer over scenario states (ADR-0012).

A synthesis never reads observations. It evaluates a rule over the current scenario
states with three-valued logic, so an `unknown` scenario is never treated as true or
false, and keeps its own state machine with the same states and decisions as a
scenario. Pure and deterministic: no I/O, no wall clock (INV-05, INV-06).
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from voa.contracts.decision import ReasonCode
from voa.contracts.enums import RiskState
from voa.engine.ports import IdFactory
from voa.engine.profile import AllOf, AnyOf, AtLeast, Rule, StateCondition, SynthesisProfile

Truth = Literal["true", "false", "unknown"]


def evaluate(rule: Rule, states: Mapping[str, RiskState]) -> Truth:
    """Kleene three-valued logic over scenario states."""
    if isinstance(rule, StateCondition):
        state = states[rule.scenario]
        if state in rule.states:
            return "true"
        return "unknown" if state == "unknown" else "false"
    if isinstance(rule, AllOf):
        values = [evaluate(child, states) for child in rule.all_of]
        if "false" in values:
            return "false"
        return "unknown" if "unknown" in values else "true"
    if isinstance(rule, AnyOf):
        values = [evaluate(child, states) for child in rule.any_of]
        if "true" in values:
            return "true"
        return "unknown" if "unknown" in values else "false"
    assert isinstance(rule, AtLeast)
    values = [evaluate(child, states) for child in rule.at_least.of]
    true_count = values.count("true")
    if true_count >= rule.at_least.n:
        return "true"
    if true_count + values.count("unknown") < rule.at_least.n:
        return "false"
    return "unknown"


def true_conditions(rule: Rule, states: Mapping[str, RiskState]) -> list[str]:
    """Scenarios whose state conditions are true now: the synthesis's sources, in rule order."""
    if isinstance(rule, StateCondition):
        return [rule.scenario] if states[rule.scenario] in rule.states else []
    children = (
        rule.all_of
        if isinstance(rule, AllOf)
        else rule.any_of
        if isinstance(rule, AnyOf)
        else rule.at_least.of
    )
    found: list[str] = []
    for child in children:
        for scenario_id in true_conditions(child, states):
            if scenario_id not in found:
                found.append(scenario_id)
    return found


@dataclass(frozen=True)
class SynthesisTransition:
    previous_state: RiskState
    state: RiskState
    reason_codes: tuple[ReasonCode, ...]
    risk_event_id: str | None
    sources: tuple[str, ...]  # scenario IDs whose conditions held


@dataclass
class SynthesisStateMachine:
    """At most one transition per call; starts `unknown` like a scenario (ADR-0012 §3).

    `evidence_ready` says whether the sources have fresh evidence; without it the
    synthesis cannot reach `warning` (INV-01, INV-02).
    """

    synthesis: SynthesisProfile
    ids: IdFactory
    state: RiskState = field(default="unknown", init=False)
    risk_event_id: str | None = field(default=None, init=False)
    true_since_mono_ns: int | None = field(default=None, init=False)

    def advance(
        self,
        *,
        now_mono_ns: int,
        states: Mapping[str, RiskState],
        evidence_ready: Callable[[list[str]], bool],
    ) -> SynthesisTransition | None:
        truth = evaluate(self.synthesis.when, states)
        sources = tuple(true_conditions(self.synthesis.when, states))
        if truth == "true":
            if self.true_since_mono_ns is None:
                self.true_since_mono_ns = now_mono_ns
        else:
            self.true_since_mono_ns = None

        if truth == "unknown":
            if self.state == "unknown":
                return None
            return self._move(
                "unknown", ("synthesis_input_unknown",), sources, end=self.state == "resolved"
            )
        if truth == "false":
            if self.state in ("candidate", "unknown"):
                return self._move("clear", ("synthesis_condition_cleared",), sources, end=True)
            if self.state == "warning":
                return self._move("resolved", ("synthesis_condition_cleared",), sources)
            if self.state == "resolved":
                return self._move("clear", ("episode_closed",), sources, end=True)
            return None

        # truth == "true"
        assert self.true_since_mono_ns is not None
        sustained = now_mono_ns - self.true_since_mono_ns >= self.synthesis.sustain_ms * 1_000_000
        ready = evidence_ready(list(sources))
        if self.state in ("clear", "resolved"):
            if sustained and ready:  # sustain_ms 0: straight to warning
                return self._move("warning", ("synthesis_condition_met",), sources, start=True)
            return self._move("candidate", ("synthesis_condition_met",), sources, start=True)
        if self.state == "unknown":  # never unknown -> warning (INV-03)
            return self._move(
                "candidate", ("synthesis_condition_met",), sources, start=self.risk_event_id is None
            )
        if self.state == "candidate" and sustained and ready:
            return self._move("warning", ("synthesis_sustained",), sources)
        return None

    def _move(
        self,
        state: RiskState,
        reasons: tuple[ReasonCode, ...],
        sources: tuple[str, ...],
        *,
        start: bool = False,
        end: bool = False,
    ) -> SynthesisTransition:
        previous = self.state
        if start:
            self.risk_event_id = self.ids.new("risk")
        event_id = self.risk_event_id
        if end:
            self.risk_event_id = None
        self.state = state
        return SynthesisTransition(previous, state, reasons, event_id, sources)
