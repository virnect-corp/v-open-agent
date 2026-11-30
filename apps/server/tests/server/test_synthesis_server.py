"""TASK-52 a synthesis mission end to end on the server: one alert from the synthesis,
silent scenarios, presentation, no extra notice (ADR-0012)."""

import shutil
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.server.test_frames import Session, jpeg, next_of, workdir  # noqa: F401
from voa.config.model_registry import ModelManifest
from voa.providers.rtdetr import RawDetection, VisionUnavailable
from voa.server.app import create_app
from voa.server.settings import Settings

SERVER = Path(__file__).resolve().parents[2]
BOX = (128.0, 108.0, 384.0, 252.0)


class FireSmoke:
    def detect(self, image: Any) -> tuple[int, int, list[RawDetection]]:
        data = bytes(image)
        found = []
        if b"FIRE" in data:
            found.append(RawDetection("fire", 0.9, BOX))
        if b"SMOKE" in data:
            found.append(RawDetection("smoke", 0.9, BOX))
        return 640, 360, found


def factory(manifest: ModelManifest, weights_root: Path, device: str = "cpu") -> FireSmoke:
    if device == "cuda":
        raise VisionUnavailable("no GPU in tests")
    return FireSmoke()


def make_client(root: Path) -> TestClient:
    profiles = root / "config" / "profiles"
    shutil.copy(SERVER / "tests" / "fixtures" / "profiles" / "fire_smoke_synthesis.yaml", profiles)
    manifest = (root / "config" / "models" / "mock-detector.yaml").read_text(encoding="utf-8")
    manifest = manifest.replace("mock-detector", "fire-detector").replace(
        "[person, obstacle]", "[fire, smoke]"
    )
    (root / "config" / "models" / "fire-detector.yaml").write_text(manifest, encoding="utf-8")
    env = {
        "VOA_POLICY_PROFILE": str(profiles / "fire_smoke_synthesis.yaml"),
        "VOA_HEARTBEAT_MS": "50",
        "VOA_CLIENT_WATCHDOG_MS": "100",
    }
    settings = Settings.from_env(env, base_dir=root)
    return TestClient(create_app(lambda: settings, detector_factory=factory))


def test_fire_and_smoke_frames_alert_once_from_the_synthesis(workdir: Path) -> None:  # noqa: F811
    with make_client(workdir) as client:
        s = Session(client)
        assert s.created["mission"]["mission_id"] == "fire_smoke_synthesis_test"
        with s.connect() as ws:
            next_of(ws, "auth_ok")
            for _ in range(3):
                assert s.upload(jpeg(b"FIRE SMOKE")).status_code == 200
            alert = next_of(ws, "alert")
            beat = next_of(ws, "heartbeat")
            while beat["states"].get("fire_suspected") != "warning":
                beat = next_of(ws, "heartbeat")
            # inputs stop: scenarios become unknown; the notice stays per scenario
            time.sleep(1.8)
            notices = []
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                message = ws.receive_json()
                if message["type"] == "notice":
                    notices.append(message["scenario_id"])
                if message["type"] == "alert":
                    raise AssertionError("only one alert expected")
                if (
                    message["type"] == "heartbeat"
                    and message["states"]["fire_suspected"] == "unknown"
                ):
                    break
    assert alert["scenario_id"] == "fire_suspected"
    assert alert["alert"]["text"] == "화재로 의심되는 상황입니다. 주변을 확인하세요."
    assert alert["presentation"]["style_id"] == "attention_default"  # synthesis severity
    assert (
        beat["states"]["fire_in_view"] == "warning" and beat["states"]["smoke_in_view"] == "warning"
    )
    assert "fire_suspected" not in notices
