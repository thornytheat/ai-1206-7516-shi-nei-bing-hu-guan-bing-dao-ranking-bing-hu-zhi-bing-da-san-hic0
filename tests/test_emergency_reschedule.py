"""Tests for emergency repair-notice driven old-schedule rescheduling.

Covers the five product guarantees from the task brief:

* kickoff-time + alternative-lane-ranking driven move decisions and the
  check-in lock for imminent teams;
* hard exclusion of active closed windows in the formal schedule;
* revocation tombstones rejecting late stale close records;
* notification retry idempotency (threads included) with one adjustment;
* hash-chain ledger traceability of exactly which adjustment ran.
"""

from __future__ import annotations

import json
import tempfile
import threading
import concurrent.futures
import urllib.error
import urllib.request
from pathlib import Path
import unittest

from curling_sheet_rank.cli import dispatch_cli
from curling_sheet_rank.curling_rank_ledger import CurlingRankLedger
from curling_sheet_rank.emergency_reschedule import (
    ClosureConflictError,
    EmergencyRescheduleError,
    EmergencyRescheduleService,
    EmergencySchedulePlanner,
    RepairClosure,
    RepairNotice,
    ReschedulePolicy,
    ScheduleMatch,
    fold_notices,
    intervals_overlap,
    parse_utc_seconds,
    validate_schedule,
)
from curling_sheet_rank.pipeline import CurlingSheetOrchestrator
from curling_sheet_rank.rink_wal_store import RinkWalStore
from curling_sheet_rank.server import create_server

T_NOW = parse_utc_seconds("2026-12-08T09:00:00Z")
T_0930 = parse_utc_seconds("2026-12-08T09:30:00Z")
T_0955 = parse_utc_seconds("2026-12-08T09:55:00Z")
T_1000 = parse_utc_seconds("2026-12-08T10:00:00Z")
T_1100 = T_1000 + 3600
T_1155 = parse_utc_seconds("2026-12-08T11:55:00Z")
T_1200 = parse_utc_seconds("2026-12-08T12:00:00Z")
T_1230 = parse_utc_seconds("2026-12-08T12:30:00Z")
T_1300 = T_1200 + 3600
T_EPOCH_1000 = 1796724000


def closure(repair_id: str = "R1", sheet: str = "S1", rev: int = 1, nid: str = "N1",
            start: int = T_0930, end: int = T_1230, state: str = "active") -> RepairClosure:
    return RepairClosure(repair_id=repair_id, sheet_id=sheet, start_utc=start, end_utc=end,
                         revision=rev, notification_id=nid, state=state)


def match(mid: str, sheet: str, *, start: int = T_1000, end: int = T_1200,
          alts: tuple[str, ...] = (), locked: bool | None = None, priority: int = 0) -> ScheduleMatch:
    return ScheduleMatch(match_id=mid, sheet_id=sheet, start_utc=start, end_utc=end,
                         alternatives=alts, locked=locked, priority=priority)


def make_service(tmp: Path, *, with_ledger: bool = True) -> tuple[EmergencyRescheduleService, CurlingRankLedger | None]:
    store = RinkWalStore(tmp / "emergency_test.sqlite")
    ledger = CurlingRankLedger(store) if with_ledger else None
    return EmergencyRescheduleService(store=store, ledger=ledger, config_hash="cfg-test"), ledger


NARRATIVE_MATCHES = [
    {"match_id": "M1", "sheet_id": "S1", "start_utc": "2026-12-08T10:00:00Z", "end_utc": "2026-12-08T12:00:00Z",
     "alternatives": ["S2", "S3", "S4"], "team_label": "A"},
    {"match_id": "M2", "sheet_id": "S2", "start_utc": "2026-12-08T10:00:00Z", "end_utc": "2026-12-08T12:00:00Z",
     "alternatives": ["S5", "S4"], "team_label": "B"},
    {"match_id": "M3", "sheet_id": "S3", "start_utc": "2026-12-08T09:55:00Z", "end_utc": "2026-12-08T11:55:00Z",
     "locked": True, "alternatives": ["S4", "S5"], "team_label": "C"},
    {"match_id": "M4", "sheet_id": "S4", "start_utc": "2026-12-08T10:00:00Z", "end_utc": "2026-12-08T12:00:00Z",
     "alternatives": ["S5"], "team_label": "D"},
]

