"""Contracts for emergency repair-notice driven old-schedule rescheduling.

The subsystem turns an existing precision-ranked slate (the "old arrangements")
into a legal post-repair available schedule.  All time boundaries are normalized
to UTC integer seconds and intervals are treated as half-open ``[start, end)``
so touching endpoints never count as a conflict.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any, Sequence


class EmergencyRescheduleError(ValueError):
    """Base error for emergency repair rescheduling."""

    code = "EMERGENCY_RESCHEDULE_ERROR"

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class NotificationIdempotencyError(EmergencyRescheduleError):
    """A notification is missing its idempotency key."""

    code = "NOTIFICATION_ID_REQUIRED"


class BaselineScheduleMissingError(EmergencyRescheduleError):
    """A stateful notice was received without a registered old schedule."""

    code = "BASELINE_SCHEDULE_REQUIRED"


class ClosureConflictError(EmergencyRescheduleError):
    """A formal schedule still overlaps an effective closed sheet window."""

    code = "CLOSURE_CONFLICT"

    def __init__(self, conflicts: Sequence[dict[str, Any]], epoch: int = 0) -> None:
        self.conflicts = list(conflicts)
        self.epoch = epoch
        details = "; ".join(
            f"{c.get('match_id')} on {c.get('sheet_id')} overlaps {c.get('closure_repair_id')}"
            for c in self.conflicts[:5]
        )
        super().__init__(f"Formal schedule violates {len(self.conflicts)} active closure(s): {details}")


def parse_utc_seconds(raw_ts: Any, label: str = "timestamp") -> int:
    """Parse ISO-8601 (``Z``/offset) or numeric epoch into UTC integer seconds."""
    if isinstance(raw_ts, bool):
        raise EmergencyRescheduleError(f"{label} is not a valid timestamp: {raw_ts!r}")
    if isinstance(raw_ts, (int, float)):
        if not math.isfinite(float(raw_ts)):
            raise EmergencyRescheduleError(f"{label} is not finite: {raw_ts}")
        return int(round(float(raw_ts)))
    text = str(raw_ts or "").strip()
    if not text:
        raise EmergencyRescheduleError(f"{label} is empty")
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EmergencyRescheduleError(f"Invalid UTC timestamp for {label}: {raw_ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.astimezone(timezone.utc).timestamp())


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Half-open intersection test for ``[a_start, a_end)`` and ``[b_start, b_end)``."""
    if a_end <= a_start or b_end <= b_start:
        return False
    return a_start < b_end and b_start < a_end


