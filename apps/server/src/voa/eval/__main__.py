"""`python -m voa.eval`: evaluate a frame folder with the real detector (ADR-0007).

    scripts/vision.sh python -m voa.eval --frames apps/server/var/frames/walk01 --fps 5

Decisions are printed as JSONL on stdout; the report (PLAN section 4 format) goes
to stderr, or to `--report PATH`. The detector model is the single
`object_detection` model the profile requires. Weights are read from
`--weights-dir` (default `VOA_MODEL_WEIGHTS_DIR` or apps/server/var/models) and
checked against the manifest sha256; nothing is downloaded.
With `--labels FILE` (`voa.labels/1`, ADR-0013) alerts are scored against the
event ranges: recall, false alerts per hour, first-alert latency. The video is
checked by SHA-256 against `--video FILE`, or else the folder's `source.json`
written by `scripts/extract-frames.sh`; a mismatch stops the run, and no check
at all is reported as `video_verified: false`.
Exit codes: 0 done, 2 bad arguments, frames, profile, labels, video, weights or missing `vision`.
Error messages never contain host paths.
"""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from voa.config.model_registry import check_profile_models, load_manifests
from voa.config.profile_loader import load_profile
from voa.engine.profile import PolicyProfile, ProfileError
from voa.eval.labels import SOURCE_FORMAT, Labels, LabelsError, load_labels, sha256_file
from voa.eval.runner import GroundTruth, run_eval
from voa.providers.detectors import load_detector
from voa.providers.rtdetr import (
    DEFAULT_SCORE_FLOOR,
    VisionUnavailable,
    WeightsError,
)
from voa.simulator.frames import FramesError, FrameSource

SERVER_ROOT = Path(__file__).resolve().parents[3]  # apps/server


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m voa.eval")
    parser.add_argument("--frames", required=True, help="folder of .jpg/.jpeg/.png frames")
    parser.add_argument("--fps", required=True, type=float, help="frame rate of the folder")
    parser.add_argument(
        "--profile", default=str(SERVER_ROOT / "config" / "profiles" / "local_verify_c0.yaml")
    )
    parser.add_argument("--models-dir", default=str(SERVER_ROOT / "config" / "models"))
    parser.add_argument(
        "--weights-dir",
        default=os.environ.get("VOA_MODEL_WEIGHTS_DIR", str(SERVER_ROOT / "var" / "models")),
    )
    parser.add_argument(
        "--score-floor",
        type=float,
        default=None,
        help="provider score floor (default: the lower of 0.25 and the profile min_score)",
    )
    parser.add_argument(
        "--tick-ms", type=int, default=100, help="engine tick interval (server default 100)"
    )
    parser.add_argument("--report", default=None, help="write the JSON report here")
    parser.add_argument("--labels", default=None, help="voa.labels/1 ground truth (ADR-0013)")
    parser.add_argument("--video", default=None, help="the labelled video, to check its SHA-256")
    parser.add_argument(
        "--target",
        action="append",
        default=None,
        help="scenario or synthesis ID whose alerts are scored (repeat; default all)",
    )
    parser.add_argument("--grace-s", type=float, default=0.0, help="hit tail after a range")
    parser.add_argument("--run-id", default="local")
    parser.add_argument("--code-commit", default="TBD")
    return parser


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.tick_ms <= 0:
        return _fail("tick-ms must be positive")
    try:
        source = FrameSource(args.frames, args.fps)
    except FramesError as error:
        return _fail(str(error))

    profile = load_profile(args.profile)
    if isinstance(profile, ProfileError):
        return _fail(f"profile: {profile.code}")
    ground_truth: GroundTruth | None = None
    if args.labels is None:
        if args.video or args.target or args.grace_s:
            return _fail("--video, --target and --grace-s need --labels")
    else:
        try:
            ground_truth = _ground_truth(args, profile)
        except LabelsError as error:
            return _fail(str(error))
    manifests = load_manifests(args.models_dir)
    if isinstance(manifests, ProfileError):
        return _fail(f"model manifests: {manifests.code}")
    mismatch = check_profile_models(profile, manifests)
    if mismatch is not None:
        return _fail(f"profile and manifests: {mismatch.code}")
    model_ids = _detector_models(profile)
    if len(model_ids) != 1:
        return _fail("profile must require exactly one object_detection model")
    manifest = manifests[model_ids[0]]

    try:
        floor = args.score_floor
        if floor is None:  # never drop evidence the profile would accept (fire_c1: 0.05)
            floor = min(DEFAULT_SCORE_FLOOR, profile.params.min_score)
        provider = load_detector(manifest, Path(args.weights_dir), score_floor=floor)
    except (WeightsError, VisionUnavailable, ValueError) as error:
        return _fail(str(error))

    result = run_eval(
        source,
        provider,
        profile,
        sha256=manifest.sha256,
        run_id=args.run_id,
        code_commit=args.code_commit,
        tick_ms=args.tick_ms,
        ground_truth=ground_truth,
    )
    for decision in result.decisions:
        print(decision.model_dump_json())
    report = json.dumps(result.report.as_dict(), ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(report + "\n", encoding="utf-8")
    else:
        print(report, file=sys.stderr)
    return 0


def _ground_truth(args: argparse.Namespace, profile: PolicyProfile) -> GroundTruth:
    labels = load_labels(args.labels)
    if args.grace_s < 0:
        raise LabelsError("grace-s must be >= 0")
    alerting = {s.id for s in profile.scenarios if s.alert} | {s.id for s in profile.syntheses}
    if args.target and not set(args.target) <= alerting:
        raise LabelsError("--target must name an alerting scenario or synthesis of the profile")
    return GroundTruth(
        labels,
        targets=sorted(set(args.target)) if args.target else None,
        grace_s=args.grace_s,
        video_verified=_verify_video(labels, args.video, Path(args.frames), args.fps),
    )


def _verify_video(labels: Labels, video: str | None, frames: Path, fps: float) -> bool:
    """True when the labels are checked against the video; raises on a mismatch."""
    if video is not None:
        if not Path(video).is_file():
            raise LabelsError("video file not found")
        if sha256_file(video) != labels.video.sha256:
            raise LabelsError("labels are for a different video (sha256 mismatch)")
        return True
    source_file = frames / "source.json"
    if not source_file.is_file():
        return False
    try:
        source = json.loads(source_file.read_text(encoding="utf-8"))
        digest, source_fps = source["video"]["sha256"], float(source["fps"])
        if source.get("format") != SOURCE_FORMAT:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise LabelsError("source.json in the frames folder is invalid") from None
    if digest != labels.video.sha256:
        raise LabelsError("labels are for a different video (sha256 mismatch)")
    if abs(source_fps - fps) > 1e-9:
        raise LabelsError("--fps differs from the fps the frames were extracted at")
    return True


def _detector_models(profile: PolicyProfile) -> list[str]:
    return sorted(
        {
            scenario.required_models["object_detection"]
            for scenario in profile.scenarios
            if "object_detection" in scenario.required_models
        }
    )


if __name__ == "__main__":
    sys.exit(main())
