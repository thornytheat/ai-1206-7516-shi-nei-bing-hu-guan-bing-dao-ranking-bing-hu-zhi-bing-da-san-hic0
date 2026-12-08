"""Pure deterministic planning for emergency repair rescheduling.

The planner never touches persistence.  It takes the old fixtures, the
currently *effective* (post revision-guard) closures and a policy, and returns
a legal formal schedule plus the lane moves that explain every change.

Decision model
---------------
1. A fixture whose old lane interval intersects an active closure is a
   *victim* and must leave that lane.
2. Imminent/checked-in fixtures are check-in locked and are never selected as
   donor moves unless the policy explicitly relaxes that.
3. Victims first try their ordered alternative lanes directly.  When every
   ranked alternative is occupied, the planner searches one-donor (or
   multi-donor) reshuffle chains: the incumbent unaffected fixture on the
   victim's candidate lane is moved to its own best feasible alternative,
   freeing the lane.
4. Chain choice combines the victim's alternative rank with the donor's
   kickoff proximity (earlier kickoff => costlier) and the donor target's
   alternative rank (better rank => cheaper).  All tie-breaks are explicit and
   deterministic so identical inputs always yield identical schedules.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .contracts import (
    RepairClosure,
    RepairNotice,
    ReschedulePlan,
    ReschedulePolicy,
    ScheduleConflict,
    ScheduleEntry,
    ScheduleMatch,
    ScheduleValidationReport,
    LaneMove,
    UnscheduledMatch,
    intervals_overlap,
)

REASON_VICTIM_RELOCATION = "REPAIR_CLOSURE_RELOCATION"
REASON_DONOR_SHIFT = "DONOR_REALLOCATION_TO_FREE_LANE"
REASON_NO_FEASIBLE = "NO_FEASIBLE_SHEET"
REASON_LOCKED_CLOSED = "LOCKED_MATCH_ON_CLOSED_SHEET"

KIND_VICTIM = "VICTIM_RELOCATION"
KIND_DONOR = "DONOR_SHIFT"

SOURCE_MATCH_ALTERNATIVES = "match_alternatives"
SOURCE_GLOBAL_ORDER = "global_sheet_order"
SOURCE_OLD_ONLY = "old_sheet_only"


@dataclass(frozen=True)
class NoticeTransition:
    """Result of applying one notice to the in-memory closure state."""

    status: str  # applied | ignored_stale | duplicate
    reason: str | None
    closure: RepairClosure | None


def apply_notice_to_state(
    states: dict[str, RepairClosure],
    notice: RepairNotice,
) -> NoticeTransition:
    """Fold one notice into ``repair_id -> current closure state``.

    Monotonic revision guard: a close/revoke carrying a revision not newer than
    the state already recorded for its repair lineage is a late stale record
    and never mutates the state.  A revocation is stored as a ``revoked``
    tombstone so a later-delivered old close cannot re-close the lane.
    """
    lineage = notice.lineage_id
    current = states.get(lineage)

    if notice.action == "revoke":
        if current is not None and current.revision >= notice.revision:
            return NoticeTransition(
                status="ignored_stale",
                reason=(
                    f"Revoke notice {notice.notification_id} revision {notice.revision} is not newer "
                    f"than state revision {current.revision} for {lineage}"
                ),
                closure=current,
            )
        revoked = RepairClosure(
            repair_id=lineage,
            sheet_id=notice.sheet_id,
            start_utc=notice.start_utc if notice.start_utc is not None else (current.start_utc if current else 0),
            end_utc=notice.end_utc if notice.end_utc is not None else (current.end_utc if current else 0),
            revision=notice.revision,
            notification_id=notice.notification_id,
            state="revoked",
        )
        states[lineage] = revoked
        # A sheet-wide revocation (no window / no explicit repair id) also
        # tombstones every active closure currently on that sheet.
        if notice.repair_id is None and notice.start_utc is None:
            for rid, closure in list(states.items()):
                if closure.sheet_id == notice.sheet_id and closure.state == "active":
                    states[rid] = RepairClosure(
                        repair_id=rid,
                        sheet_id=closure.sheet_id,
                        start_utc=closure.start_utc,
                        end_utc=closure.end_utc,
                        revision=max(closure.revision, notice.revision),
                        notification_id=notice.notification_id,
                        state="revoked",
                    )
        return NoticeTransition(status="applied", reason=None, closure=revoked)

    # close / repair
    if current is not None and current.revision >= notice.revision:
        return NoticeTransition(
            status="ignored_stale",
            reason=(
                f"Late close record {notice.notification_id} revision {notice.revision} is older than "
                f"state revision {current.revision} for {lineage} (state={current.state})"
            ),
            closure=current,
        )
    closure = RepairClosure(
        repair_id=lineage,
        sheet_id=notice.sheet_id,
        start_utc=notice.start_utc or 0,
        end_utc=notice.end_utc or 0,
        revision=notice.revision,
        notification_id=notice.notification_id,
        state="active",
    )
    states[lineage] = closure
    return NoticeTransition(status="applied", reason=None, closure=closure)


def fold_notices(notices: Sequence[RepairNotice]) -> tuple[tuple[RepairClosure, ...], list[dict[str, Any]]]:
    """Fold notices in delivery order; return active closures and per-notice decisions."""
    states: dict[str, RepairClosure] = {}
    decisions: list[dict[str, Any]] = []
    for index, notice in enumerate(notices):
        transition = apply_notice_to_state(states, notice)
        decisions.append(
            {
                "index": index,
                "notification_id": notice.notification_id,
                "revision": notice.revision,
                "action": notice.action,
                "status": transition.status,
                "reason": transition.reason,
                "repair_id": notice.lineage_id,
            }
        )
    active = tuple(c for c in states.values() if c.state == "active")
    return active, decisions


def validate_schedule(
    assignments: Sequence[ScheduleEntry | Mapping[str, Any] | Any],
    closures: Sequence[RepairClosure],
) -> ScheduleValidationReport:
    """Hard validation: no overlap with an active closure and no double booking."""
    conflicts: list[ScheduleConflict] = []

    def field(row: Any, name: str) -> Any:
        if isinstance(row, Mapping):
            return row.get(name)
        return getattr(row, name, None)

    rows = list(assignments)
    for row in rows:
        sheet_id = str(field(row, "sheet_id"))
        start = int(field(row, "start_utc"))
        end = int(field(row, "end_utc"))
        match_id = field(row, "match_id")
        for closure in closures:
            if closure.state != "active" or closure.sheet_id != sheet_id:
                continue
            if intervals_overlap(start, end, closure.start_utc, closure.end_utc):
                conflicts.append(
                    ScheduleConflict(
                        kind="CLOSURE_OVERLAP",
                        sheet_id=sheet_id,
                        match_id=str(match_id) if match_id is not None else None,
                        other_match_id=None,
                        start_utc=max(start, closure.start_utc),
                        end_utc=min(end, closure.end_utc),
                        closure_repair_id=closure.repair_id,
                    )
                )

    by_sheet: dict[str, list[Any]] = {}
    for row in rows:
        by_sheet.setdefault(str(field(row, "sheet_id")), []).append(row)
    for sheet_id, sheet_rows in by_sheet.items():
        ordered = sorted(sheet_rows, key=lambda r: (int(field(r, "start_utc")), int(field(r, "end_utc")), str(field(r, "match_id") or "")))
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                ra, rb = ordered[i], ordered[j]
                if intervals_overlap(
                    int(field(ra, "start_utc")), int(field(ra, "end_utc")),
                    int(field(rb, "start_utc")), int(field(rb, "end_utc")),
                ):
                    conflicts.append(
                        ScheduleConflict(
                            kind="DOUBLE_BOOKING",
                            sheet_id=sheet_id,
                            match_id=str(field(ra, "match_id")),
                            other_match_id=str(field(rb, "match_id")),
                            start_utc=max(int(field(ra, "start_utc")), int(field(rb, "start_utc"))),
                            end_utc=min(int(field(ra, "end_utc")), int(field(rb, "end_utc"))),
                        )
                    )
    return ScheduleValidationReport(valid=not conflicts, conflicts=tuple(conflicts))


class EmergencySchedulePlanner:
    """Deterministic greedy reshuffle planner."""

    def __init__(self, policy: ReschedulePolicy | None = None) -> None:
        self.policy = policy or ReschedulePolicy()

    def plan(
        self,
        matches: Sequence[ScheduleMatch],
        closures: Sequence[RepairClosure],
        *,
        now_utc: int | None = None,
        global_sheet_order: Sequence[str] | None = None,
        closure_epoch: int = 0,
    ) -> ReschedulePlan:
        policy = self.policy
        now = int(now_utc if now_utc is not None else (policy.now_utc if policy.now_utc is not None else int(time.time())))
        active_closures = tuple(c for c in closures if c.state == "active")
        global_order = tuple(str(s) for s in (global_sheet_order or ()))

        if not matches:
            validation = validate_schedule([], active_closures)
            digest = self._digest(now, policy, [], active_closures, global_order, [])
            return ReschedulePlan(
                plan_digest=digest, now_utc=now, closure_epoch=closure_epoch, policy=policy,
                active_closures=active_closures, entries=(), moves=(), unscheduled=(),
                validation=validation, metrics=self._metrics(0, 0, 0, 0, 0, 0, 0.0),
            )

        by_id = {m.match_id: m for m in matches}
        locked_map = {
            m.match_id: m.is_checkin_locked(now, policy.lock_lead_seconds) for m in matches
        }
        candidate_cache: dict[str, tuple[tuple[str, ...], str]] = {}

        def candidates_for(match: ScheduleMatch) -> tuple[tuple[str, ...], str]:
            cached = candidate_cache.get(match.match_id)
            if cached is not None:
                return cached
            if match.alternatives:
                result = (match.alternatives, SOURCE_MATCH_ALTERNATIVES)
            elif global_order:
                result = (global_order, SOURCE_GLOBAL_ORDER)
            else:
                result = ((match.sheet_id,), SOURCE_OLD_ONLY)
            candidate_cache[match.match_id] = result
            return result

        def blocking_closure(sheet_id: str, start: int, end: int) -> RepairClosure | None:
            hits = [
                c for c in active_closures
                if c.sheet_id == sheet_id and intervals_overlap(start, end, c.start_utc, c.end_utc)
            ]
            if not hits:
                return None
            return sorted(hits, key=lambda c: (c.start_utc, c.end_utc, c.repair_id))[0]

        def sheet_feasible(
            sheet_id: str,
            match: ScheduleMatch,
            assignment: Mapping[str, str],
            *,
            exclude_match_id: str | None = None,
        ) -> bool:
            if blocking_closure(sheet_id, match.start_utc, match.end_utc) is not None:
                return False
            for other_id, other_sheet in assignment.items():
                if other_id == exclude_match_id or other_id == match.match_id:
                    continue
                if other_sheet != sheet_id:
                    continue
                other = by_id.get(other_id)
                if other is None:
                    continue
                if intervals_overlap(match.start_utc, match.end_utc, other.start_utc, other.end_utc):
                    return False
            return True

        # Classify victims against their OLD lanes.
        victim_ids: set[str] = set()
        victim_closure: dict[str, RepairClosure] = {}
        for match in matches:
            blocker = blocking_closure(match.sheet_id, match.start_utc, match.end_utc)
            if blocker is not None:
                victim_ids.add(match.match_id)
                victim_closure[match.match_id] = blocker

        # Working assignment starts from every healthy fixture on its old lane.
        working: dict[str, str] = {}
        for match in matches:
            if match.match_id not in victim_ids:
                working[match.match_id] = match.sheet_id

        # Move specs collected during the greedy pass: match_id -> spec dict.
        move_specs: dict[str, dict[str, Any]] = {}
        unscheduled: list[UnscheduledMatch] = []
        shifted_donors: set[str] = set()

        victims = sorted(
            (by_id[mid] for mid in victim_ids),
            key=lambda m: (m.start_utc, -m.priority, m.match_id),
        )

        for victim in victims:
            v_cands, v_source = candidates_for(victim)
            placed_sheet: str | None = None
            placed_rank = -1
            chain: list[dict[str, Any]] = []

            # Phase A: direct insertion into the ranked alternatives.
            for rank, sheet_id in enumerate(v_cands):
                if sheet_id == victim.sheet_id and victim.match_id in victim_ids:
                    # Old lane is known-closed for this victim; the closure
                    # check below rejects it anyway, but skip the redundant case.
                    pass
                if sheet_feasible(sheet_id, victim, working):
                    placed_sheet = sheet_id
                    placed_rank = rank
                    break

            # Phase B: search donor-reshuffle chains.
            if placed_sheet is None:
                best_key: tuple[Any, ...] | None = None
                best_chain: list[dict[str, Any]] | None = None
                best_sheet_rank = -1
                for v_rank, candidate_sheet in enumerate(v_cands):
                    if blocking_closure(candidate_sheet, victim.start_utc, victim.end_utc) is not None:
                        continue
                    # Current old-lane incumbents overlapping the victim slot.
                    blockers = [
                        by_id[mid]
                        for mid, sheet in working.items()
                        if sheet == candidate_sheet
                        and mid in by_id
                        and by_id[mid].sheet_id == candidate_sheet
                        and intervals_overlap(
                            victim.start_utc, victim.end_utc,
                            by_id[mid].start_utc, by_id[mid].end_utc,
                        )
                    ]
                    if not blockers:
                        # No incumbent to evict; direct feasibility should have
                        # caught this, but keep the defensive path.
                        if sheet_feasible(candidate_sheet, victim, working):
                            best_key = (0.0, v_rank, ())
                            best_chain = []
                            best_sheet_rank = v_rank
                            placed_sheet = candidate_sheet
                            break
                        continue

                    chain_options: list[dict[str, Any]] = []
                    chain_cost = 0.0
                    chain_ok = True
                    for donor in sorted(blockers, key=lambda m: (m.start_utc, m.match_id)):
                        if donor.match_id in shifted_donors:
                            chain_ok = False
                            break
                        if locked_map[donor.match_id] and not policy.allow_locked_donor_move:
                            chain_ok = False
                            break
                        d_cands, d_source = candidates_for(donor)
                        best_target: dict[str, Any] | None = None
                        for d_rank, target in enumerate(d_cands):
                            if target == candidate_sheet:
                                continue
                            trial_assignment = dict(working)
                            trial_assignment[donor.match_id] = target
                            if sheet_feasible(
                                target, donor, trial_assignment,
                                exclude_match_id=donor.match_id,
                            ):
                                td, rd, cost = self._move_cost(donor, d_rank, len(d_cands), now)
                                option = {
                                    "donor": donor,
                                    "from_sheet": candidate_sheet,
                                    "to_sheet": target,
                                    "rank": d_rank,
                                    "source": d_source,
                                    "time_disruption": td,
                                    "rank_disruption": rd,
                                    "cost": cost,
                                }
                                if best_target is None or (cost, d_rank, target) < (
                                    best_target["cost"], best_target["rank"], best_target["to_sheet"]
                                ):
                                    best_target = option
                        if best_target is None:
                            chain_ok = False
                            break
                        chain_options.append(best_target)
                        chain_cost += best_target["cost"]
                    if not chain_ok:
                        continue
                    total_cost = policy.victim_rank_weight * v_rank + chain_cost
                    key = (
                        total_cost,
                        v_rank,
                        tuple(sorted(opt["donor"].match_id for opt in chain_options)),
                        candidate_sheet,
                    )
                    if best_key is None or key < best_key:
                        best_key = key
                        best_chain = chain_options
                        best_sheet_rank = v_rank

                if best_chain is not None and placed_sheet is None:
                    # Apply the winning donor shifts.
                    for opt in best_chain:
                        donor: ScheduleMatch = opt["donor"]
                        working[donor.match_id] = opt["to_sheet"]
                        shifted_donors.add(donor.match_id)
                        move_specs[donor.match_id] = {
                            "to_sheet": opt["to_sheet"],
                            "rank": opt["rank"],
                            "source": opt["source"],
                            "time_disruption": opt["time_disruption"],
                            "rank_disruption": opt["rank_disruption"],
                            "cost": opt["cost"],
                            "kind": KIND_DONOR,
                            "reason": REASON_DONOR_SHIFT,
                            "frees_for": victim.match_id,
                            "closure_id": None,
                        }
                    placed_sheet = next(
                        (s for rank, s in enumerate(v_cands) if rank == best_sheet_rank),
                        None,
                    )
                    placed_rank = best_sheet_rank
                    chain = best_chain

            if placed_sheet is None:
                locked_victim = locked_map[victim.match_id]
                reason = REASON_LOCKED_CLOSED if locked_victim else REASON_NO_FEASIBLE
                detail = (
                    f"Match {victim.match_id} cannot be placed on any ranked alternative "
                    f"{list(v_cands)} without moving a check-in-locked fixture or encountering "
                    f"another closure/booking"
                )
                unscheduled.append(
                    UnscheduledMatch(
                        match_id=victim.match_id,
                        old_sheet_id=victim.sheet_id,
                        start_utc=victim.start_utc,
                        end_utc=victim.end_utc,
                        reason_code=reason,
                        detail=detail,
                        team_label=victim.team_label,
                    )
                )
                continue

            working[victim.match_id] = placed_sheet
            move_specs[victim.match_id] = {
                "to_sheet": placed_sheet,
                "rank": placed_rank,
                "source": v_source,
                "time_disruption": 0.0,
                "rank_disruption": self._rank_disruption(placed_rank, len(v_cands)),
                "cost": 0.0,
                "kind": KIND_VICTIM,
                "reason": REASON_VICTIM_RELOCATION,
                "frees_for": None,
                "closure_id": victim_closure[victim.match_id].repair_id,
            }

        # Build the formal schedule rows and move records (diff vs old slate).
        entries: list[ScheduleEntry] = []
        moves: list[LaneMove] = []
        for match in matches:
            final_sheet = working.get(match.match_id)
            if final_sheet is None:
                continue  # unscheduled victim
            spec = move_specs.get(match.match_id)
            moved = final_sheet != match.sheet_id
            if moved and spec is not None:
                lead = match.lead_seconds(now)
                moves.append(
                    LaneMove(
                        match_id=match.match_id,
                        from_sheet_id=match.sheet_id,
                        to_sheet_id=final_sheet,
                        move_kind=spec["kind"],
                        reason_code=spec["reason"],
                        alt_rank=int(spec["rank"]),
                        candidate_source=spec["source"],
                        kickoff_lead_seconds=lead,
                        locked_at_decision=locked_map[match.match_id],
                        time_disruption=float(spec["time_disruption"]),
                        rank_disruption=float(spec["rank_disruption"]),
                        move_cost=float(spec["cost"]),
                        frees_sheet_for_match=spec.get("frees_for"),
                        conflicting_repair_id=spec.get("closure_id"),
                        team_label=match.team_label,
                    )
                )
                alt_rank = int(spec["rank"])
                source = spec["source"]
                kind = spec["kind"]
            else:
                alt_rank = -1
                source = SOURCE_OLD_ONLY
                kind = None
            entries.append(
                ScheduleEntry(
                    match_id=match.match_id,
                    sheet_id=final_sheet,
                    start_utc=match.start_utc,
                    end_utc=match.end_utc,
                    old_sheet_id=match.sheet_id,
                    moved=moved,
                    move_kind=kind,
                    alt_rank=alt_rank,
                    candidate_source=source,
                    locked=locked_map[match.match_id],
                    team_label=match.team_label,
                    priority=match.priority,
                )
            )

        entries.sort(key=lambda e: (e.start_utc, e.end_utc, e.sheet_id, e.match_id))
        moves.sort(key=lambda m: (by_id[m.match_id].start_utc, m.match_id, m.from_sheet_id))

        validation = validate_schedule(entries, active_closures)
        victim_moves = sum(1 for m in moves if m.move_kind == KIND_VICTIM)
        donor_moves = sum(1 for m in moves if m.move_kind == KIND_DONOR)
        locked_moved = sum(1 for m in moves if m.locked_at_decision)
        total_cost = round(sum(m.move_cost for m in moves), 6)
        metrics = self._metrics(
            total_matches=len(matches),
            preserved=len(entries),
            unscheduled=len(unscheduled),
            moved=len(moves),
            victim_moves=victim_moves,
            donor_moves=donor_moves,
            locked_moved=locked_moved,
            total_move_cost=total_cost,
            active_closures=len(active_closures),
        )
        digest = self._digest(now, policy, matches, active_closures, global_order,
                               [(e.match_id, e.sheet_id) for e in entries])
        return ReschedulePlan(
            plan_digest=digest,
            now_utc=now,
            closure_epoch=closure_epoch,
            policy=policy,
            active_closures=active_closures,
            entries=tuple(entries),
            moves=tuple(moves),
            unscheduled=tuple(unscheduled),
            validation=validation,
            metrics=metrics,
        )

    # -- scoring -----------------------------------------------------------

    def _rank_disruption(self, rank: int, candidate_count: int) -> float:
        if rank < 0:
            return 0.0
        if candidate_count <= 1:
            return 0.0
        return max(0.0, min(1.0, rank / (candidate_count - 1)))

    def _time_disruption(self, match: ScheduleMatch, now_utc: int) -> float:
        policy = self.policy
        lead = match.lead_seconds(now_utc)
        if lead <= policy.lock_lead_seconds:
            return 1.0
        span = policy.time_horizon_seconds - policy.lock_lead_seconds
        return max(0.0, min(1.0, (policy.time_horizon_seconds - lead) / span))

    def _move_cost(
        self,
        donor: ScheduleMatch,
        target_rank: int,
        candidate_count: int,
        now_utc: int,
    ) -> tuple[float, float, float]:
        td = self._time_disruption(donor, now_utc)
        rd = self._rank_disruption(target_rank, candidate_count)
        cost = (
            self.policy.move_fixed_cost
            + self.policy.time_cost_weight * td
            + self.policy.rank_cost_weight * rd
        )
        return td, rd, round(cost, 6)

    @staticmethod
    def _metrics(
        total_matches: int,
        preserved: int,
        unscheduled: int,
        moved: int,
        victim_moves: int,
        donor_moves: int,
        locked_moved: int,
        total_move_cost: float,
        active_closures: int = 0,
    ) -> dict[str, Any]:
        return {
            "total_matches": total_matches,
            "preserved_matches": preserved,
            "unscheduled_matches": unscheduled,
            "moved_matches": moved,
            "victim_relocations": victim_moves,
            "donor_shifts": donor_moves,
            "locked_matches_moved": locked_moved,
            "total_move_cost": total_move_cost,
            "active_closures": active_closures,
        }

    @staticmethod
    def _digest(
        now_utc: int,
        policy: ReschedulePolicy,
        matches: Sequence[ScheduleMatch],
        closures: Sequence[RepairClosure],
        global_order: Sequence[str],
        assignment_rows: Sequence[tuple[str, str]],
    ) -> str:
        # Canonicalize list order so semantically identical inputs (e.g. a
        # shuffled old-schedule array) replay to the same plan digest.
        canonical_matches = sorted(matches, key=lambda m: m.match_id)
        canonical_closures = sorted(closures, key=lambda c: (c.repair_id, c.notification_id))
        payload = {
            "now_utc": now_utc,
            "policy": policy.to_dict(),
            "global_order": list(global_order),
            "matches": [m.to_dict() for m in canonical_matches],
            "closures": [c.to_dict() for c in canonical_closures],
            "assignment": sorted(assignment_rows),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def plan_emergency_schedule(
    matches: Sequence[ScheduleMatch],
    closures: Sequence[RepairClosure] | None = None,
    policy: ReschedulePolicy | None = None,
    *,
    now_utc: int | None = None,
    global_sheet_order: Sequence[str] | None = None,
    closure_epoch: int = 0,
) -> ReschedulePlan:
    """Convenience functional entry point for the deterministic planner."""
    return EmergencySchedulePlanner(policy).plan(
        matches,
        closures or (),
        now_utc=now_utc,
        global_sheet_order=global_sheet_order,
        closure_epoch=closure_epoch,
    )


# Functional aliases for alternate call-site vocabulary.
reschedule_after_repair = plan_emergency_schedule
rerank_emergency_schedule = plan_emergency_schedule
build_available_schedule = plan_emergency_schedule
plan_repair_reschedule = plan_emergency_schedule
emergency_reschedule_plan = plan_emergency_schedule
