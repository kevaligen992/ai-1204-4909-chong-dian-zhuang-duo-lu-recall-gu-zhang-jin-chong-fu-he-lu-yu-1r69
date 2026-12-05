"""End-to-end tests for full-window availability and the low-SOC reachable fallback boundary."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.cli import EvChargerRecallRuntime

BASE_QUERY = {
    "query_id": "Q-FW-E2E",
    "driver_id": "DRV-FW",
    "query_ts": 1764844200,
    "origin_lat": 30.2120,
    "origin_lon": 120.2050,
    "dest_lat": 30.2420,
    "dest_lon": 120.2680,
    "corridor_radius_km": 10.5,
    "preferred_min_kw": 120.0,
    "required_charge_kw": 90.0,
    "battery_soc_pct": 19.0,
    "target_soc_pct": 80.0,
    "battery_capacity_kwh": 75.0,
    "vehicle_voltage_v": 800,
    "connector_protocol": "GB_T_2015_DC",
    "history_station_ids": ["ST-HZ-004", "ST-HZ-007"],
}


class TestFullWindowEndToEnd(unittest.TestCase):
    """The receipt states each station's full-window conclusion with a single state version."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime = EvChargerRecallRuntime(
            db_path=Path(self._tmp.name) / "fw_e2e.sqlite3"
        )
        self.runtime.bootstrap_sample_state(force_reload=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_receipt_carries_per_station_full_window_conclusions(self) -> None:
        result = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        fw = result["full_window_availability"]
        self.assertIsNotNone(fw)
        self.assertTrue(fw["enabled"])
        # Every M5-eligible recalled station gets an explicit availability verdict.
        eligible = set(result["connector_gate"]["eligible_station_ids"])
        self.assertTrue(eligible.issubset(set(fw["verdicts"])))
        for verdict in fw["verdicts"].values():
            self.assertIn(
                verdict["availability_tier"],
                {"FULL_WINDOW_COMPLIANT", "LOW_SOC_REACHABLE_FALLBACK", "EXCLUDED_FULL_WINDOW"},
            )
            self.assertGreaterEqual(
                verdict["occupancy_window_end_ts"],
                verdict["occupancy_window_start_ts"] + 1,
            )
        # Window sweeps and the receipt share one pinned state version.
        self.assertEqual(
            result["fault_barrier"]["window_sweep"]["fault_digest"],
            result["state_version_pin"]["fault_digest"],
        )
        self.assertEqual(
            result["grid_throttler"]["window_sweep"]["throttle_digest"],
            result["state_version_pin"]["throttle_digest"],
        )

    def test_future_maintenance_reduces_strict_mode_choices_but_relaxes_for_low_soc(self) -> None:
        # ST-HZ-004 is healthy at query time; schedule maintenance that starts mid-charge.
        timing = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        st4 = timing["full_window_availability"]["verdicts"]["ST-HZ-004"]
        mid_charge_start = st4["occupancy_window_start_ts"] + 60
        mid_charge_end = st4["occupancy_window_end_ts"] + 600
        self.runtime.fault_barrier.register_rules(
            [
                {
                    "rule_id": "FR-FW-FUTURE-MAINT-004",
                    "station_id": "ST-HZ-004",
                    "action": "SCHEDULED_MAINTENANCE",
                    "severity": 60,
                    "start_ts": mid_charge_start,
                    "end_ts": mid_charge_end,
                    "updated_at": 1764844100,
                    "reason": "future contactor maintenance during charging",
                }
            ]
        )

        # Low-SOC query (19% <= 20%): arrival-safe ST-HZ-004 survives as a relaxed fallback.
        low_soc = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        low_verdict = low_soc["full_window_availability"]["verdicts"]["ST-HZ-004"]
        self.assertTrue(low_verdict["arrival_available"])
        self.assertFalse(low_verdict["full_window_available"])
        self.assertEqual(low_verdict["availability_tier"], "LOW_SOC_REACHABLE_FALLBACK")
        playable_ids = {p["station_id"]: p for p in low_soc["playable_chargers"]}
        self.assertIn("ST-HZ-004", playable_ids)
        self.assertEqual(
            playable_ids["ST-HZ-004"]["availability_tier"],
            "LOW_SOC_REACHABLE_FALLBACK",
        )
        # The same station is recorded as a full-window fault rejection in the ledger.
        tickets = {t["station_id"]: t for t in low_soc["ledger"]["rejected_tickets"]}
        # ST-HZ-004 remains playable via relaxed tier, so it is not in rejected tickets here.
        self.assertNotIn("ST-HZ-004", tickets)

        # Same request at 55% SOC switches to strict mode and removes ST-HZ-004 entirely.
        strict_query = dict(BASE_QUERY)
        strict_query["query_id"] = "Q-FW-STRICT"
        strict_query["battery_soc_pct"] = 55.0
        strict = self.runtime.execute_recall_pipeline(strict_query)
        strict_verdict = strict["full_window_availability"]["verdicts"]["ST-HZ-004"]
        self.assertEqual(strict_verdict["guard_mode"], "STRICT_FULL_WINDOW")
        self.assertEqual(strict_verdict["availability_tier"], "EXCLUDED_FULL_WINDOW")
        self.assertEqual(
            strict_verdict["decision_code"],
            "FULL_WINDOW_MAINTENANCE_FAULT",
        )
        self.assertNotIn(
            "ST-HZ-004",
            [p["station_id"] for p in strict["playable_chargers"]],
        )
        strict_tickets = {t["station_id"]: t for t in strict["ledger"]["rejected_tickets"]}
        self.assertEqual(
            strict_tickets["ST-HZ-004"]["rejection_stage"],
            "FULL_WINDOW_FAULT",
        )
        self.assertTrue(strict["ledger"]["conserved"])

    def test_high_risk_future_fault_bans_station_even_in_low_soc_relaxed_mode(self) -> None:
        baseline = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        st4 = baseline["full_window_availability"]["verdicts"]["ST-HZ-004"]
        self.runtime.fault_barrier.register_rules(
            [
                {
                    "rule_id": "FR-FW-HOT-004",
                    "station_id": "ST-HZ-004",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": st4["occupancy_window_start_ts"] + 30,
                    "end_ts": st4["occupancy_window_end_ts"] + 900,
                    "updated_at": 1764844200,
                    "reason": "thermal runaway predicted during charging",
                }
            ]
        )
        result = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        verdict = result["full_window_availability"]["verdicts"]["ST-HZ-004"]
        self.assertTrue(verdict["high_risk_power_cut"])
        self.assertEqual(verdict["decision_code"], "HIGH_RISK_POWER_CUT_FAULT")
        self.assertEqual(verdict["availability_tier"], "EXCLUDED_FULL_WINDOW")
        self.assertIn(
            "ST-HZ-004",
            result["full_window_availability"]["high_risk_banned_station_ids"],
        )
        self.assertNotIn(
            "ST-HZ-004",
            [p["station_id"] for p in result["playable_chargers"]],
        )
        self.assertIn(
            "ST-HZ-004",
            result["fault_barrier"]["window_sweep"]["high_risk_station_ids"],
        )
        self.assertTrue(result["ledger"]["conserved"])

    def test_future_peak_load_throttle_excludes_in_strict_and_relaxes_when_arrival_safe(self) -> None:
        baseline = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        st7 = baseline["full_window_availability"]["verdicts"]["ST-HZ-007"]
        feeder_id = next(
            st.feeder_id
            for st in self.runtime.get_catalog()
            if st.station_id == "ST-HZ-007"
        )
        self.runtime.throttler.register_schedules(
            [
                {
                    "schedule_id": "GT-FW-FUTURE-PEAK",
                    "feeder_id": feeder_id,
                    "start_ts": st7["occupancy_window_start_ts"] + 120,
                    "end_ts": st7["occupancy_window_end_ts"] + 600,
                    "feeder_cap_kw": 300.0,
                    "current_load_kw": 295.0,
                    "max_concurrent_stalls": 4,
                    "active_stalls": 4,
                    "tariff_band": "CRITICAL_CAP",
                }
            ]
        )
        low_soc = self.runtime.execute_recall_pipeline(dict(BASE_QUERY))
        low_verdict = low_soc["full_window_availability"]["verdicts"]["ST-HZ-007"]
        self.assertTrue(low_verdict["throttle_window_blocked"])
        # The peak window starts after arrival, so arrival-only availability stays healthy.
        self.assertTrue(low_verdict["arrival_available"])
        self.assertEqual(low_verdict["availability_tier"], "LOW_SOC_REACHABLE_FALLBACK")

        strict_query = dict(BASE_QUERY)
        strict_query["query_id"] = "Q-FW-STRICT-THROTTLE"
        strict_query["battery_soc_pct"] = 60.0
        strict = self.runtime.execute_recall_pipeline(strict_query)
        strict_verdict = strict["full_window_availability"]["verdicts"]["ST-HZ-007"]
        self.assertEqual(strict_verdict["availability_tier"], "EXCLUDED_FULL_WINDOW")
        self.assertEqual(
            strict_verdict["decision_code"],
            "FULL_WINDOW_PEAK_LOAD_THROTTLE",
        )
        tickets = {t["station_id"]: t for t in strict["ledger"]["rejected_tickets"]}
        self.assertEqual(tickets["ST-HZ-007"]["rejection_stage"], "FULL_WINDOW_THROTTLE")


if __name__ == "__main__":
    unittest.main()
