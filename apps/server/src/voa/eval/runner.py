"""Frames -> provider -> DecisionEngine without a server (ADR-0007 section 6; NFR-02, NFR-03).

Time comes from the frame timestamps and a fixed-epoch clock, IDs are sequential,
so decisions are byte-identical across runs (INV-05). Like the server's tick loop
(VOA_TICK_INTERVAL_MS), `engine.tick` runs every `tick_ms` between frames, so a
gap between frames turns scenarios `unknown` exactly as it would live. Latency is measurement only:
it is collected beside the decisions and never feeds back into them.

`unknown_rate` = processed frames after which at least one scenario was `unknown`,
divided by processed frames. Recall and false alerts per hour are scored against a
`voa.labels/1` ground truth when one is given (ADR-0013); without it they stay `TBD`,
as does end-to-end latency, which needs the server path (AGENTS rule 10).
"""

import os
import platform
import time
from collections.abc import Callable, Iterable, Sized
from dataclasses import asdict, dataclass, field

from voa.contracts.decision import RiskDecision
from voa.contracts.observation import Observation, ObservationDraft
from voa.engine.engine import DecisionEngine
from voa.engine.ports import FixedEpochClock, SequentialIdFactory
from voa.engine.profile import PolicyProfile
from voa.eval.labels import AlertAt, Labels, score
from voa.providers.rtdetr import Frame, RtDetrProvider
from voa.replay.runner import percentile

EVAL_SESSION_ID = "sess_eval"
EVAL_DEVICE_ID = "dev_eval"
TBD = "TBD"


@dataclass(frozen=True)
class EvalReport:
    """PLAN section 4 evaluation report plus the C0 measurements."""

    run_id: str
    code_commit: str
    profile: str
    model_artifacts: list[dict[str, str]]
    hardware: dict[str, object]
    dataset: dict[str, object]
    metrics: dict[str, object]
    measurements: dict[str, object]
    limitations: list[str] = field(default_factory=list)
    ground_truth: dict[str, object] | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class GroundTruth:
    """What to score alerts against (ADR-0013 §5)."""

    labels: Labels
    targets: list[str] | None = None  # None: every alerting scenario and synthesis
    grace_s: float = 0.0
    video_verified: bool = False


@dataclass(frozen=True)
class EvalResult:
    decisions: list[RiskDecision]
    report: EvalReport


def _ms(samples: list[int]) -> dict[str, object]:
    if not samples:
        return {"n": 0, "p50": TBD, "p95": TBD}
    return {
        "n": len(samples),
        "p50": round(percentile(samples, 50) / 1e6, 3),
        "p95": round(percentile(samples, 95) / 1e6, 3),
    }


def _us(samples: list[int]) -> dict[str, object]:
    if not samples:
        return {"n": 0, "p50": TBD, "p95": TBD}
    return {
        "n": len(samples),
        "p50": percentile(samples, 50) // 1000,
        "p95": percentile(samples, 95) // 1000,
    }


def _hardware() -> dict[str, object]:
    return {
        "machine": platform.machine(),
        "system": platform.system(),
        "cpu_count": os.cpu_count(),
        "accelerator": "none",
    }


class FrameReplay:
    """Frames in capture order -> engine, the way the server's tick loop would see them.

    Shared by the CLI runner and the web evaluation (ADR-0013 §6), so both give the same
    decisions for the same detections. Time is the frame's capture time (`k / fps`),
    `engine.tick` runs every `tick_ms` between frames, IDs are sequential (INV-05).
    """

    def __init__(
        self,
        profile: PolicyProfile,
        *,
        tick_ms: int = 100,
        timer: Callable[[], int] = time.perf_counter_ns,
    ) -> None:
        if tick_ms <= 0:
            raise ValueError("tick_ms must be positive")
        self.clock = FixedEpochClock()
        self.engine = DecisionEngine(
            EVAL_SESSION_ID, EVAL_DEVICE_ID, profile, SequentialIdFactory(), self.clock
        )
        self.decisions: list[RiskDecision] = []
        self.alerts: list[AlertAt] = []
        self.step_ns: list[int] = []
        self._tick_ns = tick_ms * 1_000_000
        self._next_tick = self._tick_ns
        self._observations = 0
        self._timer = timer

    def _keep(self, new: list[RiskDecision], now_ns: int) -> None:
        self.decisions.extend(new)
        self.alerts.extend(AlertAt(now_ns / 1e9, d.scenario_id) for d in new if d.alert is not None)

    def add(self, capture_ns: int, drafts: Iterable[ObservationDraft]) -> list[RiskDecision]:
        """One frame's drafts (every model's, in model order); returns the new decisions."""
        before = len(self.decisions)
        while self._next_tick < capture_ns:
            self._keep(self.engine.tick(self._next_tick), self._next_tick)
            self._next_tick += self._tick_ns
        for draft in drafts:
            observation = Observation.from_draft(
                draft,
                observation_id=f"obs_{self._observations:04d}",
                session_id=EVAL_SESSION_ID,
                device_id=EVAL_DEVICE_ID,
                server_received_mono_ns=capture_ns,
                received_at_utc=self.clock.at(capture_ns),
            )
            self._observations += 1
            started = self._timer()
            result = self.engine.step(observation, capture_ns)
            self.step_ns.append(self._timer() - started)
            self._keep(result.decisions, capture_ns)
        return self.decisions[before:]


