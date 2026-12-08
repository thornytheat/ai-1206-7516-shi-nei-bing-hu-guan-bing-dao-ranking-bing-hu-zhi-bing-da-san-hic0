"""Compatibility ``contracts`` module re-exporting canonical contracts."""

from __future__ import annotations

from ..emergency_reschedule.contracts import *  # noqa: F401,F403
from ..emergency_reschedule.contracts import (  # noqa: F401
    EmergencyRescheduleError,
    ClosureConflictError,
    NotificationIdempotencyError,
    BaselineScheduleMissingError,
    RepairNotice,
    RepairClosure,
    ScheduleMatch,
    ReschedulePolicy,
    ScheduleEntry,
    LaneMove,
    UnscheduledMatch,
    ScheduleConflict,
    ScheduleValidationReport,
    ReschedulePlan,
    AdjustmentBatch,
    NotificationReceipt,
    parse_utc_seconds,
    intervals_overlap,
    normalize_alternative_list,
    normalize_sheet_order,
)