CLOSE_NOTICE = {
    "notification_id": "NOTIF-001", "revision": 1, "repair_id": "R-S1", "sheet_id": "S1",
    "action": "close", "start_utc": "2026-12-08T09:30:00Z", "end_utc": "2026-12-08T12:30:00Z",
}


class TestIntervalAndValidation(unittest.TestCase):
    def test_half_open_boundaries_and_timezone_parsing(self) -> None:
        self.assertTrue(intervals_overlap(T_1000, T_1200, T_0930, T_1230))
        # Touching endpoints do not overlap.
        self.assertFalse(intervals_overlap(T_1000, T_1200, T_1200, T_1200 + 3600))
        self.assertFalse(intervals_overlap(T_1000, T_1200, T_1000 - 3600, T_1000))
        # Mixed timezone normalization.
        self.assertEqual(parse_utc_seconds("2026-12-08T18:00:00+08:00"), T_1000)
        self.assertEqual(parse_utc_seconds(T_EPOCH_1000), parse_utc_seconds("2026-12-08T10:00:00Z"))
        self.assertEqual(T_EPOCH_1000 - T_NOW, 3600)

    def test_validator_detects_closure_overlap_and_double_booking(self) -> None:
        bad_rows = [
            {"match_id": "M1", "sheet_id": "S1", "start_utc": T_1000, "end_utc": T_1200},
            {"match_id": "M2", "sheet_id": "S1", "start_utc": T_1100, "end_utc": T_1300},
        ]
        report = validate_schedule(bad_rows, [closure()])
        self.assertFalse(report.valid)
        kinds = {c.kind for c in report.conflicts}
        self.assertIn("CLOSURE_OVERLAP", kinds)
        self.assertIn("DOUBLE_BOOKING", kinds)

        clean = [{"match_id": "M1", "sheet_id": "S2", "start_utc": T_1000, "end_utc": T_1200}]
        self.assertTrue(validate_schedule(clean, [closure()]).valid)


