"""SQLite metadata boundary (DAT-01, SPEC 8.1).

Only explicitly selected metadata is written. Payloads, alert text, credentials
and engine state restoration are not part of this repository. The server owns
startup/hourly calls to ``purge_expired`` and supplies the current UTC time.
"""

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

from voa.contracts.decision import Alert, RiskDecision
from voa.contracts.observation import Observation

_Value = str | int | None
MetadataRow = dict[str, _Value]
_Table = Literal[
    "sessions",
    "observations_meta",
    "decisions",
    "alerts",
    "users",
    "admin_changes",
    "eval_labels",
    "eval_runs",
]

_COLUMNS: dict[_Table, tuple[str, ...]] = {
    "sessions": ("session_id", "device_id", "user_id", "started_at_utc", "ended_at_utc"),
    "observations_meta": (
        "observation_id",
        "session_id",
        "stream_id",
        "source_kind",
        "seq",
        "admission_status",
        "received_at_utc",
        "quality_flags_json",
        "model_id",
        "model_revision",
    ),
    "decisions": (
        "id",
        "session_id",
        "risk_event_id",
        "scenario_id",
        "previous_state",
        "state",
        "reason_codes_json",
        "evidence_ids_json",
        "policy_version",
        "decided_at_utc",
    ),
    "alerts": (
        "alert_id",
        "session_id",
        "risk_event_id",
        "scenario_id",
        "alert_seq",
        "delivery_state",
        "valid_until_utc",
        "updated_at_utc",
    ),
    # Accounts (ADR-0011): scrypt salt and digest only, never a plain password.
    "users": (
        "user_id",
        "username",
        "display_name",
        "role",
        "status",
        "password_salt_hex",
        "password_digest_hex",
        "password_change_required",
        "created_at_utc",
        "updated_at_utc",
    ),
    # Admin change log (ADR-0009): what changed and the outcome, never the request body.
    "admin_changes": (
        "id",
        "changed_at_utc",
        "action",
        "target",
        "from_version",
        "to_version",
        "result_code",
    ),
    # Evaluation ground truth (ADR-0013): the voa.labels/1 JSON for one video
    # fingerprint. Metadata only, never the video; removed by an admin, not by retention.
    "eval_labels": (
        "video_sha256",
        "video_name",
        "segments",
        "labels_json",
        "updated_at_utc",
    ),
    # Web evaluation results (ADR-0013 §2): alert times, metrics and model versions only.
    "eval_runs": (
        "run_id",
        "video_sha256",
        "mission_id",
        "mission_version",
        "alerts",
        "result_json",
        "finished_at_utc",
    ),
}

