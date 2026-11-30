"""Web evaluation runs (TASK-34B, ADR-0013 §5, §6).

The admin page plays a local video, takes frame k at `k / fps` and posts it here as a
JPEG. The server runs the mission's detectors and feeds the drafts to the same
`FrameReplay` the CLI uses, so the decisions depend only on the frames, never on
network speed. Frame bytes live only in the request: never stored, copied or logged.
A finished run keeps metadata only (alert times, metrics, model versions).

An evaluation takes one of the `VOA_MAX_SESSIONS` slots and only one runs at a time.
A run with no frame for `EVAL_IDLE_S` (the page was closed) is dropped without a record.
"""

import asyncio
import contextlib
import json
import math
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from voa.config.missions import MissionVersion
from voa.engine.profile import PolicyProfile
from voa.eval.labels import Labels, parse_labels, score
from voa.eval.runner import FrameReplay
from voa.providers.rtdetr import Frame
from voa.server.frames import MAX_SIDE, jpeg_size
from voa.server.inference import ModelUnavailable

if TYPE_CHECKING:
    from voa.server.app import ServerRuntime

EVAL_IDLE_S = 60
NS_PER_S = 1_000_000_000
SHA_CHARS = frozenset("0123456789abcdef")


class StartRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_sha256: str = Field(min_length=64, max_length=64)
    video_name: str = Field(min_length=1, max_length=255)
    duration_s: float = Field(gt=0, le=24 * 3600)
    mission_id: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=1)
    fps: float = Field(ge=0.5, le=10)
    targets: list[str] | None = Field(default=None, max_length=32)
    grace_s: float = Field(default=0.0, ge=0, le=60)


def detection_models(profile: PolicyProfile) -> list[tuple[str, float]]:
    """(model_id, provider floor) for each detection model, in model order (SPEC 7.6)."""
    floors: dict[str, float] = {}
    for scenario in profile.scenarios:
        model = scenario.required_models.get("object_detection")
        if model is not None:
            floors[model] = min(floors.get(model, 1.0), profile.params.min_score)
    return sorted(floors.items())


@dataclass
class EvalRun:
    run_id: str
    request: StartRunRequest
    mission: MissionVersion
    labels: Labels | None
    replay: FrameReplay
    started_at_utc: str
    last_active_ns: int
    frames: int = 0
    busy: bool = False
    provider_ms: list[float] = field(default_factory=list)
    model_versions: dict[str, str] = field(default_factory=dict)

    @property
    def total_frames(self) -> int:
        return frame_count(self.request.duration_s, self.request.fps)


def frame_count(duration_s: float, fps: float) -> int:
    """Frames at k / fps strictly before the end of the video (k = 0, 1, ...)."""
    return max(1, math.ceil(round(duration_s * fps, 6)))


def _error(status: int, code: str, **headers: str) -> JSONResponse:
    return JSONResponse({"code": code}, status_code=status, headers=headers or None)


