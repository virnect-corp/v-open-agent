"""TASK-34 event ground truth and scoring (ADR-0013 §3~§5; NFR-02, T-R14, T-R20)."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.integration.test_eval_runner import (
    PROFILE,
    SCENARIO,
    StepTimer,
    decode,
    frames_dir,
    profile,
    provider,
)
from voa.eval.__main__ import main as eval_main
from voa.eval.labels import TBD, AlertAt, LabelsError, load_labels, parse_labels, score
from voa.eval.runner import GroundTruth, run_eval
from voa.simulator.frames import FrameSource

VIDEO = b"synthetic video bytes, not a real video"
SHA = hashlib.sha256(VIDEO).hexdigest()


def labels_dict(segments: list[tuple[float, float]], duration_s: float = 100.0) -> dict[str, Any]:
    return {
        "format": "voa.labels/1",
        "video": {"sha256": SHA, "name": "clip.mp4", "duration_s": duration_s},
        "segments": [{"start_s": a, "end_s": b, "label": "fire"} for a, b in segments],
    }


def alerts(*times: float, scenario: str = "fire_in_view") -> list[AlertAt]:
    return [AlertAt(t, scenario) for t in times]


# --- format ---


def test_a_valid_label_file_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(labels_dict([(10, 20), (30, 40)])), encoding="utf-8")
    labels = load_labels(path)
    assert labels.video.sha256 == SHA and len(labels.segments) == 2 and labels.event_s == 20


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"segments": [(20, 10)]}, "greater than start_s"),  # reversed
        ({"segments": [(5, 5)]}, "greater than start_s"),  # empty range
        ({"segments": [(10, 30), (20, 40)]}, "overlap"),
        ({"segments": [(30, 40), (10, 20)]}, "time order"),
        ({"segments": [(90, 120)]}, "after the video"),
        ({"segments": [(-1, 5)]}, "segments.0.start_s"),
        ({"format": "voa.labels/2"}, "format"),
        ({"sha256": "ABC"}, "video.sha256"),
        ({"extra": 1}, "extra"),
    ],
)
def test_bad_label_files_are_refused(change: dict[str, Any], message: str) -> None:
    data = labels_dict(change.pop("segments", [(10, 20)]))
    if "sha256" in change:
        data["video"]["sha256"] = change.pop("sha256")
    data.update(change)
    with pytest.raises(LabelsError, match=message):
        parse_labels(data)


def test_missing_or_broken_files_name_no_path(tmp_path: Path) -> None:
    with pytest.raises(LabelsError, match="^labels file not found$"):
        load_labels(tmp_path / "nope.json")
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    with pytest.raises(LabelsError, match="^labels file is not valid JSON$"):
        load_labels(tmp_path / "bad.json")


# --- scoring ---


def test_hits_false_alerts_recall_and_rate() -> None:
    labels = parse_labels(labels_dict([(10, 20), (50, 60)], duration_s=3620))
    result = score(labels, alerts(12, 15, 70, 5))
    assert result["event_recall"] == 0.5  # 50~60 missed
    assert result["hit_segments"] == 1
    assert result["false_alerts"] == [
        {"t_s": 5, "scenario_id": "fire_in_view"},
        {"t_s": 70, "scenario_id": "fire_in_view"},
    ]
    assert result["false_alerts_per_hour"] == 2.0  # 2 alerts in 3600 s of non-event time
    assert result["missed_segments"] == [{"start_s": 50, "end_s": 60, "label": "fire"}]
    assert result["first_alert_latency_s"] == {"n": 1, "p50": 2.0, "max": 2.0}


def test_range_edges_and_grace_tail() -> None:
    labels = parse_labels(labels_dict([(10, 20)]))
    assert score(labels, alerts(10.0))["hit_segments"] == 1  # start edge
    assert score(labels, alerts(20.0))["hit_segments"] == 1  # end edge
    late = score(labels, alerts(21.0))
    assert late["hit_segments"] == 0 and late["false_alerts"] == [
        {"t_s": 21.0, "scenario_id": "fire_in_view"}
    ]
    graced = score(labels, alerts(21.0), grace_s=1.0)
    assert graced["hit_segments"] == 1 and graced["false_alerts"] == []
    assert score(labels, alerts(21.01), grace_s=1.0)["hit_segments"] == 0


def test_a_grace_tail_never_steals_an_alert_inside_the_next_range() -> None:
    labels = parse_labels(labels_dict([(10, 20), (21, 30)]))
    result = score(labels, alerts(21.5), grace_s=5)
    assert result["missed_segments"] == [{"start_s": 10, "end_s": 20, "label": "fire"}]


def test_targets_filter_which_alerts_count() -> None:
    labels = parse_labels(labels_dict([(10, 20)]))
    mixed = alerts(12, scenario="smoke_in_view") + alerts(30, scenario="fire_suspected")
    result = score(labels, mixed, targets=["fire_suspected"])
    assert (
        result["alerts"] == 1
        and result["hit_segments"] == 0
        and result["targets"] == ["fire_suspected"]
    )


def test_unmeasurable_values_stay_tbd() -> None:
    quiet = parse_labels(labels_dict([], duration_s=1800))  # a normal scene, no event
    result = score(quiet, alerts(100))
    assert result["event_recall"] == TBD
    assert result["false_alerts_per_hour"] == 2.0
    assert result["first_alert_latency_s"] == {"n": 0, "p50": TBD, "max": TBD}
    all_event = parse_labels(labels_dict([(0, 100)]))
    assert score(all_event, alerts(50))["false_alerts_per_hour"] == TBD


def test_scoring_is_deterministic_and_order_free() -> None:
    labels = parse_labels(labels_dict([(10, 20), (50, 60)]))
    forward = score(labels, alerts(55, 12, 70, 15))
    assert forward == score(labels, list(reversed(alerts(55, 12, 70, 15))))
    assert forward["first_alert_latency_s"] == {"n": 2, "p50": 3.5, "max": 5.0}


# --- runner and CLI ---


def write_labels(tmp_path: Path, segments: list[tuple[float, float]], duration_s: float) -> Path:
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(labels_dict(segments, duration_s)), encoding="utf-8")
    return path


def test_the_runner_scores_its_own_alerts(tmp_path: Path) -> None:
    # 5 fps: person frames 0..5 (0.0~1.0 s) give one warning at frame 2 (0.4 s)
    folder = frames_dir(tmp_path, [b"person"] * 6 + [b"empty"] * 14)
    labels = load_labels(write_labels(tmp_path, [(0.2, 1.0)], duration_s=4.0))
    result = run_eval(
        FrameSource(folder, fps=5, decode=decode),
        provider(),
        profile(),
        timer=StepTimer(),
        ground_truth=GroundTruth(labels),
    )
    truth = result.report.ground_truth
    assert truth is not None
    assert result.report.metrics["event_recall"] == 1.0
    assert result.report.metrics["false_alerts_per_hour"] == 0.0
    assert truth["first_alert_latency_s"] == {"n": 1, "p50": 0.2, "max": 0.2}
    assert truth["video_verified"] is False and truth["time_resolution_s"] == 0.2
    assert any("not verified" in line for line in result.report.limitations)


def cli(tmp_path: Path, folder: Path, *extra: str) -> tuple[int, dict[str, Any] | None]:
    report = tmp_path / "report.json"
    code = eval_main(
        [
            "--frames",
            str(folder),
            "--fps",
            "5",
            "--profile",
            str(PROFILE),
            "--report",
            str(report),
            *extra,
        ]
    )
    return code, json.loads(report.read_text(encoding="utf-8")) if report.exists() else None


@pytest.fixture
def fake_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("voa.eval.__main__.load_detector", lambda *a, **k: provider())
    monkeypatch.setattr(
        "voa.eval.__main__.FrameSource", lambda folder, fps: FrameSource(folder, fps, decode=decode)
    )


def source_json(folder: Path, sha: str = SHA, fps: float = 5.0) -> None:
    data = {
        "format": "voa.frames-source/1",
        "video": {"sha256": sha, "name": "clip.mp4", "duration_s": 4.0},
        "fps": fps,
    }
    (folder / "source.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.usefixtures("fake_detector")
def test_cli_verifies_the_video_by_file_or_source_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = frames_dir(tmp_path, [b"person"] * 6 + [b"empty"] * 14)
    labels = write_labels(tmp_path, [(0.2, 1.0)], duration_s=4.0)
    video = tmp_path / "clip.mp4"
    video.write_bytes(VIDEO)  # synthetic bytes only, never a real video

    code, report = cli(tmp_path, folder, "--labels", str(labels), "--video", str(video))
    assert code == 0 and report is not None
    assert report["ground_truth"]["video_verified"] is True
    assert report["metrics"]["event_recall"] == 1.0

    source_json(folder)
    code, report = cli(tmp_path, folder, "--labels", str(labels), "--target", SCENARIO)
    assert code == 0 and report is not None and report["ground_truth"]["video_verified"] is True
    assert report["ground_truth"]["targets"] == [SCENARIO]


@pytest.mark.usefixtures("fake_detector")
@pytest.mark.parametrize(
    ("setup", "args", "message"),
    [
        ("other_video", ["--video", "{video}"], "different video"),
        ("other_source", [], "different video"),
        ("source_fps", [], "fps differs"),
        ("none", ["--target", "nope"], "--target"),
        ("none", ["--grace-s", "-1"], "grace-s"),
        ("no_labels", ["--grace-s", "1"], "need --labels"),
    ],
)
def test_cli_refuses_mismatches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], setup: str, args: list[str], message: str
) -> None:
    folder = frames_dir(tmp_path, [b"empty"] * 3)
    labels = write_labels(tmp_path, [(0.2, 0.4)], duration_s=1.0)
    video = tmp_path / "other.mp4"
    video.write_bytes(b"another synthetic video")
    if setup == "other_source":
        source_json(folder, sha="0" * 64)
    elif setup == "source_fps":
        source_json(folder, fps=3.0)
    extra = [] if setup == "no_labels" else ["--labels", str(labels)]
    code, report = cli(tmp_path, folder, *extra, *[a.format(video=video) for a in args])
    err = capsys.readouterr().err
    assert code == 2 and report is None and message in err
    assert str(tmp_path) not in err  # no host paths in errors


@pytest.mark.usefixtures("fake_detector")
def test_cli_without_labels_keeps_tbd(tmp_path: Path) -> None:
    folder = frames_dir(tmp_path, [b"person"] * 4)
    code, report = cli(tmp_path, folder)
    assert code == 0 and report is not None
    assert report["metrics"]["event_recall"] == TBD and report["ground_truth"] is None


# --- TASK-34C: names and ignore ---


def named(spans: list[tuple[float, float, str]], duration_s: float = 3600.0) -> Any:
    data = labels_dict([], duration_s)
    data["segments"] = [{"start_s": a, "end_s": b, "label": n} for a, b, n in spans]
    return parse_labels(data)


def test_recall_and_latency_per_label() -> None:
    labels = named([(10, 20, "fire_far"), (30, 40, "fire_far"), (50, 60, "fire_near")])
    result = score(labels, alerts(15, 52))
    assert result["by_label"] == {
        "fire_far": {
            "segments": 2,
            "hit_segments": 1,
            "event_recall": 0.5,
            "first_alert_latency_s": {"n": 1, "p50": 5.0, "max": 5.0},
        },
        "fire_near": {
            "segments": 1,
            "hit_segments": 1,
            "event_recall": 1.0,
            "first_alert_latency_s": {"n": 1, "p50": 2.0, "max": 2.0},
        },
    }
    assert result["event_recall"] == round(2 / 3, 4)


def test_ignore_ranges_are_neither_events_nor_false_alerts() -> None:
    labels = named([(10, 20, "fire"), (100, 200, "ignore")], duration_s=3700)
    result = score(labels, alerts(12, 150, 300))
    assert result["segments"] == 1 and result["event_recall"] == 1.0
    assert result["ignored_alerts"] == 1
    assert result["false_alerts"] == [{"t_s": 300, "scenario_id": "fire_in_view"}]
    assert result["ignore_s"] == 100 and result["non_event_s"] == 3700 - 10 - 100
    assert result["false_alerts_per_hour"] == round(1 / (3590 / 3600), 3)
    assert set(result["by_label"]) == {"fire"}  # type: ignore[call-overload]


def test_a_grace_tail_wins_over_an_ignore_range_after_the_event() -> None:
    labels = named([(10, 20, "fire"), (20, 30, "ignore")])
    result = score(labels, alerts(21), grace_s=2)
    assert result["hit_segments"] == 1 and result["ignored_alerts"] == 0


def test_only_ignore_ranges_leave_recall_unmeasured() -> None:
    result = score(named([(0, 100, "ignore")], duration_s=100), alerts(50))
    assert result["event_recall"] == TBD and result["false_alerts_per_hour"] == TBD
    assert result["ignored_alerts"] == 1
