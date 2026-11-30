"""TASK-34B web evaluation runs: frames from the page -> detectors -> FrameReplay -> scored
result (ADR-0013 §5, §6). The fake detector reads marker bytes; no image or weights."""

import hashlib
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.server.test_admin_missions import Admin, admin, client  # noqa: F401
from tests.server.test_frames import CANARY, CAPS, SECRET, FakeDetector, jpeg, workdir  # noqa: F401
from voa.config.profile_loader import load_profile
from voa.engine.profile import PolicyProfile
from voa.eval.runner import FrameReplay
from voa.providers.rtdetr import Frame, RtDetrProvider
from voa.server.evaluation import EVAL_IDLE_S, frame_count

SHA = hashlib.sha256(b"synthetic eval video").hexdigest()
MISSION = "indoor_research_v0"
SCENARIO = "visible_obstacle_in_corridor"
FPS = 2.0
# 6 s at 2 fps = 12 frames; an obstacle is visible in frames 2..7 (1.0 s ~ 3.5 s)
MARKERS = [b"" if not 2 <= k <= 7 else b"OBSTACLE" for k in range(12)]


def labels(segments: list[tuple[float, float]]) -> dict[str, Any]:
    return {
        "format": "voa.labels/1",
        "video": {"sha256": SHA, "name": "corridor.mp4", "duration_s": 6.0},
        "segments": [{"start_s": a, "end_s": b, "label": "obstacle"} for a, b in segments],
    }


def start(admin: Admin, **extra: Any) -> Any:  # noqa: F811
    body = {
        "video_sha256": SHA,
        "video_name": "corridor.mp4",
        "duration_s": 6.0,
        "mission_id": MISSION,
        "fps": FPS,
        **extra,
    }
    return admin.post("/eval/runs", body)


def send(admin: Admin, run_id: str, index: int, data: bytes) -> Any:  # noqa: F811
    return admin.client.post(
        f"/v1/admin/eval/runs/{run_id}/frames?index={index}",
        content=data,
        headers={**admin.headers, "Content-Type": "image/jpeg"},
    )


def run_all(admin: Admin, **extra: Any) -> dict[str, Any]:  # noqa: F811
    started = start(admin, **extra)
    assert started.status_code == 200, started.json()
    run_id = started.json()["run_id"]
    assert started.json()["total_frames"] == 12
    for index, marker in enumerate(MARKERS):
        assert send(admin, run_id, index, jpeg(marker)).status_code == 200
    finished = admin.post(f"/eval/runs/{run_id}/finish")
    assert finished.status_code == 200
    return dict(finished.json())


def cli_alerts(workdir: Path, tick_ms: int) -> list[tuple[float, str]]:  # noqa: F811
    """The same frames through the CLI's replay with the same fake detector."""
    profile = load_profile(workdir / "config" / "profiles" / f"{MISSION}.yaml")
    assert isinstance(profile, PolicyProfile)
    provider = RtDetrProvider(
        FakeDetector("mock-detector"),
        model_id="mock-detector",
        revision="0",
        labels=("person", "obstacle"),
        score_floor=min(0.25, profile.params.min_score),
    )
    replay = FrameReplay(profile, tick_ms=tick_ms)
    for index, marker in enumerate(MARKERS):
        capture = round(index * 1e9 / FPS)
        replay.add(capture, provider.process(Frame(f"frame_{index:05d}", capture, jpeg(marker))))
    return [(round(a.t_s, 3), a.scenario_id) for a in replay.alerts]


def test_a_run_scores_against_saved_labels_and_matches_the_cli(admin: Admin, workdir: Path) -> None:  # noqa: F811
    admin.put(f"/eval/labels/{SHA}", labels([(1.0, 3.5)]))
    result = run_all(admin)
    alerts = [(a["t_s"], a["scenario_id"]) for a in result["alerts"]]
    assert alerts and alerts[0][1] == SCENARIO
    runtime = admin.client.app.state.runtime  # type: ignore[attr-defined]
    assert alerts == cli_alerts(workdir, runtime.settings.tick_interval_ms)
    score = result["score"]
    assert score["event_recall"] == 1.0 and score["false_alerts"] == []
    assert result["mission"] == {"mission_id": MISSION, "version": 1}
    assert result["models"] == {"mock-detector": "0"} and result["frames"] == 12
    assert result["labels"]["segments"] == [{"start_s": 1.0, "end_s": 3.5, "label": "obstacle"}]
    listed = admin.get(f"/eval/runs?sha256={SHA}").json()
    assert [r["run_id"] for r in listed["runs"]] == [result["run_id"]] and listed["active"] is None


def test_without_labels_alerts_are_kept_and_metrics_are_not_made_up(admin: Admin) -> None:  # noqa: F811
    result = run_all(admin)
    assert result["labels"] is None and result["score"] is None and result["alerts"]


def test_a_wrong_range_shows_misses_and_false_alerts(admin: Admin) -> None:  # noqa: F811
    admin.put(f"/eval/labels/{SHA}", labels([(4.5, 5.5)]))
    score = run_all(admin, grace_s=0.0)["score"]
    assert score["event_recall"] == 0.0 and len(score["false_alerts"]) == 1