class TestPlannerDecision(unittest.TestCase):
    def test_victim_takes_top_ranked_free_alternative(self) -> None:
        plan = EmergencySchedulePlanner(ReschedulePolicy(now_utc=T_NOW)).plan(
            [match("M1", "S1", alts=("S2", "S3"))], [closure()], now_utc=T_NOW
        )
        self.assertTrue(plan.validation.valid)
        self.assertEqual([e.match_id for e in plan.entries], ["M1"])
        entry = plan.entries[0]
        self.assertEqual((entry.old_sheet_id, entry.sheet_id), ("S1", "S2"))
        self.assertTrue(entry.moved)
        self.assertEqual(entry.alt_rank, 0)
        self.assertEqual(plan.moves[0].move_kind, "VICTIM_RELOCATION")
        self.assertEqual(plan.metrics["victim_relocations"], 1)
        self.assertEqual(plan.metrics["preserved_matches"], 1)

    def test_touching_repair_window_does_not_displace(self) -> None:
        # Closure [12:00, 13:00) touches the match end at 12:00 -> legal on S1.
        plan = EmergencySchedulePlanner().plan(
            [match("M1", "S1")],
            [closure(start=T_1200, end=T_1200 + 3600)],
            now_utc=T_NOW,
        )
        self.assertEqual(plan.entries[0].sheet_id, "S1")
        self.assertFalse(plan.entries[0].moved)
        self.assertEqual(plan.moves, ())

    def test_imminent_match_is_checkin_locked_and_never_a_donor(self) -> None:
        # now=09:29 => M3 (kickoff 09:55, lead 26m) is inside the 30-minute lock
        # window, while the 10:00 fixtures (lead 31m) remain movable donors.
        now = parse_utc_seconds("2026-12-08T09:29:00Z")
        matches = [
            match("M1", "S1", alts=("S2", "S3")),
            match("M2", "S2", alts=("S5",)),
            match("M3", "S3", start=T_0955, end=T_1155, alts=("S4",)),
            match("M4", "S4", alts=("S5",)),
        ]
        plan = EmergencySchedulePlanner(ReschedulePolicy(lock_lead_seconds=1800)).plan(
            matches, [closure()], now_utc=now
        )
        by_id = {e.match_id: e for e in plan.entries}
        # The chain through S2 (movable M2 -> S5) wins; time-locked M3 on S3 stays.
        self.assertEqual(by_id["M1"].sheet_id, "S2")
        self.assertEqual(by_id["M2"].sheet_id, "S5")
        self.assertEqual(by_id["M3"].sheet_id, "S3")
        self.assertTrue(by_id["M3"].locked)
        self.assertFalse(by_id["M2"].locked)
        self.assertEqual(plan.metrics["locked_matches_moved"], 0)
        donor = next(m for m in plan.moves if m.match_id == "M2")
        self.assertEqual(donor.move_kind, "DONOR_SHIFT")
        self.assertEqual(donor.frees_sheet_for_match, "M1")
        self.assertFalse(donor.locked_at_decision)

    def test_explicit_locked_donor_blocks_its_lane_chain(self) -> None:
        matches = [
            match("V", "S1", alts=("S2",)),
            match("LOCKED", "S2", locked=True, alts=("S3",)),
        ]
        plan = EmergencySchedulePlanner().plan(matches, [closure()], now_utc=T_NOW)
        self.assertEqual(len(plan.unscheduled), 1)
        self.assertEqual(plan.unscheduled[0].match_id, "V")
        self.assertTrue(plan.validation.valid)
        self.assertEqual(plan.entries[0].match_id, "LOCKED")

    def test_donor_target_follows_alternative_order_and_time_cost_monotonic(self) -> None:
        planner = EmergencySchedulePlanner()
        early = match("D-EARLY", "S2", start=T_1000, end=T_1200, alts=("T1", "T2"))
        late = match("D-LATE", "S2", start=T_1000 + 6 * 3600, end=T_1200 + 6 * 3600, alts=("T1", "T2"))
        td_early, rd_top, cost_early = planner._move_cost(early, 0, 2, T_NOW)  # noqa: SLF001
        td_late, _, cost_late = planner._move_cost(late, 0, 2, T_NOW)  # noqa: SLF001
        self.assertGreater(td_early, td_late)
        self.assertGreater(cost_early, cost_late)
        # Rank 0 (top alternative) is cheaper than rank 1 for the same fixture.
        _, rd_best, cost_best = planner._move_cost(early, 0, 2, T_NOW)  # noqa: SLF001
        _, rd_worse, cost_worse = planner._move_cost(early, 1, 2, T_NOW)  # noqa: SLF001
        self.assertLess(rd_best, rd_worse)
        self.assertLess(cost_best, cost_worse)

        # End-to-end: victim's only alt S2 is held by D; D's top alt T1 is
        # free and must be chosen over T2.
        matches = [
            match("V", "S1", alts=("S2",)),
            match("D", "S2", alts=("T1", "T2")),
        ]
        plan = EmergencySchedulePlanner().plan(matches, [closure()], now_utc=T_NOW)
        by_id = {e.match_id: e.sheet_id for e in plan.entries}
        self.assertEqual(by_id["V"], "S2")
        self.assertEqual(by_id["D"], "T1")

    def test_capacity_exhaustion_preserves_what_it_can_and_reports_gaps(self) -> None:
        matches = [
            match("V1", "S1", alts=("S3",)),
            match("V2", "S2", alts=("S3",)),
            match("KEEP", "S3", locked=True, alts=("S3",)),
        ]
        plan = EmergencySchedulePlanner().plan(
            matches, [closure("R1", "S1"), closure("R2", "S2", rev=1, nid="N2")], now_utc=T_NOW
        )
        self.assertTrue(plan.validation.valid)
        self.assertEqual(plan.metrics["preserved_matches"], 1)
        self.assertEqual({u.match_id for u in plan.unscheduled}, {"V1", "V2"})
        self.assertEqual(plan.entries[0].match_id, "KEEP")

    def test_deterministic_same_input_same_plan_digest(self) -> None:
        matches = [match("M1", "S1", alts=("S2",)), match("M2", "S2", alts=("S5",))]
        closures = [closure()]
        p1 = EmergencySchedulePlanner().plan(matches, closures, now_utc=T_NOW)
        p2 = EmergencySchedulePlanner().plan(list(reversed(matches)), list(reversed(closures)), now_utc=T_NOW)
        self.assertEqual(p1.plan_digest, p2.plan_digest)
        self.assertEqual([e.to_dict() for e in p1.entries], [e.to_dict() for e in p2.entries])


