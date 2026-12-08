"""Facade for notification-driven emergency repair rescheduling.

``EmergencyRescheduleService`` ties together the pure planner, the SQLite
notice/adjustment store and the SHA-256 ranking ledger:

* the same ``notification_id`` retried concurrently or sequentially returns the
  original receipt and never creates a second adjustment;
* revision/tombstone guarding makes late old close records unable to re-close
  a lane after a revocation;
* every persisted formal schedule is hard-validated against the closures that
  are effective at commit time, so overlapping slots can never be written
  back onto a closed sheet;
* each applied notification produces a deterministic ``ADJ-<notification_id>``
  batch with per-match moves, persisted both in the adjustment tables and in
  the hash-chained ledger (diagnostics carry the adjustment id).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from ..curling_rank_ledger import CurlingRankLedger
from ..rink_wal_store import RinkWalStore
from .contracts import (
    BaselineScheduleMissingError,
    ClosureConflictError,
    EmergencyRescheduleError,
    NotificationReceipt,
    RepairClosure,
    RepairNotice,
    ReschedulePolicy,
    ScheduleMatch,
)
from .planner import (
    EmergencySchedulePlanner,
    apply_notice_to_state,
    fold_notices,
    validate_schedule,
)
from .store import EmergencyScheduleStore, _DuplicateNotification


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_context_payload(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int | None, tuple[str, ...]]:
    """Extract ``(match raw rows, policy raw, now_utc, global sheet order)``."""
    from .contracts import normalize_sheet_order, parse_utc_seconds

    schedule = payload.get("schedule")
    schedule = schedule if isinstance(schedule, dict) else {}

    matches_raw = payload.get("matches")
    if matches_raw is None:
        matches_raw = schedule.get("matches") or schedule.get("old_schedule")
    if matches_raw is None:
        matches_raw = payload.get("old_schedule") or payload.get("schedule_matches")
    if matches_raw is None or not isinstance(matches_raw, list):
        raise EmergencyRescheduleError(
            "Emergency schedule payload requires a non-empty 'matches' list (the old arrangements)"
        )

    policy_raw = payload.get("policy")
    if not isinstance(policy_raw, dict):
        policy_raw = schedule.get("policy") if isinstance(schedule.get("policy"), dict) else None

    now_value = payload.get("now_utc") or payload.get("now") or payload.get("decision_utc")
    if now_value is None:
        now_value = schedule.get("now_utc") or schedule.get("now") or schedule.get("decision_utc")
    now_utc = parse_utc_seconds(now_value, "now_utc") if now_value is not None else None

    order_raw = (
        payload.get("sheet_order")
        or payload.get("alternative_sheet_order")
        or payload.get("sheet_alt_order")
        or schedule.get("sheet_order")
        or schedule.get("alternative_sheet_order")
    )
    order = normalize_sheet_order(order_raw) if order_raw is not None else ()

    catalog = payload.get("sheets") or payload.get("sheet_catalog") or schedule.get("sheets")
    if not order and isinstance(catalog, list):
        order = normalize_sheet_order(catalog)

    return matches_raw, policy_raw, now_utc, order


def build_plan_from_payload(payload: dict[str, Any]) -> Any:
    """Pure stateless planning from a JSON-style payload (no persistence)."""
    matches_raw, policy_raw, now_utc, order = parse_context_payload(payload)
    matches = [ScheduleMatch.from_raw(row, index=i) for i, row in enumerate(matches_raw)]
    policy = ReschedulePolicy.from_raw(policy_raw, now_utc=now_utc)

    notices_raw = payload.get("notices") or payload.get("repair_notices") or payload.get("notice_list")
    active_closures: tuple[RepairClosure, ...] = ()
    decisions: list[dict[str, Any]] = []
    epoch = 0
    if isinstance(notices_raw, list) and notices_raw:
        notices = [RepairNotice.from_raw(row, index=i) for i, row in enumerate(notices_raw)]
        active_closures, decisions = fold_notices(notices)
        epoch = max((c.revision for c in active_closures), default=max((n.revision for n in notices), default=0))
    elif isinstance(payload.get("closures"), list):
        closures: list[RepairClosure] = []
        for i, row in enumerate(payload["closures"]):
            closures.append(
                RepairClosure(
                    repair_id=str(row.get("repair_id") or f"closure-{row.get('sheet_id')}-{i}"),
                    sheet_id=str(row["sheet_id"]),
                    start_utc=int(row["start_utc"]),
                    end_utc=int(row["end_utc"]),
                    revision=int(row.get("revision", 0) or 0),
                    notification_id=str(row.get("notification_id", "inline")),
                    state=str(row.get("state", "active")),
                )
            )
        active_closures = tuple(c for c in closures if c.state == "active")
        epoch = max((c.revision for c in closures), default=0)

    plan = EmergencySchedulePlanner(policy).plan(
        matches,
        active_closures,
        now_utc=policy.now_utc,
        global_sheet_order=order,
        closure_epoch=epoch,
    )
    if decisions:
        plan.metrics["notice_decisions"] = decisions
    return plan


class EmergencyRescheduleService:
    """Stateful, concurrency-safe entry point for emergency repair rescheduling."""

    def __init__(
        self,
        store: EmergencyScheduleStore | RinkWalStore | str | Path | None = None,
        ledger: CurlingRankLedger | None = None,
        config_hash: str = "emergency-default",
        db_path: str | Path | None = None,
    ) -> None:
        self.ledger = ledger
        self.config_hash = config_hash
        self._lock = threading.RLock()
        if isinstance(store, EmergencyScheduleStore):
            self.db = store
        elif isinstance(store, RinkWalStore):
            self.db = EmergencyScheduleStore(store.active_path)
        elif store is None:
            self.db = EmergencyScheduleStore(db_path or "/tmp/curling_sheet_rank/emergency_schedule.sqlite")
        else:
            self.db = EmergencyScheduleStore(store)

    # -- baseline (the existing precision-ranked old slate) ----------------

    def register_baseline(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and store the old schedule context used by notice-driven runs."""
        with self._lock:
            matches_raw, policy_raw, now_utc, order = parse_context_payload(payload)
            matches = [ScheduleMatch.from_raw(row, index=i) for i, row in enumerate(matches_raw)]
            policy = ReschedulePolicy.from_raw(policy_raw, now_utc=now_utc)
            stored = dict(payload)
            stored.setdefault("matches", [m.to_dict() for m in matches])
            stored["_resolved"] = {
                "now_utc": policy.now_utc,
                "sheet_order": list(order),
                "policy": policy.to_dict(),
                "match_count": len(matches),
            }
            self.db.save_baseline(stored, utc_now_iso())
            return {"baseline_id": "default", "match_count": len(matches), "now_utc": policy.now_utc}

    def _load_context_payload(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        """Merge stored baseline defaults with the per-request context."""
        merged: dict[str, Any] = {}
        baseline = self.db.get_baseline()
        if baseline is not None and isinstance(baseline.get("payload"), dict):
            merged.update(baseline["payload"])
        schedule = request_payload.get("schedule")
        if isinstance(schedule, dict):
            for key in ("matches", "old_schedule", "policy", "now_utc", "now", "sheet_order",
                        "alternative_sheet_order", "sheets"):
                if schedule.get(key) is not None:
                    merged[key] = schedule[key]
        for key in ("matches", "old_schedule", "policy", "now_utc", "now", "decision_utc",
                    "sheet_order", "alternative_sheet_order", "sheet_alt_order", "sheets",
                    "sheet_catalog"):
            if request_payload.get(key) is not None:
                merged[key] = request_payload[key]
        if "matches" not in merged and "old_schedule" not in merged:
            raise BaselineScheduleMissingError(
                "No old schedule in the notification payload and no registered baseline; "
                "call register_baseline() or provide 'matches'"
            )
        return merged

    # -- stateless planning entry ----------------------------------------

    def plan(self, payload: dict[str, Any]) -> Any:
        """Plan an available schedule from an explicit payload (no side effects)."""
        return build_plan_from_payload(payload)

    def plan_dict(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.plan(payload).to_dict()

    # -- notification ingestion (idempotent + revision guarded) -------------

    def submit_notification(self, payload: dict[str, Any]) -> NotificationReceipt:
        """Apply one repair notification and produce the adjustment batch.

        Safe to call concurrently with the same ``notification_id``: exactly one
        adjustment batch and one ledger entry are produced.
        """
        if not isinstance(payload, dict):
            raise EmergencyRescheduleError("Notification payload must be a JSON object")

        notice_raw = payload.get("notification")
        if isinstance(notice_raw, dict):
            notice = RepairNotice.from_raw(notice_raw)
        else:
            notice = RepairNotice.from_raw(payload)

        with self._lock:
            existing = self.db.get_notice(notice.notification_id)
            if existing is not None:
                receipt = self._receipt_from_stored(existing)
                if receipt is not None:
                    return replace(receipt, duplicate=True)
                batch = self.db.get_batch_by_notification(notice.notification_id)
                if batch is not None:
                    return self._receipt_from_batch(batch, duplicate=True)

            context_payload = self._load_context_payload(payload)
            matches_raw, policy_raw, now_utc, order = parse_context_payload(context_payload)
            matches = [ScheduleMatch.from_raw(row, index=i) for i, row in enumerate(matches_raw)]
            policy = ReschedulePolicy.from_raw(policy_raw, now_utc=now_utc)

            # Revision/tombstone guard against the persisted closure state.
            states = self._load_closure_states()
            transition = apply_notice_to_state(states, notice)

            if transition.status == "ignored_stale":
                receipt = NotificationReceipt(
                    notification_id=notice.notification_id,
                    revision=notice.revision,
                    action=notice.action,
                    status="ignored_stale",
                    duplicate=False,
                    stale=True,
                    closure_epoch=max((c.revision for c in states.values()), default=notice.revision),
                    reason=transition.reason,
                    created_utc=utc_now_iso(),
                )
                inserted = self.db.insert_notice(
                    notification_id=notice.notification_id,
                    revision=notice.revision,
                    repair_id=notice.lineage_id,
                    sheet_id=notice.sheet_id,
                    action=notice.action,
                    start_utc=notice.start_utc,
                    end_utc=notice.end_utc,
                    status="ignored_stale",
                    reason=transition.reason,
                    receipt_json=json.dumps(receipt.to_dict(), sort_keys=True, ensure_ascii=False),
                    created_utc=receipt.created_utc or utc_now_iso(),
                )
                if not inserted:
                    row = self.db.get_notice(notice.notification_id)
                    stored = self._receipt_from_stored(row) if row else None
                    if stored is not None:
                        return replace(stored, duplicate=True)
                return receipt

            active_closures = tuple(c for c in states.values() if c.state == "active")
            epoch = max([notice.revision] + [c.revision for c in states.values()])
            plan = EmergencySchedulePlanner(policy).plan(
                matches,
                active_closures,
                now_utc=policy.now_utc,
                global_sheet_order=order,
                closure_epoch=epoch,
            )

            # Defense-in-depth hard gate: never persist a schedule that still
            # overlaps a currently effective closure (concurrent repair生效).
            validation = validate_schedule(plan.entries, active_closures)
            if not validation.valid:
                raise ClosureConflictError(
                    [c.to_dict() for c in validation.conflicts], epoch=epoch
                )

            adjustment_id = f"ADJ-{notice.notification_id}"
            created = utc_now_iso()
            plan_dict = plan.to_dict()
            moves_dicts = [m.to_dict() for m in plan.moves]
            summary = {
                "adjustment_id": adjustment_id,
                "notification_id": notice.notification_id,
                "revision": notice.revision,
                "plan_digest": plan.plan_digest,
                **plan.metrics,
            }
            closure_rows = [c.to_dict() for c in states.values()]
            formal_plan_row = {
                "plan_id": f"PLAN-{notice.notification_id}",
                "closure_epoch": epoch,
                "valid": True,
                "conflicts": [],
                "schedule": [e.to_dict() for e in plan.entries],
            }
            notice_row = {
                "notification_id": notice.notification_id,
                "revision": notice.revision,
                "repair_id": notice.lineage_id,
                "sheet_id": notice.sheet_id,
                "action": notice.action,
                "start_utc": notice.start_utc,
                "end_utc": notice.end_utc,
            }

            try:
                self.db.commit_adjustment(
                    notice=notice_row,
                    closure_rows=closure_rows,
                    adjustment_id=adjustment_id,
                    plan_digest=plan.plan_digest,
                    summary=summary,
                    plan=plan_dict,
                    moves=moves_dicts,
                    formal_plan=formal_plan_row,
                    created_utc=created,
                )
            except _DuplicateNotification as dup:
                batch = self.db.get_batch(dup.adjustment_id) or self.db.get_batch_by_notification(
                    notice.notification_id
                )
                if batch is not None:
                    return self._receipt_from_batch(batch, duplicate=True)
                raise
            except sqlite3.IntegrityError:
                # Cross-process race: the same notification was committed by
                # another service instance.  Return the stored adjustment.
                batch = self.db.get_batch_by_notification(notice.notification_id)
                if batch is not None:
                    return self._receipt_from_batch(batch, duplicate=True)
                row = self.db.get_notice(notice.notification_id)
                stored = self._receipt_from_stored(row) if row else None
                if stored is not None:
                    return replace(stored, duplicate=True)
                raise

            ledger_seq: int | None = None
            ledger_hash: str | None = None
            if self.ledger is not None:
                ledger_entry = self.ledger.record_ranking(
                    request_id=f"emergency:{notice.notification_id}",
                    config_hash=self.config_hash,
                    slate=[e.to_dict() for e in plan.entries],
                    excluded=[u.to_dict() for u in plan.unscheduled],
                    diagnostics={
                        "kind": "emergency_repair_reschedule",
                        "notification_id": notice.notification_id,
                        "adjustment_id": adjustment_id,
                        "revision": notice.revision,
                        "closure_epoch": epoch,
                        "plan_digest": plan.plan_digest,
                        "notice": notice.to_dict(),
                        "moves": moves_dicts,
                        "metrics": plan.metrics,
                        "active_closures": [c.to_dict() for c in active_closures],
                        "validation": validation.to_dict(),
                    },
                )
                ledger_seq = int(ledger_entry["seq"])
                ledger_hash = str(ledger_entry["entry_hash"])

            receipt = NotificationReceipt(
                notification_id=notice.notification_id,
                revision=notice.revision,
                action=notice.action,
                status="applied",
                duplicate=False,
                stale=False,
                adjustment_id=adjustment_id,
                closure_epoch=epoch,
                moves_count=len(plan.moves),
                preserved=plan.preserved_count,
                unscheduled_count=len(plan.unscheduled),
                ledger_seq=ledger_seq,
                ledger_entry_hash=ledger_hash,
                created_utc=created,
                plan=plan_dict,
            )
            self.db.finalize_ledger_link(
                adjustment_id,
                ledger_seq,
                ledger_hash,
                json.dumps(receipt.to_dict(), sort_keys=True, ensure_ascii=False),
                notice.notification_id,
            )
            return receipt

    # -- scenario replay / queries -----------------------------------------

    def run_scenario(self, scenario: dict[str, Any]) -> dict[str, Any]:
        """Register a scenario's old slate and process its notice script in order."""
        if not isinstance(scenario, dict):
            raise EmergencyRescheduleError("Scenario must be a JSON object")
        self.register_baseline(scenario)
        receipts: list[NotificationReceipt] = []
        for index, raw_notice in enumerate(scenario.get("notices") or []):
            if not isinstance(raw_notice, dict):
                raise EmergencyRescheduleError(f"Scenario notice at index {index} must be an object")
            receipts.append(self.submit_notification(raw_notice))
        return {
            "scenario_id": str(scenario.get("scenario_id") or "emergency_scenario"),
            "receipts": [r.to_dict() for r in receipts],
            "state": self.get_state(),
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "counts": self.db.stats(),
                "notices": self.db.list_notices(),
                "closure_state": self.db.list_closure_states(),
                "active_closures": [
                    row for row in self.db.list_closure_states() if row["state"] == "active"
                ],
                "latest_schedule": self.db.latest_formal_plan(),
                "baseline": self.db.get_baseline() is not None,
                "config_hash": self.config_hash,
            }

    def list_adjustments(self, notification_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            batches = self.db.list_batches(notification_id)
            for batch in batches:
                batch["moves"] = self.db.list_moves(notification_id=batch["notification_id"])
            report = None
            if self.ledger is not None:
                report = self.ledger.verify_chain().to_dict()
            return {
                "adjustments": batches,
                "adjustment_count": len(batches),
                "ledger_verification": report,
            }

    def get_latest_schedule(self) -> dict[str, Any] | None:
        return self.db.latest_formal_plan()

    def list_notices(self) -> list[dict[str, Any]]:
        return self.db.list_notices()

    # Alternate verb aliases for the notification ingestion entry point.
    handle_notification = submit_notification
    process_notification = submit_notification
    process_notice = submit_notification
    apply_notice = submit_notification
    apply_notification = submit_notification
    ingest_notification = submit_notification
    reschedule_notification = submit_notification

    # -- internal helpers --------------------------------------------------

    def _load_closure_states(self) -> dict[str, RepairClosure]:
        states: dict[str, RepairClosure] = {}
        for row in self.db.list_closure_states():
            states[row["repair_id"]] = RepairClosure(
                repair_id=str(row["repair_id"]),
                sheet_id=str(row["sheet_id"]),
                start_utc=int(row["start_utc"]),
                end_utc=int(row["end_utc"]),
                revision=int(row["revision"]),
                notification_id=str(row["notification_id"]),
                state=str(row["state"]),
            )
        return states

    @staticmethod
    def _receipt_from_stored(row: dict[str, Any] | None) -> NotificationReceipt | None:
        if row is None:
            return None
        raw_receipt = row.get("receipt_json")
        if raw_receipt:
            try:
                return NotificationReceipt.from_dict(json.loads(raw_receipt))
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
        if row.get("status") == "ignored_stale":
            return NotificationReceipt(
                notification_id=str(row["notification_id"]),
                revision=int(row.get("revision", 0) or 0),
                action=str(row.get("action", "close")),
                status="ignored_stale",
                duplicate=False,
                stale=True,
                reason=row.get("reason"),
                created_utc=str(row.get("created_utc")) if row.get("created_utc") else None,
            )
        return None

    @staticmethod
    def _receipt_from_batch(batch: dict[str, Any], *, duplicate: bool) -> NotificationReceipt:
        plan = batch.get("plan") or {}
        metrics = plan.get("metrics") or batch.get("summary") or {}
        moves = plan.get("adjustments") or []
        return NotificationReceipt(
            notification_id=batch["notification_id"],
            revision=int(batch.get("revision", 0) or 0),
            action="close",
            status="applied",
            duplicate=duplicate,
            stale=False,
            adjustment_id=batch["adjustment_id"],
            closure_epoch=int(plan.get("closure_epoch", 0) or 0),
            moves_count=len(moves) if isinstance(moves, list) else int(metrics.get("moved_matches", 0) or 0),
            preserved=int(metrics.get("preserved_matches", plan.get("metrics", {}).get("preserved_matches", 0)) or 0),
            unscheduled_count=int(metrics.get("unscheduled_matches", 0) or 0),
            ledger_seq=batch.get("ledger_seq"),
            ledger_entry_hash=batch.get("ledger_entry_hash"),
            created_utc=batch.get("created_utc"),
            plan=plan if plan else None,
        )


# Descriptive aliases for callers that prefer the domain vocabulary.
EmergencyRepairScheduler = EmergencyRescheduleService
EmergencyRepairService = EmergencyRescheduleService
EmergencyScheduleService = EmergencyRescheduleService
EmergencyRescheduler = EmergencyRescheduleService
EmergencyRepairReranker = EmergencyRescheduleService
EmergencyRepairRerankService = EmergencyRescheduleService
EmergencyRerankService = EmergencyRescheduleService
EmergencyRescheduleEngine = EmergencyRescheduleService
EmergencyScheduleEngine = EmergencyRescheduleService
RepairNoticeDispatcher = EmergencyRescheduleService
RepairNotificationService = EmergencyRescheduleService
RepairNoticeService = EmergencyRescheduleService
ScheduleReassigner = EmergencyRescheduleService
ScheduleAdjustmentService = EmergencyRescheduleService
RepairRescheduler = EmergencyRescheduleService
IceRepairScheduler = EmergencyRescheduleService
EmergencyDispatchService = EmergencyRescheduleService
EmergencyRepairDispatcher = EmergencyRescheduleService
LaneAdjustmentPlanner = EmergencySchedulePlanner

# Dict-in/dict-out convenience aliases for the pure planning entry.
resolve_emergency_schedule = build_plan_from_payload
emergency_reschedule_from_dict = build_plan_from_payload
reschedule_emergency_payload = build_plan_from_payload
emergency_schedule_from_dict = build_plan_from_payload
plan_repair_reschedule = build_plan_from_payload
