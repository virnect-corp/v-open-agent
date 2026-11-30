"""TASK-34A ground truth API: save, read, list, delete by video fingerprint (ADR-0013 §2, §3)."""

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.server.test_admin_missions import Admin, admin, client  # noqa: F401
from tests.server.test_frames import workdir  # noqa: F401

SHA = hashlib.sha256(b"synthetic video").hexdigest()
OTHER = hashlib.sha256(b"another synthetic video").hexdigest()


def labels(sha: str = SHA, segments: list[tuple[float, float]] | None = None) -> dict[str, Any]:
    spans = [(10.0, 20.0)] if segments is None else segments
    return {
        "format": "voa.labels/1",
        "video": {"sha256": sha, "name": "warehouse fire.mp4", "duration_s": 95.2},
        "segments": [{"start_s": a, "end_s": b, "label": "fire"} for a, b in spans],
    }


def test_save_read_list_and_delete(admin: Admin) -> None:  # noqa: F811
    assert admin.get(f"/eval/labels/{SHA}").status_code == 404
    saved = admin.put(f"/eval/labels/{SHA}", labels())
    assert saved.status_code == 200
    assert saved.json()["segments"] == 1 and saved.json()["name"] == "warehouse fire.mp4"
    got = admin.get(f"/eval/labels/{SHA}").json()
    assert got["labels"] == labels()
    # saving again replaces the segments
    admin.put(f"/eval/labels/{SHA}", labels(segments=[(1, 2), (3, 4)]))
    listed = admin.get("/eval/labels").json()["labels"]
    assert [(row["sha256"], row["segments"], row["duration_s"]) for row in listed] == [
        (SHA, 2, 95.2)
    ]
    assert admin.delete(f"/eval/labels/{SHA}").status_code == 200
    assert admin.delete(f"/eval/labels/{SHA}").status_code == 404
    assert admin.get("/eval/labels").json()["labels"] == []


def test_a_normal_scene_with_no_segments_is_valid(admin: Admin) -> None:  # noqa: F811
    assert admin.put(f"/eval/labels/{SHA}", labels(segments=[])).json()["segments"] == 0


def test_bad_labels_are_refused_with_a_code_only(admin: Admin) -> None:  # noqa: F811
    overlap = admin.put(f"/eval/labels/{SHA}", labels(segments=[(10, 30), (20, 40)]))
    assert overlap.status_code == 400 and overlap.json() == {"code": "labels_invalid"}
    reversed_ = admin.put(f"/eval/labels/{SHA}", labels(segments=[(20, 10)]))
    assert reversed_.json() == {"code": "labels_invalid"}
    other = admin.put(f"/eval/labels/{SHA}", labels(sha=OTHER))
    assert other.status_code == 400 and other.json() == {"code": "sha256_mismatch"}
    raw = admin.client.put(
        f"/v1/admin/eval/labels/{SHA}",
        content=b"{",
        headers={**admin.headers, "Content-Type": "application/json"},
    )
    assert raw.status_code == 400 and raw.json() == {"code": "labels_invalid"}
    assert admin.get(f"/eval/labels/{SHA}").status_code == 404  # nothing saved
    assert admin.get("/eval/labels/NOT-A-SHA").status_code == 404


def test_every_route_needs_an_admin_login(client: TestClient) -> None:  # noqa: F811
    assert client.get("/v1/admin/eval/labels").status_code == 401
    assert client.get(f"/v1/admin/eval/labels/{SHA}").status_code == 401
    assert client.put(f"/v1/admin/eval/labels/{SHA}", json=labels()).status_code == 401
    assert client.delete(f"/v1/admin/eval/labels/{SHA}").status_code == 401


def test_changes_are_recorded_without_names_or_segments(admin: Admin, workdir: Path) -> None:  # noqa: F811
    admin.put(f"/eval/labels/{SHA}", labels())
    admin.put(f"/eval/labels/{SHA}", labels(sha=OTHER))
    admin.delete(f"/eval/labels/{SHA}")
    changes = [
        (c["action"], c["target"], c["result_code"])
        for c in admin.get("/changes").json()["changes"]
        if c["action"].startswith("eval_labels")
    ]
    assert changes == [
        ("eval_labels_delete", SHA, "ok"),
        ("eval_labels_save", SHA, "sha256_mismatch"),
        ("eval_labels_save", SHA, "ok"),
    ]
    assert "warehouse" not in str(admin.get("/changes").json())


def test_only_metadata_is_stored(admin: Admin, workdir: Path) -> None:  # noqa: F811
    admin.put(f"/eval/labels/{SHA}", labels())
    databases = list(workdir.rglob("*.sqlite3")) + list(workdir.rglob("*.db"))
    assert databases
    with sqlite3.connect(databases[0]) as connection:
        row = connection.execute("SELECT * FROM eval_labels").fetchone()
    assert row[0] == SHA and all(isinstance(value, str | int) for value in row)