def _first_present(raw: dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None and raw[key] != "":
            return raw[key]
    return None


def normalize_alternative_list(raw: Any) -> tuple[str, ...]:
    """Normalize an ordered alternative-sheet ranking.

    Accepts ``["S2", {"sheet_id": "S3", "rank": 1}, ...]``.  Dict entries are
    ordered by explicit ``rank``/``order`` then descending ``score``; plain
    strings keep their supplied order.
    """
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    if not isinstance(raw, Sequence) or isinstance(raw, (bytes, bytearray)):
        raise EmergencyRescheduleError(f"Alternative sheet list must be a sequence, got {type(raw)!r}")

    ranked: list[tuple[int, float, int, str]] = []
    plain: list[str] = []
    for idx, item in enumerate(raw):
        if isinstance(item, dict):
            sheet_id = _first_present(item, ("sheet_id", "sheet", "lane_id", "ice_sheet_id", "id", "sheetId"))
            if sheet_id is None:
                continue
            rank_val = _first_present(item, ("rank", "order", "priority", "preference_rank", "position"))
            rank = int(rank_val) if rank_val is not None else 10_000 + idx
            score_val = _first_present(item, ("score", "final_score", "base_score", "rating"))
            score = float(score_val) if score_val is not None else 0.0
            ranked.append((rank, -score, idx, str(sheet_id).strip()))
        else:
            text = str(item).strip()
            if text:
                plain.append(text)
    if ranked:
        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        ordered = [row[3] for row in ranked]
        # Explicitly ranked entries win; append unranked plain entries after them.
        for sheet_id in plain:
            if sheet_id not in ordered:
                ordered.append(sheet_id)
        return tuple(ordered)
    return tuple(plain)


def normalize_sheet_order(raw: Any) -> tuple[str, ...]:
    """Normalize a global sheet preference order (ids or ranked sheet dicts)."""
    return normalize_alternative_list(raw)


_ACTION_ALIASES = {
    "close": "close",
    "closed": "close",
    "repair": "close",
    "repairs": "close",
    "maintenance": "close",
    "maint": "close",
    "scrape": "close",
    "scraping": "close",
    "emergency_repair": "close",
    "emergency-close": "close",
    "repair_effective": "close",
    "active": "close",
    "封道": "close",
    "修冰": "close",
    "紧急修冰": "close",
    "修冰生效": "close",
    "关闭冰道": "close",
    "封冰": "close",
    "revoke": "revoke",
    "revoked": "revoke",
    "cancel": "revoke",
    "cancelled": "revoke",
    "canceled": "revoke",
    "withdraw": "revoke",
    "withdrawn": "revoke",
    "reopen": "revoke",
    "reopened": "revoke",
    "release": "revoke",
    "撤销": "revoke",
    "撤销修冰": "revoke",
    "取消修冰": "revoke",
    "取消": "revoke",
    "解封": "revoke",
    "恢复冰道": "revoke",
    "修冰撤销": "revoke",
}


@dataclass(frozen=True)
class RepairNotice:
    """One repair-notification delivery.

    ``notification_id`` is the retry idempotency key; ``revision`` is the
    monotonic source revision used to reject late stale records after a
    revocation.  ``repair_id`` is the lineage of one physical repair window.
    """

    notification_id: str
    revision: int
    sheet_id: str
    start_utc: int | None
    end_utc: int | None
    action: str = "close"
    repair_id: str | None = None
    received_utc: int | None = None
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if not self.notification_id or not str(self.notification_id).strip():
            raise NotificationIdempotencyError("Repair notice requires a non-empty notification_id")
        if not self.sheet_id or not str(self.sheet_id).strip():
            raise EmergencyRescheduleError("Repair notice requires sheet_id")
        if self.action not in ("close", "revoke"):
            raise EmergencyRescheduleError(f"Unknown repair notice action: {self.action!r}")
        if self.action == "close" and (self.start_utc is None or self.end_utc is None):
            raise EmergencyRescheduleError(
                f"Close notice {self.notification_id} requires repair window start/end"
            )
        if self.start_utc is not None and self.end_utc is not None and self.end_utc <= self.start_utc:
            raise EmergencyRescheduleError(
                f"Repair window invalid [{self.start_utc}, {self.end_utc}) for {self.notification_id}"
            )

    @property
    def is_revocation(self) -> bool:
        return self.action == "revoke"

    @property
    def lineage_id(self) -> str:
        if self.repair_id:
            return str(self.repair_id)
        if self.start_utc is not None and self.end_utc is not None:
            return f"repair-{self.sheet_id}-{self.start_utc}-{self.end_utc}"
        return f"repair-{self.sheet_id}-ALL"

    @classmethod
    def from_raw(cls, raw: dict[str, Any], index: int = 0) -> "RepairNotice":
        if not isinstance(raw, dict):
            raise EmergencyRescheduleError(f"Repair notice must be an object, got {type(raw)!r}")
        nid = _first_present(
            raw,
            ("notification_id", "notice_id", "notify_id", "event_id", "notification_no", "id", "uuid"),
        )
        if nid is None or not str(nid).strip():
            raise NotificationIdempotencyError(
                "Repair notice requires notification_id (or notice_id/event_id/id)"
            )
        revision_raw = _first_present(
            raw, ("revision", "rev", "seq", "sequence", "version", "event_seq", "notice_revision", "rev_no")
        )
        if revision_raw is None:
            revision = int(index) + 1
        else:
            revision = int(revision_raw)

        sheet_id = _first_present(
            raw, ("sheet_id", "sheet", "lane_id", "ice_sheet_id", "sheetId", "sheet_no")
        )
        if sheet_id is None:
            raise EmergencyRescheduleError(f"Notice {nid} requires sheet_id")

        start_val = _first_present(
            raw, ("start_utc", "start", "window_start_utc", "repair_start_utc", "repair_start", "effective_start")
        )
        end_val = _first_present(
            raw, ("end_utc", "end", "window_end_utc", "repair_end_utc", "repair_end", "effective_end")
        )
        start_utc = parse_utc_seconds(start_val, f"{nid}.start") if start_val is not None else None
        end_utc = parse_utc_seconds(end_val, f"{nid}.end") if end_val is not None else None

        action_raw = _first_present(
            raw, ("action", "type", "notice_type", "event_type", "kind", "status", "notice_action")
        )
        action_text = str(action_raw or "close").strip().lower()
        action = _ACTION_ALIASES.get(action_text, "close")
        # Explicit status words such as {"status": "revoked"} must win over a
        # generic default action but an explicit action=close is respected when
        # status is not a revocation word.
        status_text = str(raw.get("status") or "").strip().lower()
        if status_text in ("revoked", "cancelled", "canceled", "withdrawn", "撤销", "取消", "解封"):
            action = "revoke"

        repair_id = _first_present(raw, ("repair_id", "repair_no", "work_order_id", "maintenance_id", "window_id"))
        received = _first_present(raw, ("received_utc", "received_at", "delivered_utc", "sent_utc", "created_utc"))
        received_utc = parse_utc_seconds(received, f"{nid}.received") if received is not None else None

        return cls(
            notification_id=str(nid).strip(),
            revision=revision,
            sheet_id=str(sheet_id).strip(),
            start_utc=start_utc,
            end_utc=end_utc,
            action=action,
            repair_id=str(repair_id).strip() if repair_id is not None else None,
            received_utc=received_utc,
            raw=dict(raw),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "notification_id": self.notification_id,
            "revision": self.revision,
            "sheet_id": self.sheet_id,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "action": self.action,
            "repair_id": self.lineage_id,
            "received_utc": self.received_utc,
        }


@dataclass(frozen=True)
class RepairClosure:
    """An effective closed-sheet window in the current repair state."""

    repair_id: str
    sheet_id: str
    start_utc: int
    end_utc: int
    revision: int
    notification_id: str
    state: str = "active"  # active | revoked

    def to_dict(self) -> dict[str, Any]:
        return {
            "repair_id": self.repair_id,
            "sheet_id": self.sheet_id,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "revision": self.revision,
            "notification_id": self.notification_id,
            "state": self.state,
        }


@dataclass(frozen=True)
class ScheduleMatch:
    """One fixture in the old (already published) schedule."""

    match_id: str
    sheet_id: str
    start_utc: int
    end_utc: int
    alternatives: tuple[str, ...] = ()
    locked: bool | None = None
    team_label: str | None = None
    tier: str | None = None
    priority: int = 0

    def __post_init__(self) -> None:
        if not self.match_id or not str(self.match_id).strip():
            raise EmergencyRescheduleError("Schedule match requires match_id")
        if not self.sheet_id or not str(self.sheet_id).strip():
            raise EmergencyRescheduleError(f"Match {self.match_id} requires old sheet_id")
        if self.end_utc <= self.start_utc:
            raise EmergencyRescheduleError(
                f"Match {self.match_id} invalid interval [{self.start_utc}, {self.end_utc})"
            )

    @classmethod
    def from_raw(cls, raw: dict[str, Any], index: int = 0) -> "ScheduleMatch":
        if not isinstance(raw, dict):
            raise EmergencyRescheduleError(f"Schedule match must be an object, got {type(raw)!r}")
        match_id = _first_present(
            raw, ("match_id", "game_id", "booking_id", "schedule_id", "fixture_id", "match_no", "id")
        )
        if match_id is None:
            raise EmergencyRescheduleError(f"Schedule match at index {index} requires match_id")
        sheet_id = _first_present(
            raw,
            ("sheet_id", "old_sheet_id", "assigned_sheet_id", "current_sheet_id", "sheet", "lane_id", "sheetId"),
        )
        if sheet_id is None:
            raise EmergencyRescheduleError(f"Match {match_id} requires old sheet_id")
        start_val = _first_present(
            raw, ("start_utc", "start", "kickoff_utc", "kickoff_at", "game_start_utc", "game_start", "start_time")
        )
        end_val = _first_present(
            raw, ("end_utc", "end", "game_end_utc", "game_end", "end_time")
        )
        if start_val is None or end_val is None:
            raise EmergencyRescheduleError(f"Match {match_id} requires start/end timestamps")

        locked_raw = _first_present(
            raw,
            ("locked", "checkin_locked", "checkin_confirmed", "teams_checked_in", "checked_in",
             "gathered", "team_gathered", "teams_gathered", "checkin_done"),
        )
        locked: bool | None = None
        if locked_raw is not None:
            if isinstance(locked_raw, str):
                locked = locked_raw.strip().lower() in ("true", "1", "yes", "y", "是", "已集合", "已检录")
            else:
                locked = bool(locked_raw)

        team = _first_present(raw, ("team_label", "team", "team_name", "teams", "label", "match_label"))
        tier = _first_present(raw, ("tier", "team_tier", "level"))
        priority_raw = _first_present(raw, ("priority", "match_priority", "importance"))

        return cls(
            match_id=str(match_id).strip(),
            sheet_id=str(sheet_id).strip(),
            start_utc=parse_utc_seconds(start_val, f"{match_id}.start"),
            end_utc=parse_utc_seconds(end_val, f"{match_id}.end"),
            alternatives=normalize_alternative_list(
                _first_present(
                    raw,
                    ("alternative_sheets", "alternatives", "alt_sheets", "candidate_sheets",
                     "sheet_alternatives", "backup_sheets", "preferred_sheets", "alt_sheet_order"),
                )
            ),
            locked=locked,
            team_label=str(team) if team is not None else None,
            tier=str(tier) if tier is not None else None,
            priority=int(priority_raw) if priority_raw is not None else 0,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "sheet_id": self.sheet_id,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "alternatives": list(self.alternatives),
            "locked": self.locked,
            "team_label": self.team_label,
            "tier": self.tier,
            "priority": self.priority,
        }

    def lead_seconds(self, now_utc: int) -> int:
        return self.start_utc - now_utc

    def is_checkin_locked(self, now_utc: int, lock_lead_seconds: int) -> bool:
        """Whether the teams have effectively committed to the old lane.

        An explicit lock flag wins.  Otherwise fixtures kicking off within
        ``lock_lead_seconds`` (or already started) are treated as locked so a
        reshuffle never delays check-in for an imminent game.
        """
        if self.locked is True:
            return True
        lead = self.lead_seconds(now_utc)
        if lead <= 0:
            return True
        if self.locked is False:
            return False
        return lead <= lock_lead_seconds


@dataclass(frozen=True)
class ReschedulePolicy:
    """Tunable disruption weights for the donor-selection decision."""

    now_utc: int | None = None
    lock_lead_seconds: int = 1800
    time_horizon_seconds: int = 14_400
    move_fixed_cost: float = 10.0
    time_cost_weight: float = 100.0
    rank_cost_weight: float = 10.0
    victim_rank_weight: float = 100.0
    allow_locked_donor_move: bool = False

    def __post_init__(self) -> None:
        if self.lock_lead_seconds < 0:
            raise EmergencyRescheduleError("lock_lead_seconds must be non-negative")
        if self.time_horizon_seconds <= self.lock_lead_seconds:
            raise EmergencyRescheduleError("time_horizon_seconds must exceed lock_lead_seconds")
        if self.move_fixed_cost < 0 or self.time_cost_weight < 0 or self.rank_cost_weight < 0:
            raise EmergencyRescheduleError("cost weights must be non-negative")

    @classmethod
    def from_raw(cls, raw: dict[str, Any] | None, now_utc: int | None = None) -> "ReschedulePolicy":
        raw = raw or {}
        if not isinstance(raw, dict):
            raise EmergencyRescheduleError("policy must be an object")

        def pick(*keys: str) -> Any:
            return _first_present(raw, keys)

        def int_seconds(*second_keys: str, minute_keys: tuple[str, ...] = (), default: int) -> int:
            value = pick(*second_keys)
            if value is not None:
                return int(value)
            for key in minute_keys:
                if raw.get(key) is not None:
                    return int(round(float(raw[key]) * 60.0))
            return default

        now_val = pick("now_utc", "now", "decision_utc", "as_of_utc", "current_utc")
        resolved_now = now_utc
        if now_val is not None:
            resolved_now = parse_utc_seconds(now_val, "policy.now_utc")

        return cls(
            now_utc=resolved_now,
            lock_lead_seconds=int_seconds(
                "lock_lead_seconds", "checkin_lock_seconds",
                minute_keys=("lock_lead_minutes", "checkin_lock_minutes", "lock_minutes"),
                default=1800,
            ),
            time_horizon_seconds=int_seconds(
                "time_horizon_seconds", "move_time_horizon_seconds",
                minute_keys=("time_horizon_minutes",),
                default=14_400,
            ),
            move_fixed_cost=float(pick("move_fixed_cost", "fixed_move_cost") or 10.0),
            time_cost_weight=float(pick("time_cost_weight", "kickoff_time_weight") or 100.0),
            rank_cost_weight=float(pick("rank_cost_weight", "alternative_rank_weight") or 10.0),
            victim_rank_weight=float(pick("victim_rank_weight", "alt_rank_weight") or 100.0),
            allow_locked_donor_move=bool(pick("allow_locked_donor_move", "move_locked_matches") or False),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "now_utc": self.now_utc,
            "lock_lead_seconds": self.lock_lead_seconds,
            "time_horizon_seconds": self.time_horizon_seconds,
            "move_fixed_cost": self.move_fixed_cost,
            "time_cost_weight": self.time_cost_weight,
            "rank_cost_weight": self.rank_cost_weight,
            "victim_rank_weight": self.victim_rank_weight,
            "allow_locked_donor_move": self.allow_locked_donor_move,
        }


@dataclass(frozen=True)
class ScheduleEntry:
    """One row of the official post-repair available schedule."""

    match_id: str
    sheet_id: str
    start_utc: int
    end_utc: int
    old_sheet_id: str
    moved: bool
    move_kind: str | None
    alt_rank: int
    candidate_source: str
    locked: bool
    team_label: str | None = None
    priority: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "sheet_id": self.sheet_id,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "old_sheet_id": self.old_sheet_id,
            "moved": self.moved,
            "move_kind": self.move_kind,
            "alt_rank": self.alt_rank,
            "candidate_source": self.candidate_source,
            "locked": self.locked,
            "team_label": self.team_label,
            "priority": self.priority,
        }