class TestNoticeFoldRevisionGuard(unittest.TestCase):
    def test_revoke_tombstone_blocks_late_old_close(self) -> None:
        notices = [
            RepairNotice(
                notification_id="C1", revision=1, sheet_id="S1", start_utc=T_0930, end_utc=T_1230,
                repair_id="LINEAGE-R1",
            ),
            RepairNotice(
                notification_id="R1", revision=2, sheet_id="S1", start_utc=None, end_utc=None,
                action="revoke", repair_id="LINEAGE-R1",
            ),
            RepairNotice(
                notification_id="LATE", revision=1, sheet_id="S1", start_utc=T_0930, end_utc=T_1230,
                repair_id="LINEAGE-R1",
            ),
        ]
        active, decisions = fold_notices(notices)
        self.assertEqual(active, ())
        self.assertEqual([d["status"] for d in decisions], ["applied", "applied", "ignored_stale"])

    def test_unknown_action_and_missing_notification_id_rejected(self) -> None:
        with self.assertRaises(EmergencyRescheduleError):
            RepairNotice.from_raw({"revision": 1, "sheet_id": "S1", "start_utc": T_0930, "end_utc": T_1230})
        with self.assertRaises(EmergencyRescheduleError):
            RepairNotice.from_raw({"notification_id": "X", "revision": 1, "sheet_id": "S1",
                                   "start_utc": T_1230, "end_utc": T_0930})


