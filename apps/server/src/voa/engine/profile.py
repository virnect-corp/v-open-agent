"""Validated policy configuration, without file I/O (SPEC 4.9, INV-06)."""

from dataclasses import dataclass
from typing import Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from voa.contracts.enums import MotionClass, QualityFlag, RiskState, Severity, SourceKind
from voa.contracts.types import MODEL_CONFIG, BBox, Id, Score

ProfileErrorCode = Literal["file_not_found", "yaml_invalid", "profile_invalid"]


@dataclass(frozen=True)
class ProfileError:
    """Safe failure value passed to the engine instead of a valid profile."""

    code: ProfileErrorCode
    detail: str


class PolicyParams(BaseModel):
    model_config = MODEL_CONFIG

    min_score: Score
    roi_min_overlap: Score
    confirm_frames: int = Field(ge=1)
    clear_frames: int = Field(ge=1)
    staleness_ms: int = Field(gt=0)
    unknown_after_ms: int
    warning_ttl_ms: int = Field(gt=0)
    window_ms: int
    window_max_items: int = Field(ge=1)

    @model_validator(mode="after")
    def _timing_order(self) -> "PolicyParams":
        if self.unknown_after_ms < self.staleness_ms:
            raise ValueError("unknown_after_ms must be >= staleness_ms")
        if self.window_ms < self.unknown_after_ms:
            raise ValueError("window_ms must be >= unknown_after_ms")
        return self


class ScenarioProfile(BaseModel):
    model_config = MODEL_CONFIG

    id: Id
    required_kinds: list[SourceKind]
    required_models: dict[SourceKind, Id]  # source_kind -> model_id (ADR-0004)
    required_streams: list[Id]
    labels: list[str]
    motion_classes: list[MotionClass]
    roi: BBox
    blocking_flags: list[QualityFlag]
    warning_text: str = Field(min_length=1)
    severity: Severity
    # ADR-0012: false = decisions only, a synthesis alerts instead (default keeps old missions)
    alert: bool = True

    @field_validator("warning_text")
    @classmethod
    def _nonblank_warning(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("warning_text must not be blank")
        return value

    @model_validator(mode="after")
    def _kind_and_motion_rules(self) -> "ScenarioProfile":
        if self.required_kinds == ["object_detection"]:
            if self.motion_classes:
                raise ValueError("detection scenarios require empty motion_classes")
        elif self.required_kinds == ["object_detection", "track_state"]:
            if not self.motion_classes:
                raise ValueError("track scenarios require motion_classes")
        else:
            raise ValueError("unsupported required_kinds combination")
        if set(self.required_models) != set(self.required_kinds):
            raise ValueError("required_models must name one model for each required kind")
        return self


# --- ADR-0012 synthesis rules: conditions over scenario states only ---


class StateCondition(BaseModel):
    """True when the scenario's current state is one of `in`."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)
    scenario: Id
    states: list[RiskState] = Field(alias="in", min_length=1)


class AllOf(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    all_of: "list[Rule]" = Field(min_length=1)


class AnyOf(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    any_of: "list[Rule]" = Field(min_length=1)


class AtLeastSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    n: int = Field(ge=1)
    of: "list[Rule]" = Field(min_length=1)

    @model_validator(mode="after")
    def _n_fits(self) -> "AtLeastSpec":
        if self.n > len(self.of):
            raise ValueError("at_least.n must not exceed the number of rules")
        return self


class AtLeast(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    at_least: AtLeastSpec


Rule = Union[StateCondition, AllOf, AnyOf, AtLeast]  # noqa: UP007 - recursive forward refs
AllOf.model_rebuild()
AnyOf.model_rebuild()
AtLeastSpec.model_rebuild()


def rule_scenarios(rule: Rule) -> set[str]:
    """Scenario IDs a rule refers to."""
    if isinstance(rule, StateCondition):
        return {rule.scenario}
    children = (
        rule.all_of
        if isinstance(rule, AllOf)
        else rule.any_of
        if isinstance(rule, AnyOf)
        else rule.at_least.of
    )
    return set().union(*(rule_scenarios(child) for child in children))


class SynthesisProfile(BaseModel):
    """A second-layer judgement over scenario states (ADR-0012)."""

    model_config = MODEL_CONFIG

    id: Id
    severity: Severity
    warning_text: str = Field(min_length=1)
    when: Rule
    sustain_ms: int = Field(default=0, ge=0)

    @field_validator("warning_text")
    @classmethod
    def _nonblank_warning(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("warning_text must not be blank")
        return value


class PolicyProfile(BaseModel):
    model_config = MODEL_CONFIG

    profile_id: Id
    profile_version: int
    degraded_notice_text: str = Field(min_length=1)
    params: PolicyParams
    scenarios: list[ScenarioProfile] = Field(min_length=1)
    syntheses: list[SynthesisProfile] = Field(default_factory=list)  # ADR-0012

    @field_validator("degraded_notice_text")
    @classmethod
    def _nonblank_notice(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("degraded_notice_text must not be blank")
        return value

    @model_validator(mode="after")
    def _unique_scenario_ids(self) -> "PolicyProfile":
        ids = [scenario.id for scenario in self.scenarios]
        if len(ids) != len(set(ids)):
            raise ValueError("scenario IDs must be unique")
        return self

    @model_validator(mode="after")
    def _syntheses_refer_to_scenarios(self) -> "PolicyProfile":
        """ADR-0012 §6: known scenarios, unique IDs, every silent scenario feeds a synthesis."""
        scenario_ids = {scenario.id for scenario in self.scenarios}
        synthesis_ids = [synthesis.id for synthesis in self.syntheses]
        if len(synthesis_ids) != len(set(synthesis_ids)) or scenario_ids & set(synthesis_ids):
            raise ValueError("synthesis IDs must be unique and differ from scenario IDs")
        used: set[str] = set()
        for synthesis in self.syntheses:
            referenced = rule_scenarios(synthesis.when)
            if not referenced <= scenario_ids:
                raise ValueError("a synthesis refers to an unknown scenario")
            used |= referenced
        silent = {scenario.id for scenario in self.scenarios if not scenario.alert}
        if not silent <= used:
            raise ValueError("a scenario with alert: false must feed a synthesis")
        return self
