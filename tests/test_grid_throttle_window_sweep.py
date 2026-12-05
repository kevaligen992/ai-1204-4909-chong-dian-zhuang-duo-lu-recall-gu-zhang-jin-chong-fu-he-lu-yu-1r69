"""Unit tests for M4 full-window feeder peak-load sweeps across occupancy windows."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.grid_load_throttler.service import GridLoadThrottlerService


def _schedule(
    schedule_id: str,
    feeder_id: str,
    start: int,
    end: int,
    cap: float,
    load: float,
    max_stalls: int,
    active_stalls: int,
    band: str = "PEAK_SHEDDING",
) -> dict:
    return {
        "schedule_id": schedule_id,
        "feeder_id": feeder_id,
        "start_ts": start,
        "end_ts": end,
        "feeder_cap_kw": cap,
        "current_load_kw": load,
        "max_concurrent_stalls": max_stalls,
        "active_stalls": active_stalls,
        "tariff_band": band,
    }


class TestGridThrottleWindowSweep(unittest.TestCase):
    """Occupancy-window feeder sweeps honor half-open bounds and dual-dimension quotas."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = GridStateDatabase(Path(self._tmp.name) / "throttle_window.sqlite3")
        self.svc = GridLoadThrottlerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_peak_window_starting_mid_charge_marks_full_window_unavailable(self) -> None:
        # 500 - 488 - 15 reserve < 0 -> zero kW headroom once the window opens at t=2000.
        self.svc.register_schedules(
            [_schedule("GT-SAT", "FD-1", 2000, 4000, 500.0, 488.0, 6, 6, "CRITICAL_CAP")]
        )
        sweep = self.svc.evaluate_station_windows(
            {"ST-A": ((1000, 3000), "FD-1")},
            required_charge_kw=60.0,
        )
        v = sweep.verdicts["ST-A"]
        self.assertTrue(v.throttled_in_window)
        self.assertFalse(v.available_full_window)
        self.assertFalse(v.arrival_throttled)  # arrival at t=1000 precedes the peak window
        self.assertEqual(len(v.blocking_windows), 1)
        self.assertEqual((v.blocking_windows[0].start_ts, v.blocking_windows[0].end_ts), (2000, 3000))

    def test_window_ending_before_arrival_never_blocks(self) -> None:
        self.svc.register_schedules(
            [_schedule("GT-PAST", "FD-2", 500, 900, 500.0, 488.0, 4, 4)]
        )
        sweep = self.svc.evaluate_station_windows(
            {"ST-B": ((1000, 2000), "FD-2")},
            required_charge_kw=60.0,
        )
        self.assertTrue(sweep.verdicts["ST-B"].available_full_window)
        self.assertEqual(sweep.verdicts["ST-B"].blocking_windows, ())

    def test_half_open_touch_at_occupancy_end_does_not_block(self) -> None:
        self.svc.register_schedules(
            [_schedule("GT-EDGE", "FD-3", 2500, 4000, 500.0, 488.0, 4, 4)]
        )
        sweep = self.svc.evaluate_station_windows(
            {"ST-C": ((1000, 2500), "FD-3")},
            required_charge_kw=60.0,
        )
        self.assertTrue(sweep.verdicts["ST-C"].available_full_window)

    def test_within_quota_schedule_intersecting_window_is_not_a_block(self) -> None:
        # Plenty of kW headroom and stall quota even during the active schedule.
        self.svc.register_schedules(
            [_schedule("GT-OPEN", "FD-4", 1000, 4000, 1600.0, 620.0, 24, 7, "SHOULDER")]
        )
        sweep = self.svc.evaluate_station_windows(
            {"ST-D": ((1500, 2500), "FD-4")},
            required_charge_kw=60.0,
        )
        self.assertTrue(sweep.verdicts["ST-D"].available_full_window)

    def test_sweep_uses_same_epoch_digest_as_point_in_time_snapshot(self) -> None:
        self.svc.register_schedules(
            [_schedule("GT-EP", "FD-5", 1000, 4000, 500.0, 488.0, 4, 4)]
        )
        epoch, digest = self.svc.current_epoch()
        point = self.svc.evaluate_stations({"ST-E": "FD-5"}, query_ts=2000, required_charge_kw=60.0)
        sweep = self.svc.evaluate_station_windows(
            {"ST-E": ((1500, 2500), "FD-5")},
            required_charge_kw=60.0,
        )
        self.assertEqual(sweep.throttle_epoch, point.throttle_epoch)
        self.assertEqual(sweep.throttle_digest, point.throttle_digest)
        self.assertEqual(sweep.throttle_epoch, epoch)
        self.assertEqual(sweep.throttle_digest, digest)

    def test_invalid_occupancy_window_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.evaluate_station_windows(
                {"ST-F": ((3000, 3000), "FD-6")},
                required_charge_kw=60.0,
            )


if __name__ == "__main__":
    unittest.main()