class TestServiceIdempotencyLedgerAndConcurrency(unittest.TestCase):
    def test_notification_retry_is_idempotent_and_ledger_names_adjustment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, ledger = make_service(Path(tmp))
            payload = {"now_utc": "2026-12-08T09:00:00Z", "matches": NARRATIVE_MATCHES,
                       "notification": CLOSE_NOTICE}
            first = svc.submit_notification(payload)
            self.assertEqual(first.status, "applied")
            self.assertFalse(first.duplicate)
            self.assertEqual(first.adjustment_id, "ADJ-NOTIF-001")
            self.assertEqual(first.moves_count, 2)
            self.assertEqual(first.ledger_seq, 1)

            retry = svc.submit_notification(payload)
            self.assertTrue(retry.duplicate)
            self.assertEqual(retry.adjustment_id, first.adjustment_id)
            self.assertEqual(retry.ledger_seq, first.ledger_seq)
            self.assertEqual(retry.plan["plan_digest"], first.plan["plan_digest"])

            # Exactly one batch / one move set / one ledger entry.
            self.assertEqual(len(svc.db.list_batches()), 1)
            moves = svc.db.list_moves(notification_id="NOTIF-001")
            self.assertEqual({(m["match_id"], m["from_sheet_id"], m["to_sheet_id"]) for m in moves},
                             {("M1", "S1", "S2"), ("M2", "S2", "S5")})
            entries = ledger.list_entries()
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["request_id"], "emergency:NOTIF-001")
            self.assertEqual(entries[0]["diagnostics"]["adjustment_id"], "ADJ-NOTIF-001")
            self.assertEqual(entries[0]["diagnostics"]["notification_id"], "NOTIF-001")
            self.assertTrue(ledger.verify_chain().intact)

            view = svc.list_adjustments("NOTIF-001")
            self.assertEqual(view["adjustment_count"], 1)
            self.assertEqual(len(view["adjustments"][0]["moves"]), 2)
            self.assertTrue(view["ledger_verification"]["intact"])

    def test_revoke_and_late_old_record_keeps_lane_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, ledger = make_service(Path(tmp))
            scenario = {
                "now_utc": "2026-12-08T09:00:00Z",
                "policy": {"lock_lead_seconds": 1800},
                "matches": NARRATIVE_MATCHES,
                "notices": [
                    CLOSE_NOTICE,
                    {"notification_id": "NOTIF-002-REVOKE", "revision": 2, "repair_id": "R-S1",
                     "sheet_id": "S1", "action": "revoke"},
                    {"notification_id": "NOTIF-003-LATE", "revision": 1, "repair_id": "R-S1",
                     "sheet_id": "S1", "action": "close",
                     "start_utc": "2026-12-08T09:30:00Z", "end_utc": "2026-12-08T12:30:00Z"},
                    dict(CLOSE_NOTICE),  # original close retried after revoke
                ],
            }
            report = svc.run_scenario(scenario)
            receipts = report["receipts"]
            statuses = [r["status"] for r in receipts]
            self.assertEqual(statuses, ["applied", "applied", "ignored_stale", "applied"])
            self.assertTrue(receipts[0]["duplicate"] is False)
            # The original close retried after the revoke is the same
            # notification id -> idempotent replay, not a new adjustment.
            self.assertTrue(receipts[3]["duplicate"])
            self.assertEqual(receipts[3]["adjustment_id"], receipts[0]["adjustment_id"])
            stale = receipts[2]
            self.assertTrue(stale["stale"])
            self.assertIsNone(stale["adjustment_id"])

            self.assertEqual(len(svc.db.list_batches()), 2)
            state = svc.get_state()
            self.assertEqual(state["active_closures"], [])
            latest = svc.get_latest_schedule()
            self.assertEqual(latest["notification_id"], "NOTIF-002-REVOKE")
            self.assertTrue(latest["valid"])
            self.assertEqual({(e["match_id"], e["sheet_id"]) for e in latest["schedule"]},
                             {(m["match_id"], m["sheet_id"]) for m in NARRATIVE_MATCHES})
            # Ledger chain still intact and holds exactly the two adjustments.
            self.assertTrue(ledger.verify_chain().intact)
            self.assertEqual(len(ledger.list_entries()), 2)

    def test_concurrent_same_notification_storm_creates_one_adjustment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, ledger = make_service(Path(tmp))
            payload = {"now_utc": "2026-12-08T09:00:00Z", "matches": NARRATIVE_MATCHES,
                        "notification": CLOSE_NOTICE}
            barrier = threading.Barrier(24)

            def call(_: int) -> dict:
                barrier.wait()
                return svc.submit_notification(payload).to_dict()

            with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
                receipts = list(pool.map(call, range(24)))
            applied = [r for r in receipts if r["status"] == "applied" and not r["duplicate"]]
            duplicates = [r for r in receipts if r["duplicate"]]
            self.assertEqual(len(applied), 1)
            self.assertEqual(len(duplicates), 23)
            self.assertEqual(len(svc.db.list_batches()), 1)
            self.assertEqual(len(svc.db.list_moves(notification_id="NOTIF-001")), 2)
            self.assertEqual(len(ledger.list_entries()), 1)
            self.assertTrue(ledger.verify_chain().intact)

    def test_concurrent_distinct_notices_yield_only_legal_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ = make_service(Path(tmp), with_ledger=False)
            payloads = []
            for i in range(12):
                sheet = f"X{i}"
                payloads.append({
                    "now_utc": "2026-12-08T09:00:00Z",
                    "matches": [{"match_id": f"G{i}", "sheet_id": sheet,
                                 "start_utc": "2026-12-08T10:00:00Z", "end_utc": "2026-12-08T12:00:00Z",
                                 "alternatives": [f"Y{i}"]}],
                    "notification": {"notification_id": f"CN-{i}", "revision": 1, "sheet_id": sheet,
                                      "start_utc": "2026-12-08T09:30:00Z", "end_utc": "2026-12-08T12:30:00Z"},
                })

            def submit(p: dict) -> dict:
                return svc.submit_notification(p).to_dict()

            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                receipts = list(pool.map(submit, payloads))
            self.assertTrue(all(r["status"] == "applied" for r in receipts))
            self.assertTrue(all(r["plan"]["validation"]["valid"] for r in receipts))

            # Concurrent stateless planning against an inline notice never returns
            # a schedule overlapping its own closure set.
            plan_payload = {
                "now_utc": "2026-12-08T09:00:00Z",
                "matches": NARRATIVE_MATCHES,
                "notices": [CLOSE_NOTICE],
            }
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                plans = list(pool.map(lambda _: svc.plan_dict(plan_payload), range(8)))
            self.assertTrue(all(p["validation"]["valid"] for p in plans))
            for plan in plans:
                for entry in plan["formal_schedule"]:
                    if entry["sheet_id"] == "S1":
                        self.assertFalse(
                            intervals_overlap(entry["start_utc"], entry["end_utc"], T_0930, T_1230)
                        )

            latest = svc.get_latest_schedule()
            self.assertTrue(latest["valid"])
            self.assertEqual(latest["conflicts"], [])

    def test_missing_baseline_and_bad_payload_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc, _ = make_service(Path(tmp), with_ledger=False)
            with self.assertRaises(EmergencyRescheduleError):
                svc.submit_notification(CLOSE_NOTICE)
            with self.assertRaises(EmergencyRescheduleError):
                svc.plan_dict({"now_utc": "2026-12-08T09:00:00Z"})

    def test_service_accepts_plain_path_and_store_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path_svc = EmergencyRescheduleService(db_path=Path(tmp) / "path_style.sqlite")
            self.assertEqual(path_svc.get_state()["counts"]["adjustment_batches"], 0)
            raw_svc = EmergencyRescheduleService(Path(tmp) / "raw_style.sqlite")
            self.assertEqual(raw_svc.get_state()["counts"]["emergency_notices"], 0)


