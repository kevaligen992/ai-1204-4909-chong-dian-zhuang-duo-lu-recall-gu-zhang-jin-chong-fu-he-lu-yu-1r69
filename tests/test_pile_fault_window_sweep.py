"""Unit tests for M3 full-window fault sweeps and high-risk power-cut classification."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService


def _rule(rule_id: str, station_id: str, action: str, start: int, end: int, **kw) -> dict:
    payload = {
        "rule_id": rule_id,
        "station_id": station_id,
        "action": action,
        "severity": kw.get("severity", 60),
        "start_ts": start,
        "end_ts": end,
        "updated_at": kw.get("updated_at", start),
        "reason": kw.get("reason", f"{action} window"),
    }
    if "derate_ratio" in kw:
        payload["derate_ratio"] = kw["derate_ratio"]
    return payload


class TestPileFaultWindowSweep(unittest.TestCase):
    """Full occupancy-window sweep with strict half-open intersection semantics."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = GridStateDatabase(Path(self._tmp.name) / "fault_window.sqlite3")
        self.svc = PileFaultBarrierService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_maintenance_starting_mid_charge_blocks_full_window_but_not_arrival(self) -> None:
        """A maintenance window that begins after arrival still strands the driver mid-charge."""
        self.svc.register_rules(
            [
                _rule(
                    "FR-MID-MAINT",
                    "ST-A",
                    "SCHEDULED_MAINTENANCE",
                    start=2000,
                    end=3000,
                )
            ]
        )
        sweep = self.svc.evaluate_station_windows({"ST-A": (1000, 2500)})
        v = sweep.verdicts["ST-A"]
        self.assertTrue(v.hard_block_intersects)
        self.assertTrue(v.maintenance_intersects)
        self.assertFalse(v.available_full_window)
        # Arrival at t=1000 precedes the maintenance start, so arrival-only status is healthy.
        self.assertTrue(v.arrival_available)
        self.assertEqual(len(v.blocking_windows), 1)
        self.assertEqual((v.blocking_windows[0].start_ts, v.blocking_windows[0].end_ts), (2000, 2500))
        self.assertFalse(v.high_risk_power_cut)

    def test_half_open_window_touching_occupancy_end_does_not_block(self) -> None:
        """Rule starting exactly at full-charge time does not intersect [arrival, full_charge)."""
        self.svc.register_rules(
            [_rule("FR-EDGE", "ST-B", "SCHEDULED_MAINTENANCE", start=2500, end=4000)]
        )
        sweep = self.svc.evaluate_station_windows({"ST-B": (1000, 2500)})
        v = sweep.verdicts["ST-B"]
        self.assertFalse(v.hard_block_intersects)
        self.assertTrue(v.available_full_window)

    def test_high_risk_power_cut_actions_flagged_and_never_compliant(self) -> None:
        rules = [
            _rule("FR-THERM", "ST-H1", "EMERGENCY_THERMAL_CUTOFF", 1500, 2200, severity=100),
            _rule("FR-OFF", "ST-H2", "OFFLINE_HEARTBEAT_LOST", 1500, 2200, severity=85),
            _rule("FR-TRIP", "ST-H3", "GRID_RELAY_TRIP", 1500, 2200, severity=80),
            _rule("FR-MAINT", "ST-M1", "SCHEDULED_MAINTENANCE", 1500, 2200, severity=60),
        ]
        self.svc.register_rules(rules)
        sweep = self.svc.evaluate_station_windows(
            {sid: (1000, 3000) for sid in ("ST-H1", "ST-H2", "ST-H3", "ST-M1")}
        )
        self.assertEqual(
            set(sweep.high_risk_station_ids()),
            {"ST-H1", "ST-H2", "ST-H3"},
        )
        # Scheduled maintenance is a hard block but is NOT a high-risk power-cut fault.
        self.assertFalse(sweep.verdicts["ST-M1"].high_risk_power_cut)
        self.assertTrue(sweep.verdicts["ST-M1"].maintenance_intersects)
        self.assertEqual(
            set(sweep.high_risk_actions),
            {"EMERGENCY_THERMAL_CUTOFF", "OFFLINE_HEARTBEAT_LOST", "GRID_RELAY_TRIP"},
        )

    def test_partial_derate_does_not_count_as_hard_window_block(self) -> None:
        self.svc.register_rules(
            [
                _rule(
                    "FR-DERATE",
                    "ST-D",
                    "PARTIAL_POWER_DERATE",
                    1000,
                    4000,
                    severity=35,
                    derate_ratio=0.6,
                )
            ]
        )
        sweep = self.svc.evaluate_station_windows({"ST-D": (1500, 2500)})
        v = sweep.verdicts["ST-D"]
        self.assertFalse(v.hard_block_intersects)
        self.assertTrue(v.available_full_window)
        self.assertEqual(v.blocking_windows, ())

    def test_sweep_carries_same_epoch_and_digest_as_point_in_time_snapshot(self) -> None:
        epoch_before, digest_before = self.svc.current_epoch()
        self.svc.register_rules(
            [_rule("FR-W", "ST-W", "GRID_RELAY_TRIP", 1000, 2000, severity=80)]
        )
        epoch_after, digest_after = self.svc.current_epoch()
        self.assertGreater(epoch_after, epoch_before)
        snapshot = self.svc.evaluate_stations(["ST-W"], query_ts=1500)
        sweep = self.svc.evaluate_station_windows({"ST-W": (1200, 1800)})
        self.assertEqual(snapshot.fault_epoch, sweep.fault_epoch)
        self.assertEqual(snapshot.fault_digest, sweep.fault_digest)
        self.assertEqual(sweep.fault_epoch, epoch_after)
        self.assertEqual(sweep.fault_digest, digest_after)

    def test_invalid_occupancy_window_raises(self) -> None:
        self.svc.register_rules(
            [_rule("FR-X", "ST-X", "SCHEDULED_MAINTENANCE", 1000, 2000)]
        )
        with self.assertRaises(ValueError):
            self.svc.evaluate_station_windows({"ST-X": (3000, 3000)})


if __name__ == "__main__":
    unittest.main()