# `users` is account data, not metadata: it is not purged by retention (SPEC 8.1).
_RETENTION_COLUMNS: dict[_Table, str] = {
    "sessions": "started_at_utc",
    "observations_meta": "received_at_utc",
    "decisions": "decided_at_utc",
    "alerts": "updated_at_utc",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    device_id TEXT NOT NULL,
    user_id TEXT,
    started_at_utc TEXT NOT NULL,
    ended_at_utc TEXT
);
CREATE TABLE IF NOT EXISTS observations_meta (
    observation_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    stream_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    seq INTEGER NOT NULL,
    admission_status TEXT NOT NULL,
    received_at_utc TEXT NOT NULL,
    quality_flags_json TEXT NOT NULL,
    model_id TEXT,
    model_revision TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    risk_event_id TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    previous_state TEXT,
    state TEXT NOT NULL,
    reason_codes_json TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    decided_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    risk_event_id TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    alert_seq INTEGER NOT NULL,
    delivery_state TEXT NOT NULL,
    valid_until_utc TEXT,
    updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY NOT NULL,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT,
    role TEXT NOT NULL,
    status TEXT NOT NULL,
    password_salt_hex TEXT NOT NULL,
    password_digest_hex TEXT NOT NULL,
    password_change_required INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_changes (
    id INTEGER PRIMARY KEY,
    changed_at_utc TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    from_version INTEGER,
    to_version INTEGER,
    result_code TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_labels (
    video_sha256 TEXT PRIMARY KEY NOT NULL,
    video_name TEXT NOT NULL,
    segments INTEGER NOT NULL,
    labels_json TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    video_sha256 TEXT NOT NULL,
    mission_id TEXT NOT NULL,
    mission_version INTEGER NOT NULL,
    alerts INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL
);
"""


def _utc_text(value: datetime) -> str:
    if value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be timezone-aware UTC")
    # Fixed precision makes SQLite text comparisons match UTC time ordering.
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


class SQLiteStore:
    """Synchronous CRUD for the four metadata tables, with no engine dependency.

    Save methods upsert by primary key. A decision without ``decision_id`` gets
    a new integer ID. Updating delivery state uses ``save_alert`` separately
    from the original RiskDecision. Missing reads return None; deletes report
    whether a row existed. Connection use belongs to one server thread.
    """

    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(str(path))
        self._connection.row_factory = sqlite3.Row
        try:
            self._migrate_sessions_user_id()
            self._connection.executescript(_SCHEMA)
        except sqlite3.Error:
            self._connection.close()
            raise

    def _migrate_sessions_user_id(self) -> None:
        """A DB made before ADR-0011 has `sessions` without `user_id`: rebuild it in order."""
        columns = [
            row[1] for row in self._connection.execute("PRAGMA table_info(sessions)").fetchall()
        ]
        if not columns or "user_id" in columns:
            return
        with self._connection:
            self._connection.executescript(
                """
                ALTER TABLE sessions RENAME TO sessions_before_accounts;
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY NOT NULL,
                    device_id TEXT NOT NULL,
                    user_id TEXT,
                    started_at_utc TEXT NOT NULL,
                    ended_at_utc TEXT
                );
                INSERT INTO sessions (session_id, device_id, started_at_utc, ended_at_utc)
                    SELECT session_id, device_id, started_at_utc, ended_at_utc
                    FROM sessions_before_accounts;
                DROP TABLE sessions_before_accounts;
                """
            )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def save_session(
        self,
        *,
        session_id: str,
        device_id: str,
        started_at_utc: datetime,
        ended_at_utc: datetime | None = None,
        user_id: str | None = None,
    ) -> None:
        self._save(
            "sessions",
            (
                session_id,
                device_id,
                user_id,
                _utc_text(started_at_utc),
                _utc_text(ended_at_utc) if ended_at_utc is not None else None,
            ),
        )

    def get_session(self, session_id: str) -> MetadataRow | None:
        return self._get("sessions", session_id)

    def delete_session(self, session_id: str) -> bool:
        return self._delete("sessions", session_id)

    def save_user(self, row: MetadataRow) -> None:
        """Upsert an account row (keys = the `users` columns; times as UTC text)."""
        self._save("users", tuple(row[column] for column in _COLUMNS["users"]))

    def get_user(self, user_id: str) -> MetadataRow | None:
        return self._get("users", user_id)

    def get_user_by_username(self, username: str) -> MetadataRow | None:
        columns = _COLUMNS["users"]
        row = self._connection.execute(
            f"SELECT {', '.join(columns)} FROM users WHERE username = ?", (username,)
        ).fetchone()
        return dict(row) if row is not None else None

    def list_users(self) -> list[MetadataRow]:
        columns = _COLUMNS["users"]
        rows = self._connection.execute(
            f"SELECT {', '.join(columns)} FROM users "
            "ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at_utc, username"
        ).fetchall()
        return [dict(row) for row in rows]

    def record_admin_change(
        self,
        *,
        changed_at_utc: datetime,
        action: str,
        target: str,
        result_code: str,
        from_version: int | None = None,
        to_version: int | None = None,
    ) -> int:
        """Append one admin change (SPEC 8.1). Not purged by retention."""
        return self._save(
            "admin_changes",
            (
                None,
                _utc_text(changed_at_utc),
                action,
                target,
                from_version,
                to_version,
                result_code,
            ),
        )

    def list_admin_changes(self, limit: int = 200) -> list[MetadataRow]:
        columns = _COLUMNS["admin_changes"]
        rows = self._connection.execute(
            f"SELECT {', '.join(columns)} FROM admin_changes ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]

    def save_eval_labels(
        self,
        *,
        video_sha256: str,
        video_name: str,
        segments: int,
        labels_json: str,
        updated_at_utc: datetime,
    ) -> None:
        self._save(
            "eval_labels",
            (video_sha256, video_name, segments, labels_json, _utc_text(updated_at_utc)),
        )

    def get_eval_labels(self, video_sha256: str) -> MetadataRow | None:
        return self._get("eval_labels", video_sha256)

    def delete_eval_labels(self, video_sha256: str) -> bool:
        return self._delete("eval_labels", video_sha256)

    def list_eval_labels(self) -> list[MetadataRow]:
        rows = self._connection.execute(
            "SELECT video_sha256, video_name, segments, labels_json, updated_at_utc "
            "FROM eval_labels ORDER BY updated_at_utc DESC, video_sha256"
        ).fetchall()
        return [dict(row) for row in rows]

    def save_eval_run(
        self,
        *,
        run_id: str,
        video_sha256: str,
        mission_id: str,
        mission_version: int,
        alerts: int,
        result_json: str,
        finished_at_utc: datetime,
    ) -> None:
        self._save(
            "eval_runs",
            (
                run_id,
                video_sha256,
                mission_id,
                mission_version,
                alerts,
                result_json,
                _utc_text(finished_at_utc),
            ),
        )

    def delete_eval_run(self, run_id: str) -> bool:
        return self._delete("eval_runs", run_id)

    def list_eval_runs(
        self, video_sha256: str | None = None, limit: int = 100
    ) -> list[MetadataRow]:
        columns = ", ".join(_COLUMNS["eval_runs"])
        if video_sha256 is None:
            rows = self._connection.execute(
                f"SELECT {columns} FROM eval_runs ORDER BY finished_at_utc DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self._connection.execute(
                f"SELECT {columns} FROM eval_runs WHERE video_sha256 = ? "
                "ORDER BY finished_at_utc DESC LIMIT ?",
                (video_sha256, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_observation(self, observation: Observation, *, admission_status: str) -> None:
        model = observation.model
        self._save(
            "observations_meta",
            (
                observation.observation_id,
                observation.session_id,
                observation.stream_id,
                observation.source_kind,
                observation.seq,
                admission_status,
                _utc_text(observation.received_at_utc),
                json.dumps(sorted(observation.quality_flags), separators=(",", ":")),
                model.id if model is not None else None,
                model.revision if model is not None else None,
            ),
        )

    def get_observation(self, observation_id: str) -> MetadataRow | None:
        return self._get("observations_meta", observation_id)

    def delete_observation(self, observation_id: str) -> bool:
        return self._delete("observations_meta", observation_id)

    def save_decision(self, decision: RiskDecision, *, decision_id: int | None = None) -> int:
        row_id = self._save(
            "decisions",
            (
                decision_id,
                decision.session_id,
                decision.risk_event_id,
                decision.scenario_id,
                decision.previous_state,
                decision.state,
                json.dumps(decision.reason_codes, separators=(",", ":")),
                json.dumps(decision.evidence_ids, separators=(",", ":")),
                decision.policy_version,
                _utc_text(decision.decided_at_utc),
            ),
        )
        return decision_id if decision_id is not None else row_id

    def get_decision(self, decision_id: int) -> MetadataRow | None:
        return self._get("decisions", decision_id)

    def delete_decision(self, decision_id: int) -> bool:
        return self._delete("decisions", decision_id)

    def save_alert(
        self,
        alert: Alert,
        *,
        session_id: str,
        risk_event_id: str,
        scenario_id: str,
        alert_seq: int,
        updated_at_utc: datetime,
    ) -> None:
        self._save(
            "alerts",
            (
                alert.alert_id,
                session_id,
                risk_event_id,
                scenario_id,
                alert_seq,
                alert.delivery_state,
                _utc_text(alert.valid_until_utc) if alert.valid_until_utc is not None else None,
                _utc_text(updated_at_utc),
            ),
        )

    def get_alert(self, alert_id: str) -> MetadataRow | None:
        return self._get("alerts", alert_id)

    def delete_alert(self, alert_id: str) -> bool:
        return self._delete("alerts", alert_id)

    def purge_expired(self, *, now_utc: datetime, retention_days: int) -> dict[str, int]:
        """Delete each table's rows strictly older than its own retention cutoff.

        There is no session cascade: observations, decisions and alerts have
        independent retention timestamps, as specified in SPEC 8.1.
        """
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1")
        cutoff = _utc_text(now_utc - timedelta(days=retention_days))
        deleted: dict[str, int] = {}
        with self._connection:
            for table, column in _RETENTION_COLUMNS.items():
                cursor = self._connection.execute(
                    f"DELETE FROM {table} WHERE {column} < ?", (cutoff,)
                )
                deleted[table] = cursor.rowcount
        return deleted

    def _save(self, table: _Table, values: tuple[_Value, ...]) -> int:
        # Do not let SQLite's permissive TEXT affinity store bytes as BLOBs.
        if any(value is not None and type(value) not in (str, int) for value in values):
            raise TypeError("metadata values must be text, integers or null")
        columns = _COLUMNS[table]
        updates = ", ".join(f"{column} = excluded.{column}" for column in columns[1:])
        with self._connection:
            cursor = self._connection.execute(
                f"INSERT INTO {table} ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)}) "
                f"ON CONFLICT ({columns[0]}) DO UPDATE SET {updates}",
                values,
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def _get(self, table: _Table, key: str | int) -> MetadataRow | None:
        columns = _COLUMNS[table]
        row = self._connection.execute(
            f"SELECT {', '.join(columns)} FROM {table} WHERE {columns[0]} = ?", (key,)
        ).fetchone()
        return dict(row) if row is not None else None

    def _delete(self, table: _Table, key: str | int) -> bool:
        with self._connection:
            cursor = self._connection.execute(
                f"DELETE FROM {table} WHERE {_COLUMNS[table][0]} = ?", (key,)
            )
            return cursor.rowcount > 0