class TestOrchestratorHttpAndCli(unittest.TestCase):
    def test_orchestrator_demo_scenario_and_ledger_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = CurlingSheetOrchestrator(db_path=Path(tmp) / "orch.sqlite")
            report = orch.run_emergency_demo()
            self.assertEqual(len(report["receipts"]), 4)
            statuses = [r["status"] for r in report["receipts"]]
            self.assertEqual(statuses, ["applied", "applied", "applied", "ignored_stale"])
            # Second notice in the bundled script is the same-id retry.
            self.assertTrue(report["receipts"][1]["duplicate"])
            adjustments = orch.emergency_adjustments()
            self.assertEqual(adjustments["adjustment_count"], 2)
            self.assertTrue(orch.ledger.verify_chain().intact)
            state = orch.emergency_state()
            self.assertEqual(state["active_closures"], [])

    def test_cli_emergency_subcommand_bundled_and_input_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli_emerg.sqlite")
            code, out = dispatch_cli(["--db-path", db, "emergency"])
            self.assertEqual(code, 0)
            self.assertEqual(len(out["receipts"]), 4)
            self.assertEqual(out["receipts"][0]["moves_count"], 2)
            self.assertTrue(out["receipts"][1]["duplicate"])

            sample = Path(__file__).resolve().parents[1] / "sample_data" / "emergency_repair_scenario.json"
            code2, out2 = dispatch_cli(["--db-path", str(Path(tmp) / "cli_emerg2.sqlite"),
                                        "emergency", "--input", str(sample)])
            self.assertEqual(code2, 0)
            self.assertEqual(out2["scenario_id"], "emergency-repair-20261208-am")

    def test_http_emergency_routes_legacy_rerank_dialect_and_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            srv = create_server(host="127.0.0.1", port=0, db_path=tmp_dir / "http_emerg.sqlite",
                                export_dir=tmp_dir / "exports")
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                def post(path: str, body: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"{base}{path}", data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"}, method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read().decode("utf-8"))

                def get(path: str) -> dict:
                    with urllib.request.urlopen(f"{base}{path}", timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                body = {"now_utc": "2026-12-08T09:00:00Z", "matches": NARRATIVE_MATCHES,
                        "notification": CLOSE_NOTICE}
                status, receipt = post("/api/v1/emergency/notice", body)
                self.assertEqual(status, 200)
                self.assertEqual(receipt["status"], "applied")
                self.assertEqual(receipt["adjustment_id"], "ADJ-NOTIF-001")

                status, retry = post("/api/v1/emergency/notice", body)
                self.assertEqual(status, 200)
                self.assertTrue(retry["duplicate"])

                view = get("/api/v1/emergency/adjustments?notification_id=NOTIF-001")
                self.assertEqual(view["adjustment_count"], 1)
                self.assertEqual(len(view["adjustments"][0]["moves"]), 2)

                state = get("/api/v1/emergency/state")
                self.assertEqual(state["counts"]["adjustment_batches"], 1)

                status, plan = post("/api/v1/emergency/reschedule",
                                   {"now_utc": "2026-12-08T09:00:00Z", "matches": NARRATIVE_MATCHES,
                                    "notices": [CLOSE_NOTICE]})
                self.assertEqual(status, 200)
                self.assertTrue(plan["validation"]["valid"])
                self.assertEqual(plan["metrics"]["donor_shifts"], 1)

                # The existing precision-ranking entry learns the emergency dialect.
                status, legacy = post("/api/v1/rerank",
                                       {"mode": "emergency", "now_utc": "2026-12-08T09:00:00Z",
                                        "matches": NARRATIVE_MATCHES, "notices": [CLOSE_NOTICE]})
                self.assertEqual(status, 200)
                self.assertIn("formal_schedule", legacy)

                routes = get("/routes")
                self.assertTrue(any(r["path"] == "/api/v1/emergency/notice" for r in routes["routes"]))

                status, bad = post("/api/v1/emergency/notice",
                                   {"matches": NARRATIVE_MATCHES,
                                    "notification": {"revision": 1, "sheet_id": "S1"}})
                self.assertEqual(status, 400)
                self.assertEqual(bad["code"], "NOTIFICATION_ID_REQUIRED")
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2)


class TestAliasPackages(unittest.TestCase):
    def test_alias_modules_share_canonical_api(self) -> None:
        from curling_sheet_rank.emergency_repair import EmergencyRepairScheduler
        from curling_sheet_rank.emergency_repair.service import EmergencyRescheduleService as Canonical
        from curling_sheet_rank.repair_dispatch import plan_emergency_schedule as alias_plan
        from curling_sheet_rank.urgent_repair_rerank.contracts import ClosureConflictError as AliasConflict
        from curling_sheet_rank.schedule_reassign import LaneAdjustment
        from curling_sheet_rank.ice_repair_dispatch.service import EmergencyScheduleStore

        self.assertIs(EmergencyRepairScheduler, Canonical)
        self.assertTrue(callable(alias_plan))
        self.assertTrue(issubclass(AliasConflict, EmergencyRescheduleError))
        self.assertEqual(LaneAdjustment.__name__, "LaneMove")
        self.assertTrue(EmergencyScheduleStore.__name__, "EmergencyScheduleStore")


if __name__ == "__main__":
    unittest.main()