def test_one_run_at_a_time_and_it_takes_a_session_slot(admin: Admin) -> None:  # noqa: F811
    device = {"device_id": "dev_example", "secret": SECRET, "capabilities": CAPS}

    def new_session() -> Any:
        return admin.client.post("/v1/sessions", json=device)

    assert all(new_session().status_code == 200 for _ in range(2))
    run_id = start(admin).json()["run_id"]
    assert start(admin).json() == {"code": "eval_busy"}
    third = new_session()  # 2 devices + 1 evaluation = 3 = VOA_MAX_SESSIONS
    assert third.status_code == 503 and third.json()["active"] == 3
    assert admin.get("/capacity").json()["evaluation"] is True
    assert admin.delete(f"/eval/runs/{run_id}").json() == {"cancelled": run_id}
    assert new_session().status_code == 200  # the slot is free again
    refused = start(admin)  # now 3 devices
    assert refused.status_code == 503 and refused.headers["Retry-After"] == "30"


def test_frames_must_come_in_order_and_be_jpeg(admin: Admin) -> None:  # noqa: F811
    run_id = start(admin).json()["run_id"]
    assert send(admin, run_id, 1, jpeg()).json() == {"code": "out_of_order"}
    assert send(admin, run_id, 0, b"not a jpeg").json() == {"code": "frame_rejected"}
    assert send(admin, run_id, 0, jpeg(width=1280, height=720)).json() == {"code": "frame_rejected"}
    assert send(admin, run_id, 0, jpeg()).status_code == 200
    assert send(admin, run_id, 0, jpeg()).json() == {"code": "out_of_order"}  # no repeats
    assert send(admin, "eval_nope", 1, jpeg()).json() == {"code": "eval_not_found"}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"mission_id": "nope"}, "mission_not_found"),
        ({"targets": ["nope"]}, "target_invalid"),
        ({"fps": 30}, "invalid_request"),
        ({"video_sha256": "Z" * 64}, "invalid_request"),
    ],
)
def test_bad_starts_are_refused(admin: Admin, change: dict[str, Any], code: str) -> None:  # noqa: F811
    response = start(admin, **change)
    assert response.status_code in (400, 404, 422) and response.json().get("code", code) == code


def test_a_closed_page_frees_the_slot_without_a_record(admin: Admin) -> None:  # noqa: F811
    run_id = start(admin).json()["run_id"]
    send(admin, run_id, 0, jpeg())
    runtime = admin.client.app.state.runtime  # type: ignore[attr-defined]
    runtime.eval_run.last_active_ns -= EVAL_IDLE_S * 1_000_000_000
    assert send(admin, run_id, 1, jpeg()).json() == {"code": "eval_not_found"}
    assert admin.get("/eval/runs").json() == {"runs": [], "active": None}
    assert start(admin).status_code == 200


def test_finished_runs_can_be_deleted_and_finish_needs_frames(admin: Admin) -> None:  # noqa: F811
    run_id = start(admin).json()["run_id"]
    assert admin.post(f"/eval/runs/{run_id}/finish").json() == {"code": "no_frames"}
    admin.delete(f"/eval/runs/{run_id}")
    result = run_all(admin)
    assert admin.delete(f"/eval/runs/{result['run_id']}").json() == {"deleted": result["run_id"]}
    assert admin.get("/eval/runs").json()["runs"] == []
    actions = [
        c["action"]
        for c in admin.get("/changes").json()["changes"]
        if c["action"].startswith("eval_run")
    ]
    assert actions == [
        "eval_run_delete",
        "eval_run_finish",
        "eval_run_start",
        "eval_run_cancel",
        "eval_run_start",
    ]


def test_every_route_needs_an_admin_login(client: TestClient) -> None:  # noqa: F811
    body = {
        "video_sha256": SHA,
        "video_name": "v.mp4",
        "duration_s": 6.0,
        "mission_id": MISSION,
        "fps": 2,
    }
    assert client.post("/v1/admin/eval/runs", json=body).status_code == 401
    assert client.post("/v1/admin/eval/runs/x/frames?index=0", content=jpeg()).status_code == 401
    assert client.post("/v1/admin/eval/runs/x/finish").status_code == 401
    assert client.delete("/v1/admin/eval/runs/x").status_code == 401
    assert client.get("/v1/admin/eval/runs").status_code == 401


def test_frame_bytes_are_not_stored_or_logged(
    admin: Admin,  # noqa: F811
    workdir: Path,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    run_id = start(admin).json()["run_id"]
    for index in range(3):
        send(admin, run_id, index, jpeg(b"OBSTACLE" + CANARY))
    admin.post(f"/eval/runs/{run_id}/finish")
    assert CANARY.decode() not in caplog.text
    for path in workdir.rglob("*"):
        if path.is_file():
            assert CANARY not in path.read_bytes(), path.name
    database = next(workdir.rglob("*.sqlite3"))
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM eval_runs").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("duration", "fps", "count"), [(6.0, 2.0, 12), (6.2, 2.0, 13), (0.1, 2.0, 1), (95.2, 3.0, 286)]
)
def test_frame_count_covers_the_video(duration: float, fps: float, count: int) -> None:
    assert frame_count(duration, fps) == count
    assert (count - 1) / fps < duration
