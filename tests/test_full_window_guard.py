"""Unit tests for the M6 full-window guard: strict validation vs low-SOC reachable boundary."""

from __future__ import annotations

import unittest

from ev_charger_recall.charging_eta_scorer.contracts import FullWindowGuardConfig
from ev_charger_recall.charging_eta_scorer.full_window_guard import (
    FullWindowGuardEngine,
    StationOccupancyTiming,
    compute_low_soc_reach_km,
)
from ev_charger_recall.grid_load_throttler.contracts import (
    StationThrottleWindowVerdict,
    ThrottleWindowBlock,
    ThrottleWindowSweep,
)
from ev_charger_recall.pile_fault_barrier.contracts import (
    FaultWindowBlock,
    FaultWindowSweep,
    StationFaultWindowVerdict,
)
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)

GUARD = FullWindowGuardConfig(
    enabled=True,
    low_soc_threshold_pct=20.0,
    low_soc_reserve_pct=5.0,
    low_soc_energy_per_km_kwh=0.17,
    enforce_range_budget=True,
)
F_EPOCH, F_DIGEST = 7, "fdig-7"
T_EPOCH, T_DIGEST = 9, "tdig-9"
HIGH_RISK = ("EMERGENCY_THERMAL_CUTOFF", "GRID_RELAY_TRIP", "OFFLINE_HEARTBEAT_LOST")


def _query(soc: float = 18.0, capacity: float = 60.0) -> DriverRecallQuery:
    return DriverRecallQuery.from_dict(
        {
            "query_id": "Q-GUARD",
            "driver_id": "DRV-G",
            "query_ts": 1000,
            "origin_lat": 30.0,
            "origin_lon": 120.0,
            "dest_lat": 30.1,
            "dest_lon": 120.1,
            "battery_soc_pct": soc,
            "target_soc_pct": 80.0,
            "battery_capacity_kwh": capacity,
        }
    )


def _station(station_id: str, lat: float, lon: float) -> StationCatalogEntry:
    return StationCatalogEntry.from_dict(
        {
            "station_id": station_id,
            "station_name": station_id,
            "feeder_id": f"FD-{station_id}",
            "lat": lat,
            "lon": lon,
            "rated_kw": 120.0,
            "voltage_range_v": [400, 1000],
            "protocols": ["GB_T_2015_DC"],
            "total_stalls": 4,
            "busy_stalls": 0,
            "queue_cars": 0,
        }
    )


def _timing(station_id: str) -> StationOccupancyTiming:
    return StationOccupancyTiming(
        station_id=station_id,
        travel_eta_min=10.0,
        queue_wait_min=0.0,
        charge_duration_min=30.0,
        total_eta_min=40.0,
    )


def _fault_verdict(
    station_id: str,
    *,
    high_risk: bool = False,
    maintenance: bool = False,
    hard_block: bool = False,
    arrival_blocked: bool = False,
) -> StationFaultWindowVerdict:
    blocks: list[FaultWindowBlock] = []
    if high_risk:
        blocks.append(
            FaultWindowBlock(1500, 2000, "EMERGENCY_THERMAL_CUTOFF", "R-HOT", 100, "thermal", True)
        )
    if maintenance:
        blocks.append(
            FaultWindowBlock(1500, 2000, "SCHEDULED_MAINTENANCE", "R-MAINT", 60, "maint", False)
        )
    if hard_block and not blocks:
        blocks.append(
            FaultWindowBlock(1500, 2000, "GRID_RELAY_TRIP", "R-TRIP", 80, "trip", True)
        )
    intersects = bool(blocks)
    return StationFaultWindowVerdict(
        station_id=station_id,
        window_start_ts=1600,
        window_end_ts=3400,
        high_risk_power_cut=high_risk,
        hard_block_intersects=intersects,
        maintenance_intersects=maintenance,
        blocking_windows=tuple(blocks),
        available_full_window=not intersects,
        arrival_available=not arrival_blocked,
        reason="x" if intersects else "clean",
    )


def _throttle_verdict(
    station_id: str,
    *,
    blocked: bool = False,
    arrival_blocked: bool = False,
) -> StationThrottleWindowVerdict:
    blocks: list[ThrottleWindowBlock] = []
    if blocked:
        blocks.append(
            ThrottleWindowBlock(
                2000, 3000, "GT-1", f"FD-{station_id}", "CRITICAL_CAP", 5.0, 0,
                "feeder_concurrent_stall_quota_full",
            )
        )
    return StationThrottleWindowVerdict(
        station_id=station_id,
        feeder_id=f"FD-{station_id}",
        window_start_ts=1600,
        window_end_ts=3400,
        throttled_in_window=bool(blocks),
        arrival_throttled=arrival_blocked,
        available_full_window=not bool(blocks),
        blocking_windows=tuple(blocks),
        reason="x" if blocks else "clean",
    )


