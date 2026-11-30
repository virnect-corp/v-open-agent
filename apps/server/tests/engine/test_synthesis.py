"""TASK-52 synthesis: a second layer over scenario states (ADR-0012)."""

import itertools
from typing import Any

import pytest
from pydantic import ValidationError

from tests.engine.test_multi_model import Camera, engine_for, profile
from voa.contracts.decision import RiskDecision
from voa.contracts.enums import RiskState
from voa.engine.profile import PolicyProfile, SynthesisProfile
from voa.engine.synthesis import evaluate

MS = 1_000_000
FIRE, SMOKE, SUSPECTED = "fire_in_view", "smoke_in_view", "fire_suspected"


def rule(data: dict[str, Any]) -> Any:
    return SynthesisProfile.model_validate(
        {"id": "s", "severity": "attention", "warning_text": "x", "when": data}
    ).when


def cond(scenario: str) -> dict[str, Any]:
    return {"scenario": scenario, "in": ["warning"]}


STATE_OF = {"true": "warning", "false": "clear", "unknown": "unknown"}


# --- three-valued logic (Kleene) ---


@pytest.mark.parametrize(("a", "b"), list(itertools.product(STATE_OF, repeat=2)))
def test_all_of_and_any_of_truth_tables(a: str, b: str) -> None:
    states: dict[str, RiskState] = {"a": STATE_OF[a], "b": STATE_OF[b]}  # type: ignore[dict-item]
    both = rule({"all_of": [cond("a"), cond("b")]})
    either = rule({"any_of": [cond("a"), cond("b")]})
    expected_all = "false" if "false" in (a, b) else "unknown" if "unknown" in (a, b) else "true"
    expected_any = "true" if "true" in (a, b) else "unknown" if "unknown" in (a, b) else "false"
    assert evaluate(both, states) == expected_all
    assert evaluate(either, states) == expected_any


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (("true", "true", "false"), "true"),
        (("true", "false", "false"), "false"),
        (("true", "unknown", "false"), "unknown"),
        (("unknown", "unknown", "false"), "unknown"),
        (("false", "false", "unknown"), "false"),
    ],
)
def test_at_least_two_of_three(values: tuple[str, ...], expected: str) -> None:
    names = ["a", "b", "c"]
    states: dict[str, RiskState] = {n: STATE_OF[v] for n, v in zip(names, values, strict=True)}  # type: ignore[misc]
    two = rule({"at_least": {"n": 2, "of": [cond(n) for n in names]}})
    assert evaluate(two, states) == expected


def test_a_nested_rule_keeps_unknown() -> None:
    nested = rule({"any_of": [{"all_of": [cond("a"), cond("b")]}, cond("c")]})
    assert evaluate(nested, {"a": "warning", "b": "unknown", "c": "clear"}) == "unknown"
    assert evaluate(nested, {"a": "warning", "b": "unknown", "c": "warning"}) == "true"


# --- validation (ADR-0012 §6) ---


def synthesis_profile(**change: Any) -> dict[str, Any]:
    data = profile("fire_smoke_synthesis.yaml").model_dump(mode="json", by_alias=True)
    data.update(change)
    return data


def test_the_fixture_profile_is_valid() -> None:
    PolicyProfile.model_validate(synthesis_profile())


@pytest.mark.parametrize(
    "change",
    [
        {"when": {"all_of": [{"scenario": "nope", "in": ["warning"]}]}},  # unknown scenario
        {"id": FIRE},  # clashes with a scenario ID
        {"when": {"at_least": {"n": 3, "of": [cond(FIRE), cond(SMOKE)]}}},  # n > rules
        {"when": {"all_of": [{"scenario": FIRE, "in": ["burning"]}]}},  # unknown state
    ],
)
def test_bad_syntheses_are_refused(change: dict[str, Any]) -> None:
    data = synthesis_profile()
    data["syntheses"][0].update(change)
    with pytest.raises(ValidationError):
        PolicyProfile.model_validate(data)


def test_a_silent_scenario_must_feed_a_synthesis() -> None:
    data = synthesis_profile(syntheses=[])
    with pytest.raises(ValidationError):
        PolicyProfile.model_validate(data)


# --- engine behaviour ---


def feed(
    camera: Camera, start: int, frames: int, labels: list[str], step_ms: int = 100
) -> list[RiskDecision]:
    decisions: list[RiskDecision] = []
    for i in range(frames):
        now = start + i * step_ms * MS
        decisions += camera.step("fire-detector", now, f"f{now}", labels).decisions
    return decisions


def by(decisions: list[RiskDecision], scenario: str) -> list[RiskDecision]:
    return [d for d in decisions if d.scenario_id == scenario]