@dataclass(frozen=True)
class LaneMove:
    """A single lane adjustment between the old and the formal schedule."""

    match_id: str
    from_sheet_id: str
    to_sheet_id: str
    move_kind: str
    reason_code: str
    alt_rank: int
    candidate_source: str
    kickoff_lead_seconds: int
    locked_at_decision: bool
    time_disruption: float
    rank_disruption: float
    move_cost: float
    frees_sheet_for_match: str | None = None
    conflicting_repair_id: str | None = None
    team_label: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "team_label": self.team_label,
            "from_sheet_id": self.from_sheet_id,
            "to_sheet_id": self.to_sheet_id,
            "move_kind": self.move_kind,
            "reason_code": self.reason_code,
            "alt_rank": self.alt_rank,
            "candidate_source": self.candidate_source,
            "kickoff_lead_seconds": self.kickoff_lead_seconds,
            "locked_at_decision": self.locked_at_decision,
            "time_disruption": round(self.time_disruption, 6),
            "rank_disruption": round(self.rank_disruption, 6),
            "move_cost": round(self.move_cost, 6),
            "frees_sheet_for_match": self.frees_sheet_for_match,
            "conflicting_repair_id": self.conflicting_repair_id,
        }


@dataclass(frozen=True)
class UnscheduledMatch:
    match_id: str
    old_sheet_id: str
    start_utc: int
    end_utc: int
    reason_code: str
    detail: str
    team_label: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "team_label": self.team_label,
            "old_sheet_id": self.old_sheet_id,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ScheduleConflict:
    kind: str
    sheet_id: str
    match_id: str | None
    other_match_id: str | None
    start_utc: int
    end_utc: int
    closure_repair_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "sheet_id": self.sheet_id,
            "match_id": self.match_id,
            "other_match_id": self.other_match_id,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "closure_repair_id": self.closure_repair_id,
        }