def _sweeps(
    fault_verdicts: dict[str, StationFaultWindowVerdict],
    throttle_verdicts: dict[str, StationThrottleWindowVerdict],
) -> tuple[FaultWindowSweep, ThrottleWindowSweep]:
    return (
        FaultWindowSweep(F_EPOCH, F_DIGEST, HIGH_RISK, fault_verdicts),
        ThrottleWindowSweep(T_EPOCH, T_DIGEST, throttle_verdicts),
    )


class TestFullWindowGuardBoundary(unittest.TestCase):
    """Adjudicates the boundary between full-window validation and low-SOC relaxation."""

    def setUp(self) -> None:
        self.engine = FullWindowGuardEngine(GUARD)
        # Four stations at increasing distance from (30, 120); ~11.1 km per latitude degree.
        self.stations = {
            "ST-NEAR": _station("ST-NEAR", 30.05, 120.0),   # ~5.6 km
            "ST-MID": _station("ST-MID", 30.20, 120.0),     # ~22.2 km
            "ST-FAR": _station("ST-FAR", 30.50, 120.0),     # ~55.6 km
        }
        self.timing = {sid: _timing(sid) for sid in self.stations}

    def _run(self, query: DriverRecallQuery, fault: dict, throttle: dict):
        f_sweep, t_sweep = _sweeps(fault, throttle)
        ids = tuple(self.stations)
        return self.engine.adjudicate(
            query=query,
            station_index=self.stations,
            candidate_station_ids=ids,
            occupancy_timing=self.timing,
            fault_sweep=f_sweep,
            throttle_sweep=t_sweep,
        )

    def test_low_soc_reach_budget_contracts_available_stations(self) -> None:
        # 18% SOC, 60 kWh, 5% reserve -> usable 7.8 kWh -> ~45.9 km reach.
        query = _query(soc=18.0)
        is_low, usable, reach = compute_low_soc_reach_km(query, GUARD)
        self.assertTrue(is_low)
        self.assertAlmostEqual(usable, 13.0, places=6)
        self.assertAlmostEqual(reach, 7.8 / 0.17, places=4)

        clean_fault = {sid: _fault_verdict(sid) for sid in self.stations}
        clean_throttle = {sid: _throttle_verdict(sid) for sid in self.stations}
        report = self._run(query, clean_fault, clean_throttle)
        self.assertEqual(report.guard_mode, "LOW_SOC_RELAXED")
        # NEAR and MID are within budget; FAR (~55.6 km) exceeds the ~45.9 km budget.
        self.assertEqual(set(report.compliant_station_ids), {"ST-NEAR", "ST-MID"})
        self.assertIn("ST-FAR", report.excluded_station_ids)
        far = report.verdicts["ST-FAR"]
        self.assertEqual(far.decision_code, "RANGE_UNREACHABLE_LOW_SOC")
        self.assertFalse(far.low_soc_reachable)

    def test_strict_mode_rejects_station_with_future_maintenance_window(self) -> None:
        # 55% SOC -> strict full-window mode regardless of reach.
        query = _query(soc=55.0)
        fault = {
            "ST-NEAR": _fault_verdict("ST-NEAR", maintenance=True),  # arrival-safe, mid-window maint
            "ST-MID": _fault_verdict("ST-MID"),
            "ST-FAR": _fault_verdict("ST-FAR"),
        }
        throttle = {sid: _throttle_verdict(sid) for sid in self.stations}
        report = self._run(query, fault, throttle)
        self.assertEqual(report.guard_mode, "STRICT_FULL_WINDOW")
        self.assertIn("ST-NEAR", report.excluded_station_ids)
        self.assertEqual(
            report.verdicts["ST-NEAR"].decision_code,
            "FULL_WINDOW_MAINTENANCE_FAULT",
        )
        # Strict mode never uses the relaxed tier.
        self.assertEqual(report.relaxed_reachable_station_ids, ())

    def test_low_soc_relaxed_keeps_arrival_safe_maintenance_station_as_fallback(self) -> None:
        query = _query(soc=15.0)
        fault = {
            "ST-NEAR": _fault_verdict("ST-NEAR", maintenance=True),  # arrives before maintenance
            "ST-MID": _fault_verdict("ST-MID", maintenance=True, arrival_blocked=True),
            "ST-FAR": _fault_verdict("ST-FAR"),
        }
        throttle = {sid: _throttle_verdict(sid) for sid in self.stations}
        report = self._run(query, fault, throttle)
        # NEAR survives as a relaxed fallback; MID is blocked at arrival and is excluded.
        self.assertEqual(report.relaxed_reachable_station_ids, ("ST-NEAR",))
        near = report.verdicts["ST-NEAR"]
        self.assertEqual(near.availability_tier, "LOW_SOC_REACHABLE_FALLBACK")
        self.assertFalse(near.full_window_available)
        self.assertTrue(near.arrival_available)
        self.assertIn("ST-MID", report.excluded_station_ids)
        self.assertEqual(
            report.verdicts["ST-MID"].decision_code,
            "FULL_WINDOW_MAINTENANCE_FAULT",
        )

    def test_high_risk_power_cut_fault_never_occupies_any_slot(self) -> None:
        # Even in low-SOC relaxed mode, an arrival-safe high-risk fault is banned outright.
        query = _query(soc=12.0)
        fault = {
            "ST-NEAR": _fault_verdict("ST-NEAR", high_risk=True),  # high-risk, not arrival-blocked
            "ST-MID": _fault_verdict("ST-MID"),
            "ST-FAR": _fault_verdict("ST-FAR"),
        }
        throttle = {sid: _throttle_verdict(sid) for sid in self.stations}
        report = self._run(query, fault, throttle)
        self.assertIn("ST-NEAR", report.high_risk_banned_station_ids)
        self.assertIn("ST-NEAR", report.excluded_station_ids)
        self.assertNotIn("ST-NEAR", report.compliant_station_ids)
        self.assertNotIn("ST-NEAR", report.relaxed_reachable_station_ids)
        self.assertEqual(
            report.verdicts["ST-NEAR"].decision_code,
            "HIGH_RISK_POWER_CUT_FAULT",
        )

    def test_peak_load_window_handling_differs_between_strict_and_relaxed(self) -> None:
        # Strict: mid-window peak shedding rejects. Low-SOC relaxed: arrival-safe -> fallback.
        strict_q = _query(soc=40.0)
        relaxed_q = _query(soc=16.0)
        fault = {sid: _fault_verdict(sid) for sid in self.stations}
        throttle = {
            "ST-NEAR": _throttle_verdict("ST-NEAR", blocked=True),  # arrival-safe peak block
            "ST-MID": _throttle_verdict("ST-MID"),
            "ST-FAR": _throttle_verdict("ST-FAR"),
        }
        strict_report = self._run(strict_q, fault, throttle)
        self.assertEqual(
            strict_report.verdicts["ST-NEAR"].decision_code,
            "FULL_WINDOW_PEAK_LOAD_THROTTLE",
        )
        self.assertIn("ST-NEAR", strict_report.excluded_station_ids)

        relaxed_report = self._run(relaxed_q, fault, throttle)
        self.assertEqual(relaxed_report.relaxed_reachable_station_ids, ("ST-NEAR",))
        self.assertEqual(
            relaxed_report.verdicts["ST-NEAR"].availability_tier,
            "LOW_SOC_REACHABLE_FALLBACK",
        )

    def test_arrival_blocked_peak_load_excluded_even_in_relaxed_mode(self) -> None:
        query = _query(soc=14.0)
        fault = {sid: _fault_verdict(sid) for sid in self.stations}
        throttle = {
            "ST-NEAR": _throttle_verdict("ST-NEAR", blocked=True, arrival_blocked=True),
            "ST-MID": _throttle_verdict("ST-MID"),
            "ST-FAR": _throttle_verdict("ST-FAR"),
        }
        report = self._run(query, fault, throttle)
        self.assertIn("ST-NEAR", report.excluded_station_ids)
        self.assertEqual(report.relaxed_reachable_station_ids, ())
        self.assertEqual(
            report.verdicts["ST-NEAR"].decision_code,
            "FULL_WINDOW_PEAK_LOAD_THROTTLE",
        )

    def test_range_unreachable_applies_even_to_full_window_clean_stations(self) -> None:
        query = _query(soc=10.0)  # usable 5% * 60 = 3 kWh -> ~17.6 km reach
        fault = {sid: _fault_verdict(sid) for sid in self.stations}
        throttle = {sid: _throttle_verdict(sid) for sid in self.stations}
        report = self._run(query, fault, throttle)
        # Only ST-NEAR (~5.6 km) is reachable; MID (~22 km) and FAR are out of budget.
        self.assertEqual(report.compliant_station_ids, ("ST-NEAR",))
        self.assertEqual(set(report.excluded_station_ids), {"ST-MID", "ST-FAR"})
        self.assertTrue(all(
            report.verdicts[sid].decision_code == "RANGE_UNREACHABLE_LOW_SOC"
            for sid in ("ST-MID", "ST-FAR")
        ))


if __name__ == "__main__":
    unittest.main()