def _result(run: EvalRun, finished_at_utc: str) -> dict[str, object]:
    """What a finished run keeps: metadata only (ADR-0013 §2)."""
    request = run.request
    alerts = [{"t_s": round(a.t_s, 3), "scenario_id": a.scenario_id} for a in run.replay.alerts]
    profile = run.mission.profile
    alerting = sorted(
        {s.id for s in profile.scenarios if s.alert} | {s.id for s in profile.syntheses}
    )
    scored: dict[str, object] | None = None
    if run.labels is not None:
        scored = score(
            run.labels, run.replay.alerts, targets=request.targets, grace_s=request.grace_s
        )
    samples = sorted(run.provider_ms)
    return {
        "run_id": run.run_id,
        "video": {
            "sha256": request.video_sha256,
            "name": request.video_name,
            "duration_s": request.duration_s,
        },
        "mission": {"mission_id": run.mission.info.mission_id, "version": run.mission.version},
        "policy_version": f"{profile.profile_id}@{profile.profile_version}",
        "models": run.model_versions,
        "fps": request.fps,
        "time_resolution_s": round(1 / request.fps, 4),
        "frames": run.frames,
        "alerting_ids": alerting,
        "targets": request.targets or "all",
        "grace_s": request.grace_s,
        "alerts": alerts,
        "labels": run.labels.model_dump(mode="json") if run.labels is not None else None,
        "score": scored,
        "provider_ms": {
            "p50": samples[len(samples) // 2] if samples else None,
            "max": samples[-1] if samples else None,
        },
        "started_at_utc": run.started_at_utc,
        "finished_at_utc": finished_at_utc,
    }


def register_eval_routes(app: FastAPI) -> None:
    from voa.server.app import CAPACITY_RETRY_AFTER_S, _admin_guard

    def runtime_of(request: Request) -> "ServerRuntime":
        runtime: ServerRuntime = request.app.state.runtime
        return runtime

    def record(runtime: "ServerRuntime", action: str, target: str, result_code: str) -> None:
        if runtime.store is None:
            return
        with contextlib.suppress(sqlite3.Error):
            runtime.store.record_admin_change(
                changed_at_utc=runtime.clock.at(runtime.mono_ns()),
                action=action,
                target=target,
                result_code=result_code,
            )

    def current(runtime: "ServerRuntime", run_id: str) -> EvalRun | None:
        runtime.expire_eval(runtime.mono_ns())
        run = runtime.eval_run
        return run if run is not None and run.run_id == run_id else None

    @app.post("/v1/admin/eval/runs")
    async def start_run(request: Request, body: StartRunRequest) -> JSONResponse:
        runtime = runtime_of(request)
        denied = _admin_guard(runtime, request)
        if denied is not None:
            return denied
        assert runtime.store is not None and runtime.missions is not None
        if not set(body.video_sha256) <= SHA_CHARS:
            return _error(400, "invalid_request")
        now = runtime.mono_ns()
        runtime.expire_eval(now)
        runtime.sweep_sessions(now)
        if runtime.eval_run is not None:
            return _error(409, "eval_busy")
        if runtime.occupied() >= runtime.settings.max_sessions:  # ADR-0013 §6: one of the slots
            return _error(503, "capacity_exceeded", **{"Retry-After": str(CAPACITY_RETRY_AFTER_S)})
        mission = runtime.missions.published(body.mission_id, body.version)
        if not isinstance(mission, MissionVersion):
            return _error(
                404 if mission is None else 409,
                "mission_not_found" if mission is None else "profile_invalid",
            )
        profile = mission.profile
        alerting = {s.id for s in profile.scenarios if s.alert} | {s.id for s in profile.syntheses}
        if body.targets is not None and not (body.targets and set(body.targets) <= alerting):
            return _error(400, "target_invalid")
        row = runtime.store.get_eval_labels(body.video_sha256)
        labels = parse_labels(json.loads(str(row["labels_json"]))) if row is not None else None
        run_id = f"eval_{secrets.token_urlsafe(18)}"
        runtime.eval_run = EvalRun(
            run_id=run_id,
            request=body,
            mission=mission,
            labels=labels,
            replay=FrameReplay(profile, tick_ms=runtime.settings.tick_interval_ms),
            started_at_utc=runtime.clock.at(now).isoformat().replace("+00:00", "Z"),
            last_active_ns=now,
        )
        record(runtime, "eval_run_start", body.video_sha256, "ok")
        return JSONResponse(
            {
                "run_id": run_id,
                "total_frames": runtime.eval_run.total_frames,
                "has_labels": labels is not None,
                "models": [model for model, _ in detection_models(profile)],
                "idle_s": EVAL_IDLE_S,
            }
        )

    @app.post("/v1/admin/eval/runs/{run_id}/frames")
    async def run_frame(request: Request, run_id: str, index: int) -> JSONResponse:
        runtime = runtime_of(request)
        denied = _admin_guard(runtime, request)
        if denied is not None:
            return denied
        run = current(runtime, run_id)
        if run is None:
            return _error(404, "eval_not_found")
        if run.busy:
            return _error(409, "frame_busy")
        if index != run.frames or index >= run.total_frames:
            return _error(409, "out_of_order")
        body = await request.body()
        content_type = request.headers.get("content-type", "").split(";")[0].strip()
        size = jpeg_size(body) if content_type == "image/jpeg" else None
        if size is None or len(body) > runtime.settings.frame_max_bytes or max(size) > MAX_SIDE:
            return _error(400, "frame_rejected")
        run.busy = True
        try:
            capture_ns = round(index * NS_PER_S / run.request.fps)
            frame = Frame(f"frame_{index:05d}", capture_ns, body)
            drafts: list[object] = []
            provider_ns = 0

            def detect(model_id: str, floor: float) -> tuple[list[object], str]:
                provider = runtime.models.provider(model_id, floor)  # may load: worker thread
                return list(provider.process(frame)), provider.revision

            for model_id, floor in detection_models(run.mission.profile):
                async with runtime.models.lock(model_id):  # takes turns with device sessions
                    begin = time.perf_counter_ns()
                    produced, revision = await asyncio.to_thread(detect, model_id, floor)
                    provider_ns += time.perf_counter_ns() - begin
                    runtime.models.record(model_id, runtime.mono_ns())
                drafts += [  # a fresh provider counts from 0: the frame index is the seq
                    d.model_copy(update={"seq": index, "capture_ts_monotonic_ns": capture_ns})  # type: ignore[attr-defined]
                    for d in produced
                ]
                run.model_versions[model_id] = revision
        except ModelUnavailable:
            return _error(503, "no_model_deployed")
        finally:
            run.busy = False
        if runtime.eval_run is not run:  # cancelled while the detectors ran
            return _error(404, "eval_not_found")
        decisions = run.replay.add(capture_ns, drafts)  # type: ignore[arg-type]
        run.frames += 1
        run.provider_ms.append(round(provider_ns / 1e6, 1))
        run.last_active_ns = runtime.mono_ns()
        return JSONResponse(
            {
                "index": index,
                "frames": run.frames,
                "total_frames": run.total_frames,
                "states": run.replay.engine.states(),
                "new_alerts": [
                    {"t_s": round(capture_ns / 1e9, 3), "scenario_id": d.scenario_id}
                    for d in decisions
                    if d.alert is not None
                ],
                "provider_ms": round(provider_ns / 1e6, 1),
            }
        )

    @app.post("/v1/admin/eval/runs/{run_id}/finish")
    async def finish_run(request: Request, run_id: str) -> JSONResponse:
        runtime = runtime_of(request)
        denied = _admin_guard(runtime, request)
        if denied is not None:
            return denied
        run = current(runtime, run_id)
        if run is None:
            return _error(404, "eval_not_found")
        if run.busy:
            return _error(409, "frame_busy")
        if run.frames == 0:
            return _error(409, "no_frames")
        assert runtime.store is not None
        finished = runtime.clock.at(runtime.mono_ns())
        result = _result(run, finished.isoformat().replace("+00:00", "Z"))
        runtime.store.save_eval_run(
            run_id=run.run_id,
            video_sha256=run.request.video_sha256,
            mission_id=run.mission.info.mission_id,
            mission_version=run.mission.version,
            alerts=len(run.replay.alerts),
            result_json=json.dumps(result, ensure_ascii=False),
            finished_at_utc=finished,
        )
        runtime.eval_run = None
        record(runtime, "eval_run_finish", run.request.video_sha256, "ok")
        return JSONResponse(result)

    @app.delete("/v1/admin/eval/runs/{run_id}")
    async def delete_run(request: Request, run_id: str) -> JSONResponse:
        """Cancel the running evaluation, or delete a finished run's record."""
        runtime = runtime_of(request)
        denied = _admin_guard(runtime, request)
        if denied is not None:
            return denied
        assert runtime.store is not None
        run = current(runtime, run_id)
        if run is not None:
            runtime.eval_run = None
            record(runtime, "eval_run_cancel", run.request.video_sha256, "ok")
            return JSONResponse({"cancelled": run_id})
        if runtime.store.delete_eval_run(run_id):
            record(runtime, "eval_run_delete", run_id, "ok")
            return JSONResponse({"deleted": run_id})
        return _error(404, "eval_not_found")

    @app.get("/v1/admin/eval/runs")
    async def list_runs(request: Request, sha256: str | None = None) -> JSONResponse:
        runtime = runtime_of(request)
        denied = _admin_guard(runtime, request)
        if denied is not None:
            return denied
        assert runtime.store is not None
        runtime.expire_eval(runtime.mono_ns())
        active = runtime.eval_run
        return JSONResponse(
            {
                "runs": [
                    json.loads(str(r["result_json"])) for r in runtime.store.list_eval_runs(sha256)
                ],
                "active": (
                    {
                        "run_id": active.run_id,
                        "video_sha256": active.request.video_sha256,
                        "frames": active.frames,
                        "total_frames": active.total_frames,
                    }
                    if active is not None
                    else None
                ),
            }
        )
