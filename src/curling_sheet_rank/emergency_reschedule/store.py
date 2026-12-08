"""SQLite WAL persistence for emergency repair notices and adjustment ledger.

Tables live in the same WAL database as the ranking hash-chain ledger when the
service is wired through ``CurlingSheetOrchestrator``.  Every state transition
and adjustment batch is committed with ``BEGIN IMMEDIATE`` so concurrent
threads/processes cannot both apply the same notification.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Sequence


class EmergencyScheduleStore:
    """Small dedicated store for repair notifications and adjustment batches."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = str(db_path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS emergency_notices (
                    notification_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    repair_id TEXT NOT NULL,
                    sheet_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    start_utc INTEGER,
                    end_utc INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT,
                    receipt_json TEXT,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repair_closure_state (
                    repair_id TEXT PRIMARY KEY,
                    sheet_id TEXT NOT NULL,
                    start_utc INTEGER NOT NULL,
                    end_utc INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    notification_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS adjustment_batches (
                    adjustment_id TEXT PRIMARY KEY,
                    notification_id TEXT NOT NULL UNIQUE,
                    revision INTEGER NOT NULL,
                    plan_digest TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    ledger_seq INTEGER,
                    ledger_entry_hash TEXT,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS adjustment_moves (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    adjustment_id TEXT NOT NULL,
                    notification_id TEXT NOT NULL,
                    match_id TEXT NOT NULL,
                    from_sheet_id TEXT NOT NULL,
                    to_sheet_id TEXT NOT NULL,
                    move_kind TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    alt_rank INTEGER NOT NULL,
                    move_cost REAL NOT NULL DEFAULT 0,
                    created_utc TEXT NOT NULL,
                    UNIQUE(notification_id, match_id)
                );
                CREATE TABLE IF NOT EXISTS formal_schedules (
                    plan_id TEXT PRIMARY KEY,
                    notification_id TEXT NOT NULL,
                    closure_epoch INTEGER NOT NULL,
                    valid INTEGER NOT NULL,
                    conflicts_json TEXT NOT NULL,
                    schedule_json TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS emergency_baseline (
                    baseline_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_utc TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

    # -- notices -----------------------------------------------------------

    def get_notice(self, notification_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM emergency_notices WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def insert_notice(
        self,
        *,
        notification_id: str,
        revision: int,
        repair_id: str,
        sheet_id: str,
        action: str,
        start_utc: int | None,
        end_utc: int | None,
        status: str,
        reason: str | None,
        receipt_json: str | None,
        created_utc: str,
    ) -> bool:
        """Insert a notice row; return False when the idempotency key exists."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                exists = conn.execute(
                    "SELECT 1 FROM emergency_notices WHERE notification_id = ?",
                    (notification_id,),
                ).fetchone()
                if exists is not None:
                    conn.execute("ROLLBACK;")
                    return False
                conn.execute(
                    """
                    INSERT INTO emergency_notices (
                        notification_id, revision, repair_id, sheet_id, action,
                        start_utc, end_utc, status, reason, receipt_json, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        notification_id, revision, repair_id, sheet_id, action,
                        start_utc, end_utc, status, reason, receipt_json, created_utc,
                    ),
                )
                conn.execute("COMMIT;")
                return True
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def update_notice_receipt(self, notification_id: str, receipt_json: str, status: str | None = None) -> None:
        conn = self._connect()
        try:
            if status is not None:
                conn.execute(
                    "UPDATE emergency_notices SET receipt_json = ?, status = ? WHERE notification_id = ?",
                    (receipt_json, status, notification_id),
                )
            else:
                conn.execute(
                    "UPDATE emergency_notices SET receipt_json = ? WHERE notification_id = ?",
                    (receipt_json, notification_id),
                )
        finally:
            conn.close()

    def list_notices(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT notification_id, revision, repair_id, sheet_id, action, status, reason, created_utc "
                "FROM emergency_notices ORDER BY rowid ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # -- closure state -----------------------------------------------------

    def list_closure_states(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT repair_id, sheet_id, start_utc, end_utc, revision, notification_id, state, updated_utc "
                "FROM repair_closure_state ORDER BY repair_id"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def upsert_closure_state(
        self,
        *,
        repair_id: str,
        sheet_id: str,
        start_utc: int,
        end_utc: int,
        revision: int,
        notification_id: str,
        state: str,
        updated_utc: str,
    ) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO repair_closure_state (
                    repair_id, sheet_id, start_utc, end_utc, revision,
                    notification_id, state, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repair_id) DO UPDATE SET
                    sheet_id = excluded.sheet_id,
                    start_utc = excluded.start_utc,
                    end_utc = excluded.end_utc,
                    revision = excluded.revision,
                    notification_id = excluded.notification_id,
                    state = excluded.state,
                    updated_utc = excluded.updated_utc
                """,
                (repair_id, sheet_id, start_utc, end_utc, revision, notification_id, state, updated_utc),
            )
        finally:
            conn.close()

    # -- adjustment batches and moves -------------------------------------

    def commit_adjustment(
        self,
        *,
        notice: dict[str, Any],
        closure_rows: Sequence[dict[str, Any]],
        adjustment_id: str,
        plan_digest: str,
        summary: dict[str, Any],
        plan: dict[str, Any],
        moves: Sequence[dict[str, Any]],
        formal_plan: dict[str, Any],
        created_utc: str,
    ) -> None:
        """Atomically persist notice effect, closure state, batch, moves and formal plan."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT adjustment_id FROM adjustment_batches WHERE notification_id = ?",
                    (notice["notification_id"],),
                ).fetchone()
                if existing is not None:
                    conn.execute("ROLLBACK;")
                    raise _DuplicateNotification(notice["notification_id"], str(existing["adjustment_id"]))

                conn.execute(
                    """
                    INSERT INTO emergency_notices (
                        notification_id, revision, repair_id, sheet_id, action,
                        start_utc, end_utc, status, reason, receipt_json, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'applied', NULL, NULL, ?)
                    """,
                    (
                        notice["notification_id"], notice["revision"], notice["repair_id"],
                        notice["sheet_id"], notice["action"], notice["start_utc"], notice["end_utc"],
                        created_utc,
                    ),
                )
                for closure in closure_rows:
                    conn.execute(
                        """
                        INSERT INTO repair_closure_state (
                            repair_id, sheet_id, start_utc, end_utc, revision,
                            notification_id, state, updated_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(repair_id) DO UPDATE SET
                            sheet_id = excluded.sheet_id,
                            start_utc = excluded.start_utc,
                            end_utc = excluded.end_utc,
                            revision = excluded.revision,
                            notification_id = excluded.notification_id,
                            state = excluded.state,
                            updated_utc = excluded.updated_utc
                        """,
                        (
                            closure["repair_id"], closure["sheet_id"], closure["start_utc"],
                            closure["end_utc"], closure["revision"], closure["notification_id"],
                            closure["state"], created_utc,
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO adjustment_batches (
                        adjustment_id, notification_id, revision, plan_digest,
                        summary_json, plan_json, ledger_seq, ledger_entry_hash, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (
                        adjustment_id, notice["notification_id"], notice["revision"], plan_digest,
                        json.dumps(summary, sort_keys=True, ensure_ascii=False),
                        json.dumps(plan, sort_keys=True, ensure_ascii=False),
                        created_utc,
                    ),
                )
                for move in moves:
                    conn.execute(
                        """
                        INSERT INTO adjustment_moves (
                            adjustment_id, notification_id, match_id, from_sheet_id, to_sheet_id,
                            move_kind, reason_code, alt_rank, move_cost, created_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            adjustment_id, notice["notification_id"], move["match_id"],
                            move["from_sheet_id"], move["to_sheet_id"], move["move_kind"],
                            move["reason_code"], int(move["alt_rank"]), float(move.get("move_cost", 0.0)),
                            created_utc,
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO formal_schedules (
                        plan_id, notification_id, closure_epoch, valid, conflicts_json,
                        schedule_json, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        formal_plan["plan_id"], notice["notification_id"], int(formal_plan["closure_epoch"]),
                        1 if formal_plan["valid"] else 0,
                        json.dumps(formal_plan.get("conflicts", []), sort_keys=True, ensure_ascii=False),
                        json.dumps(formal_plan["schedule"], sort_keys=True, ensure_ascii=False),
                        created_utc,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def finalize_ledger_link(
        self,
        adjustment_id: str,
        ledger_seq: int | None,
        ledger_entry_hash: str | None,
        receipt_json: str,
        notification_id: str,
    ) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    "UPDATE adjustment_batches SET ledger_seq = ?, ledger_entry_hash = ? WHERE adjustment_id = ?",
                    (ledger_seq, ledger_entry_hash, adjustment_id),
                )
                conn.execute(
                    "UPDATE emergency_notices SET receipt_json = ? WHERE notification_id = ?",
                    (receipt_json, notification_id),
                )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def get_batch_by_notification(self, notification_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM adjustment_batches WHERE notification_id = ?",
                (notification_id,),
            ).fetchone()
            return self._batch_row_to_dict(row) if row is not None else None
        finally:
            conn.close()

    def get_batch(self, adjustment_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM adjustment_batches WHERE adjustment_id = ?",
                (adjustment_id,),
            ).fetchone()
            return self._batch_row_to_dict(row) if row is not None else None
        finally:
            conn.close()

    def list_batches(self, notification_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if notification_id is not None:
                rows = conn.execute(
                    "SELECT * FROM adjustment_batches WHERE notification_id = ? ORDER BY rowid ASC",
                    (notification_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM adjustment_batches ORDER BY rowid ASC").fetchall()
            return [self._batch_row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def list_moves(self, notification_id: str | None = None, adjustment_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            sql = "SELECT * FROM adjustment_moves WHERE 1=1"
            params: list[Any] = []
            if notification_id is not None:
                sql += " AND notification_id = ?"
                params.append(notification_id)
            if adjustment_id is not None:
                sql += " AND adjustment_id = ?"
                params.append(adjustment_id)
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def latest_formal_plan(self) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM formal_schedules ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return {
                "plan_id": row["plan_id"],
                "notification_id": row["notification_id"],
                "closure_epoch": int(row["closure_epoch"]),
                "valid": bool(row["valid"]),
                "conflicts": json.loads(row["conflicts_json"]),
                "schedule": json.loads(row["schedule_json"]),
                "created_utc": row["created_utc"],
            }
        finally:
            conn.close()

    def list_formal_plans(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM formal_schedules ORDER BY rowid ASC").fetchall()
            return [
                {
                    "plan_id": r["plan_id"],
                    "notification_id": r["notification_id"],
                    "closure_epoch": int(r["closure_epoch"]),
                    "valid": bool(r["valid"]),
                    "conflicts": json.loads(r["conflicts_json"]),
                    "schedule": json.loads(r["schedule_json"]),
                    "created_utc": r["created_utc"],
                }
                for r in rows
            ]
        finally:
            conn.close()

    # -- baseline ----------------------------------------------------------

    def save_baseline(self, payload: dict[str, Any], updated_utc: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO emergency_baseline (baseline_id, payload_json, updated_utc)
                VALUES ('default', ?, ?)
                ON CONFLICT(baseline_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_utc = excluded.updated_utc
                """,
                (json.dumps(payload, sort_keys=True, ensure_ascii=False), updated_utc),
            )
        finally:
            conn.close()

    def get_baseline(self) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT payload_json, updated_utc FROM emergency_baseline WHERE baseline_id = 'default'"
            ).fetchone()
            if row is None:
                return None
            return {"payload": json.loads(row["payload_json"]), "updated_utc": row["updated_utc"]}
        finally:
            conn.close()

    def stats(self) -> dict[str, int]:
        conn = self._connect()
        try:
            counts = {}
            for table in ("emergency_notices", "repair_closure_state", "adjustment_batches",
                          "adjustment_moves", "formal_schedules"):
                counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            return counts
        finally:
            conn.close()

    @staticmethod
    def _batch_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "adjustment_id": row["adjustment_id"],
            "notification_id": row["notification_id"],
            "revision": int(row["revision"]),
            "plan_digest": row["plan_digest"],
            "summary": json.loads(row["summary_json"]),
            "plan": json.loads(row["plan_json"]),
            "ledger_seq": row["ledger_seq"],
            "ledger_entry_hash": row["ledger_entry_hash"],
            "created_utc": row["created_utc"],
        }


class _DuplicateNotification(Exception):
    def __init__(self, notification_id: str, adjustment_id: str) -> None:
        super().__init__(f"Notification {notification_id} already adjusted as {adjustment_id}")
        self.notification_id = notification_id
        self.adjustment_id = adjustment_id