@dataclass(frozen=True)
class ScheduleValidationReport:
    valid: bool
    conflicts: tuple[ScheduleConflict, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "conflicts": [c.to_dict() for c in self.conflicts]}


@dataclass(frozen=True)
class ReschedulePlan:
    plan_digest: str
    now_utc: int
    closure_epoch: int
    policy: ReschedulePolicy
    active_closures: tuple[RepairClosure, ...]
    entries: tuple[ScheduleEntry, ...]
    moves: tuple[LaneMove, ...]
    unscheduled: tuple[UnscheduledMatch, ...]
    validation: ScheduleValidationReport
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def preserved_count(self) -> int:
        return len(self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_digest": self.plan_digest,
            "now_utc": self.now_utc,
            "closure_epoch": self.closure_epoch,
            "policy": self.policy.to_dict(),
            "status": "ok" if not self.unscheduled and self.validation.valid else "partial" if self.validation.valid else "invalid",
            "active_closures": [c.to_dict() for c in self.active_closures],
            "formal_schedule": [e.to_dict() for e in self.entries],
            "adjustments": [m.to_dict() for m in self.moves],
            "unscheduled": [u.to_dict() for u in self.unscheduled],
            "validation": self.validation.to_dict(),
            "metrics": self.metrics,
        }


@dataclass(frozen=True)
class AdjustmentBatch:
    """The ledger-facing record of one notification-driven adjustment."""

    adjustment_id: str
    notification_id: str
    revision: int
    plan_digest: str
    moves: tuple[LaneMove, ...]
    preserved: int
    unscheduled_count: int
    ledger_seq: int | None = None
    ledger_entry_hash: str | None = None
    created_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "adjustment_id": self.adjustment_id,
            "notification_id": self.notification_id,
            "revision": self.revision,
            "plan_digest": self.plan_digest,
            "moves": [m.to_dict() for m in self.moves],
            "moves_count": len(self.moves),
            "preserved": self.preserved,
            "unscheduled_count": self.unscheduled_count,
            "ledger_seq": self.ledger_seq,
            "ledger_entry_hash": self.ledger_entry_hash,
            "created_utc": self.created_utc,
        }