def test_fire_and_smoke_raise_one_synthesis_alert_with_traced_evidence() -> None:
    engine = engine_for(profile("fire_smoke_synthesis.yaml"))
    decisions = feed(Camera(engine), 0, 3, ["fire", "smoke"])
    fire = by(decisions, FIRE)[-1]
    smoke = by(decisions, SMOKE)[-1]
    suspected = by(decisions, SUSPECTED)
    assert fire.state == "warning" and fire.alert is None  # silent scenario (alert: false)
    assert smoke.state == "warning" and smoke.alert is None
    assert [d.state for d in suspected] == ["clear", "warning"]  # unknown -> clear -> warning
    warning = suspected[-1]
    assert warning.alert is not None and warning.severity == "attention"
    assert warning.alert.text == "화재로 의심되는 상황입니다. 주변을 확인하세요."
    assert warning.reason_codes == ["synthesis_condition_met"]
    assert warning.evidence_ids and set(warning.evidence_ids) <= set(
        fire.evidence_ids + smoke.evidence_ids
    )
    assert warning.source_risk_event_ids == [fire.risk_event_id, smoke.risk_event_id]
    assert sum(d.alert is not None for d in decisions) == 1
    assert engine.states()[SUSPECTED] == "warning"


def test_without_smoke_the_synthesis_stays_clear() -> None:
    engine = engine_for(profile("fire_smoke_synthesis.yaml"))
    decisions = feed(Camera(engine), 0, 5, ["fire"])
    assert by(decisions, FIRE)[-1].state == "warning"
    assert [d.state for d in by(decisions, SUSPECTED)] == ["clear"]
    assert all(d.alert is None for d in decisions)


def test_an_unknown_scenario_makes_the_synthesis_unknown_not_clear() -> None:
    engine = engine_for(profile("fire_smoke_synthesis.yaml"))
    feed(Camera(engine), 0, 3, ["fire", "smoke"])
    decisions = engine.tick(2_000 * MS)  # input stale beyond unknown_after_ms (1500)
    assert by(decisions, FIRE)[-1].state == "unknown"
    suspected = by(decisions, SUSPECTED)
    assert [d.state for d in suspected] == ["unknown"]
    assert suspected[0].reason_codes == ["synthesis_input_unknown"]


def test_clearing_resolves_then_closes() -> None:
    engine = engine_for(profile("fire_smoke_synthesis.yaml"))
    camera = Camera(engine)
    feed(camera, 0, 3, ["fire", "smoke"])
    decisions = feed(camera, 300 * MS, 4, [])
    assert [d.state for d in by(decisions, SUSPECTED)] == ["resolved", "clear"]
    assert by(decisions, SUSPECTED)[0].reason_codes == ["synthesis_condition_cleared"]


def sustained_profile(sustain_ms: int) -> PolicyProfile:
    data = profile("fire_smoke_synthesis.yaml").model_dump(mode="json", by_alias=True)
    data["syntheses"][0]["sustain_ms"] = sustain_ms
    return PolicyProfile.model_validate(data)


def test_sustain_ms_boundary() -> None:
    engine = engine_for(sustained_profile(1_000))
    camera = Camera(engine)
    decisions = feed(camera, 0, 3, ["fire", "smoke"])  # true from t=200 ms
    assert by(decisions, SUSPECTED)[-1].state == "candidate"
    decisions = feed(camera, 300 * MS, 9, ["fire", "smoke"])  # up to t=1100 ms
    assert [d.state for d in by(decisions, SUSPECTED)] == []  # t=1100: 900 ms held
    decisions = feed(camera, 1_200 * MS, 1, ["fire", "smoke"])  # exactly 1000 ms
    assert [d.state for d in by(decisions, SUSPECTED)] == ["warning"]
    assert by(decisions, SUSPECTED)[0].reason_codes == ["synthesis_sustained"]


def test_stale_evidence_cannot_raise_a_synthesis_warning() -> None:
    engine = engine_for(sustained_profile(1_100))
    camera = Camera(engine)
    feed(camera, 0, 3, ["fire", "smoke"])  # true from 200 ms, last frame at 200 ms
    # 1300 ms: sustained (1100) but the evidence is 1100 ms old (staleness 1000), scenarios
    # still warning (unknown only after 1500 ms)
    decisions = engine.tick(1_300 * MS)
    assert by(decisions, SUSPECTED) == []
    assert engine.states()[SUSPECTED] == "candidate"
    assert engine.states()[FIRE] == "warning"


def test_same_input_gives_the_same_decisions() -> None:
    def run() -> list[str]:
        engine = engine_for(profile("fire_smoke_synthesis.yaml"))
        camera = Camera(engine)
        decisions = feed(camera, 0, 3, ["fire", "smoke"]) + feed(camera, 300 * MS, 4, [])
        decisions += engine.tick(5_000 * MS)
        return [d.model_dump_json() for d in decisions]

    assert run() == run()


def test_profiles_without_syntheses_are_unchanged() -> None:
    engine = engine_for(profile("two_models.yaml"))
    decisions = feed(Camera(engine), 0, 3, ["fire"])
    assert set(engine.states()) == {"crack_on_surface", "fire_in_view"}
    assert all(d.source_risk_event_ids is None for d in decisions)
    assert [d for d in decisions if d.alert is not None]  # scenario alerts as before
