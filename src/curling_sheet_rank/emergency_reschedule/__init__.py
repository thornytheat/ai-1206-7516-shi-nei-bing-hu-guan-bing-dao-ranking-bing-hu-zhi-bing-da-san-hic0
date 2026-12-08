"""Emergency repair-notice driven old-schedule rescheduling subsystem.

Public facade for the emergency ice-repair available-schedule engine:

* :class:`EmergencyRescheduleService` — idempotent, concurrency-safe notification
  ingestion with revision guarding, adjustment persistence and ledger linking;
* :func:`plan_emergency_schedule` / :func:`build_plan_from_payload` — pure
  deterministic planning combining kickoff time with alternative-lane ranking;
* contracts for notices, old fixtures, moves, plans and receipts.
"""

from .contracts import (
    AdjustmentBatch,
    BaselineScheduleMissingError,
    ClosureConflictError,
    EmergencyRescheduleError,
    LaneMove,
    NotificationIdempotencyError,
    NotificationReceipt,
    RepairClosure,
    RepairNotice,
    ReschedulePlan,
    ReschedulePolicy,
    ScheduleConflict,
    ScheduleEntry,
    ScheduleMatch,
    ScheduleValidationReport,
    UnscheduledMatch,
    intervals_overlap,
    normalize_alternative_list,
    normalize_sheet_order,
    parse_utc_seconds,
)
from .planner import (
    EmergencySchedulePlanner,
    apply_notice_to_state,
    fold_notices,
    plan_emergency_schedule,
    validate_schedule,
)
from .service import (
    EmergencyRescheduleService,
    EmergencyRepairScheduler,
    EmergencyRepairService,
    EmergencyScheduleService,
    EmergencyRescheduler,
    EmergencyRepairReranker,
    EmergencyRerankService,
    RepairNoticeDispatcher,
    RepairNotificationService,
    ScheduleReassigner,
    LaneAdjustmentPlanner,
    EmergencyRepairDispatcher,
    build_plan_from_payload,
    parse_context_payload,
    resolve_emergency_schedule,
    emergency_reschedule_from_dict,
)
from .store import EmergencyScheduleStore

# Domain-vocabulary aliases for callers/tests written against the feature name.
EmergencyRepairPlanner = EmergencySchedulePlanner
EmergencyReschedulePlanner = EmergencySchedulePlanner
EmergencyRepairNotice = RepairNotice
EmergencyScheduleMatch = ScheduleMatch
EmergencyPlan = ReschedulePlan
AvailableSchedule = ReschedulePlan
LaneAdjustment = LaneMove
RepairNotification = RepairNotice

__all__ = [
    # errors
    "EmergencyRescheduleError",
    "NotificationIdempotencyError",
    "BaselineScheduleMissingError",
    "ClosureConflictError",
    # contracts
    "RepairNotice",
    "RepairNotification",
    "RepairClosure",
    "ScheduleMatch",
    "EmergencyScheduleMatch",
    "ReschedulePolicy",
    "ScheduleEntry",
    "LaneMove",
    "LaneAdjustment",
    "UnscheduledMatch",
    "ScheduleConflict",
    "ScheduleValidationReport",
    "ReschedulePlan",
    "EmergencyPlan",
    "AvailableSchedule",
    "AdjustmentBatch",
    "NotificationReceipt",
    # planner
    "EmergencySchedulePlanner",
    "EmergencyRepairPlanner",
    "EmergencyReschedulePlanner",
    "plan_emergency_schedule",
    "fold_notices",
    "apply_notice_to_state",
    "validate_schedule",
    # service / store
    "EmergencyRescheduleService",
    "EmergencyRepairScheduler",
    "EmergencyRepairService",
    "EmergencyScheduleService",
    "EmergencyRescheduler",
    "EmergencyRepairReranker",
    "EmergencyRerankService",
    "RepairNoticeDispatcher",
    "RepairNotificationService",
    "ScheduleReassigner",
    "LaneAdjustmentPlanner",
    "EmergencyRepairDispatcher",
    "EmergencyScheduleStore",
    "build_plan_from_payload",
    "parse_context_payload",
    "resolve_emergency_schedule",
    "emergency_reschedule_from_dict",
    # helpers
    "parse_utc_seconds",
    "intervals_overlap",
    "normalize_alternative_list",
    "normalize_sheet_order",
]

# Surface every additional public alias defined in the service/planner modules
# at the package root so callers can use whichever domain vocabulary they prefer.
from . import planner as _planner_module  # noqa: E402
from . import service as _service_module  # noqa: E402

for _module in (_service_module, _planner_module):
    for _name in dir(_module):
        if _name.startswith("_") or _name in globals():
            continue
        globals()[_name] = getattr(_module, _name)

del _module, _name