@dataclass(frozen=True)
class NotificationReceipt:
    notification_id: str
    revision: int
    action: str
    status: str
    duplicate: bool
    stale: bool
    adjustment_id: str | None = None
    closure_epoch: int = 0
    moves_count: int = 0
    preserved: int = 0
    unscheduled_count: int = 0
    ledger_seq: int | None = None
    ledger_entry_hash: str | None = None
    reason: str | None = None
    created_utc: str | None = None
    plan: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "notification_id": self.notification_id,
            "revision": self.revision,
            "action": self.action,
            "status": self.status,
            "duplicate": self.duplicate,
            "stale": self.stale,
            "adjustment_id": self.adjustment_id,
            "closure_epoch": self.closure_epoch,
            "moves_count": self.moves_count,
            "preserved": self.preserved,
            "unscheduled_count": self.unscheduled_count,
            "ledger_seq": self.ledger_seq,
            "ledger_entry_hash": self.ledger_entry_hash,
            "reason": self.reason,
            "created_utc": self.created_utc,
            "plan": self.plan,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "NotificationReceipt":
        return cls(
            notification_id=str(raw["notification_id"]),
            revision=int(raw.get("revision", 0)),
            action=str(raw.get("action", "close")),
            status=str(raw.get("status", "applied")),
            duplicate=bool(raw.get("duplicate", False)),
            stale=bool(raw.get("stale", False)),
            adjustment_id=raw.get("adjustment_id"),
            closure_epoch=int(raw.get("closure_epoch", 0) or 0),
            moves_count=int(raw.get("moves_count", 0) or 0),
            preserved=int(raw.get("preserved", 0) or 0),
            unscheduled_count=int(raw.get("unscheduled_count", 0) or 0),
            ledger_seq=raw.get("ledger_seq"),
            ledger_entry_hash=raw.get("ledger_entry_hash"),
            reason=raw.get("reason"),
            created_utc=raw.get("created_utc"),
            plan=raw.get("plan"),
        )
