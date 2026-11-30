"""Event ground truth `voa.labels/1` and alert scoring (ADR-0013 §3~§5; NFR-02, T-R14, T-R20).

A label file names the video by the SHA-256 of its bytes and lists the time ranges
(seconds from the start) in which an event such as a fire is really visible. Alerts
are scored against those ranges:

- hit: an alert at t with `start_s <= t <= end_s + grace_s`; several alerts in one
  range count as one hit and none of them is a false alert
- false alert: an alert in no range
- `event_recall` = ranges with a hit / ranges, `false_alerts_per_hour` = false alerts
  per hour of non-event time, `first_alert_latency_s` = first hit - `start_s`
- a range labelled `ignore` is unclear to a person: it is not an event, its alerts are
  neither hits nor false alerts, and its time is not non-event time (TASK-34C)
- `by_label`: recall and latency for each label, e.g. `fire_far` and `fire_near`

A value that cannot be measured stays `TBD` (AGENTS rule 10). Pure: no I/O except
`load_labels` and `sha256_file`, which read the file they are given.
"""

import hashlib
import json
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

FORMAT = "voa.labels/1"
IGNORE = "ignore"  # a range left out of scoring (TASK-34C)
SOURCE_FORMAT = "voa.frames-source/1"
TBD = "TBD"

_STRICT = ConfigDict(extra="forbid", frozen=True, strict=False)


class LabelsError(ValueError):
    """The label file is unusable. Messages name the rule, never a host path."""


class VideoRef(BaseModel):
    model_config = _STRICT
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: str = Field(min_length=1, max_length=255)
    duration_s: float = Field(gt=0)


class Segment(BaseModel):
    model_config = _STRICT
    start_s: float = Field(ge=0)
    end_s: float
    label: str = Field(pattern=r"^[A-Za-z0-9_-]+$")

    @model_validator(mode="after")
    def _ordered(self) -> "Segment":
        if self.end_s <= self.start_s:
            raise ValueError("segment end_s must be greater than start_s")
        return self


class Labels(BaseModel):
    model_config = _STRICT
    format: Literal["voa.labels/1"]
    video: VideoRef
    segments: list[Segment]

    @model_validator(mode="after")
    def _segments_fit(self) -> "Labels":
        previous_end: float | None = None
        for segment in self.segments:
            if segment.end_s > self.video.duration_s:
                raise ValueError("a segment ends after the video")
            if previous_end is not None and segment.start_s < previous_end:
                raise ValueError("segments must be in time order and must not overlap")
            previous_end = segment.end_s
        return self

    @property
    def events(self) -> list["Segment"]:
        return [segment for segment in self.segments if segment.label != IGNORE]

    @property
    def ignored(self) -> list["Segment"]:
        return [segment for segment in self.segments if segment.label == IGNORE]

    @property
    def event_s(self) -> float:
        return sum(segment.end_s - segment.start_s for segment in self.events)

    @property
    def ignore_s(self) -> float:
        return sum(segment.end_s - segment.start_s for segment in self.ignored)


def parse_labels(data: object) -> Labels:
    try:
        return Labels.model_validate(data)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "labels"
        raise LabelsError(f"labels invalid at {where}: {first['msg']}") from None


def load_labels(path: str | Path) -> Labels:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise LabelsError("labels file not found") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise LabelsError("labels file is not valid JSON") from None
    return parse_labels(data)


def sha256_file(path: str | Path, *, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while block := handle.read(chunk):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class AlertAt:
    """An alert the engine produced, at `t_s` seconds from the start of the video."""

    t_s: float
    scenario_id: str


def _segment_for(t_s: float, segments: list[Segment], grace_s: float) -> int | None:
    for index, segment in enumerate(segments):  # inside a range wins over a grace tail
        if segment.start_s <= t_s <= segment.end_s:
            return index
    for index in reversed(range(len(segments))):
        segment = segments[index]
        if segment.end_s < t_s <= segment.end_s + grace_s:
            return index
    return None


def _latency(values: list[float]) -> dict[str, object]:
    return {
        "n": len(values),
        "p50": round(statistics.median(values), 3) if values else TBD,
        "max": round(max(values), 3) if values else TBD,
    }


def score(
    labels: Labels,
    alerts: Iterable[AlertAt],
    *,
    targets: Iterable[str] | None = None,
    grace_s: float = 0.0,
) -> dict[str, object]:
    """Metrics and the per-range details for one run (deterministic)."""
    if grace_s < 0:
        raise ValueError("grace_s must be >= 0")
    wanted = set(targets) if targets is not None else None
    scored = sorted(
        (a for a in alerts if wanted is None or a.scenario_id in wanted),
        key=lambda a: (a.t_s, a.scenario_id),
    )
    segments = labels.events
    ignored = labels.ignored
    first_hit: dict[int, float] = {}
    false_alerts: list[dict[str, object]] = []
    ignored_alerts = 0
    for alert in scored:
        index = _segment_for(alert.t_s, segments, grace_s)
        if index is None:
            if any(s.start_s <= alert.t_s <= s.end_s for s in ignored):
                ignored_alerts += 1
            else:
                false_alerts.append({"t_s": round(alert.t_s, 3), "scenario_id": alert.scenario_id})
        elif index not in first_hit:
            first_hit[index] = alert.t_s

    latencies = [first_hit[i] - segments[i].start_s for i in sorted(first_hit)]
    non_event_s = labels.video.duration_s - labels.event_s - labels.ignore_s
    by_label: dict[str, dict[str, object]] = {}
    for name in sorted({s.label for s in segments}):
        indexes = [i for i, s in enumerate(segments) if s.label == name]
        hits = [i for i in indexes if i in first_hit]
        by_label[name] = {
            "segments": len(indexes),
            "hit_segments": len(hits),
            "event_recall": round(len(hits) / len(indexes), 4),
            "first_alert_latency_s": _latency([first_hit[i] - segments[i].start_s for i in hits]),
        }
    return {
        "event_recall": round(len(first_hit) / len(segments), 4) if segments else TBD,
        "false_alerts_per_hour": (
            round(len(false_alerts) / (non_event_s / 3600), 3) if non_event_s > 0 else TBD
        ),
        "first_alert_latency_s": _latency(latencies),
        "by_label": by_label,
        "segments": len(segments),
        "hit_segments": len(first_hit),
        "missed_segments": [
            {"start_s": s.start_s, "end_s": s.end_s, "label": s.label}
            for i, s in enumerate(segments)
            if i not in first_hit
        ],
        "alerts": len(scored),
        "false_alerts": false_alerts,
        "ignored_alerts": ignored_alerts,
        "event_s": round(labels.event_s, 3),
        "ignore_s": round(labels.ignore_s, 3),
        "non_event_s": round(non_event_s, 3),
        "grace_s": grace_s,
        "targets": sorted(wanted) if wanted is not None else "all",
    }