def run_eval(
    frames: Iterable[Frame],
    provider: RtDetrProvider,
    profile: PolicyProfile,
    *,
    dataset_name: str | None = None,
    fps: float | None = None,
    sha256: str | None = None,
    run_id: str = "local",
    code_commit: str = TBD,
    tick_ms: int = 100,
    timer: Callable[[], int] = time.perf_counter_ns,
    ground_truth: GroundTruth | None = None,
) -> EvalResult:
    replay = FrameReplay(profile, tick_ms=tick_ms, timer=timer)
    provider_ns: list[int] = []
    processed = unknown_frames = 0
    for frame in frames:
        started = timer()
        drafts = provider.process(frame)
        provider_ns.append(timer() - started)
        replay.add(frame.capture_ts_monotonic_ns, drafts)
        processed += 1
        unknown_frames += any(state == "unknown" for state in replay.engine.states().values())
    decisions, alerts, step_ns = replay.decisions, replay.alerts, replay.step_ns

    total = len(frames) if isinstance(frames, Sized) else processed
    metrics: dict[str, object] = {
        "event_recall": TBD,
        "false_alerts_per_hour": TBD,
        "e2e_p95_ms": TBD,
        "unknown_rate": round(unknown_frames / processed, 4) if processed else TBD,
        "unsupported_claim_rate": TBD,
    }
    limitations = [
        "CPU only: Docker Linux arm64 without GPU (ADR-0007)",
        "no ground truth: event_recall and false_alerts_per_hour not measured",
        "no server path: e2e latency not measured",
    ]
    truth: dict[str, object] | None = None
    if ground_truth is not None:
        frame_fps = fps if fps is not None else getattr(frames, "fps", None)
        scored = score(
            ground_truth.labels, alerts, targets=ground_truth.targets, grace_s=ground_truth.grace_s
        )
        metrics["event_recall"] = scored["event_recall"]
        metrics["false_alerts_per_hour"] = scored["false_alerts_per_hour"]
        metrics["first_alert_latency_s"] = scored["first_alert_latency_s"]
        video = ground_truth.labels.video
        truth = {
            "video_sha256": video.sha256,
            "video_duration_s": video.duration_s,
            "video_verified": ground_truth.video_verified,
            "time_resolution_s": round(1 / frame_fps, 4) if frame_fps else TBD,
            **scored,
        }
        limitations[1] = "ground truth: event ranges labelled by a person (ADR-0013)"
        if not ground_truth.video_verified:
            limitations.append("video not verified: labels and frames may not be the same video")
    skipped = getattr(frames, "skipped", 0)
    report = EvalReport(
        run_id=run_id,
        code_commit=code_commit,
        profile=f"{profile.profile_id}@{profile.profile_version}",
        model_artifacts=[
            {"id": provider.model_id, "revision": provider.revision, "sha256": sha256 or TBD}
        ],
        hardware=_hardware(),
        dataset={
            "name": dataset_name or getattr(frames, "name", TBD),
            "frames": total,
            "fps": fps if fps is not None else getattr(frames, "fps", TBD),
        },
        metrics=metrics,
        measurements={
            "provider_ms": _ms(provider_ns),
            "step_us": _us(step_ns),
            "frames": processed,
            "skipped_frames": skipped,
            "decisions": len(decisions),
            "alerts": sum(1 for decision in decisions if decision.alert is not None),
        },
        limitations=limitations,
        ground_truth=truth,
    )
    return EvalResult(decisions, report)
