"""Integration tests for single-version receipts, 409 conflicts, and ledger idempotency."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.api import dispatch
from ev_charger_recall.cli import EvChargerRecallRuntime
from ev_charger_recall.core.grid_state_db import StateVersionConflictError

SAMPLE_QUERY = {
    "query_id": "Q-IDEM-001",
    "driver_id": "DRV-IDEM",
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


class TestIdempotencyAndVersionPin(unittest.TestCase):
    """Retried requests reuse one ledger row; concurrent state drift fails the version pin."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "idem_version.sqlite3"
        self.runtime = EvChargerRecallRuntime(db_path=self.db_path)
        self.runtime.bootstrap_sample_state(force_reload=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retry_writes_ledger_once_and_returns_same_record(self) -> None:
        first = self.runtime.execute_recall_pipeline(dict(SAMPLE_QUERY))
        second = self.runtime.execute_recall_pipeline(dict(SAMPLE_QUERY))
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(first["ledger"]["ledger_id"], second["ledger"]["ledger_id"])
        self.assertEqual(
            first["ledger"]["idempotency_key"],
            second["ledger"]["idempotency_key"],
        )
        self.assertEqual(first["ledger"]["record_checksum"], second["ledger"]["record_checksum"])
        # Only one physical ledger row exists for the retried station-finding request.
        rows = self.runtime.ledger.list_recent(limit=50)
        matching = [r for r in rows if r["query_id"] == SAMPLE_QUERY["query_id"]]
        self.assertEqual(len(matching), 1)

    def test_state_change_after_retry_creates_new_ledger_row(self) -> None:
        first = self.runtime.execute_recall_pipeline(dict(SAMPLE_QUERY))
        # A concurrent fault rule changes the fault epoch; the retry is a new state version.
        self.runtime.fault_barrier.register_rules(
            [
                {
                    "rule_id": "FR-IDEM-NEW",
                    "station_id": "ST-HZ-007",
                    "action": "GRID_RELAY_TRIP",
                    "severity": 80,
                    "start_ts": 1764840000,
                    "end_ts": 1764850000,
                    "updated_at": 1764844100,
                    "reason": "post-retry relay trip",
                }
            ]
        )
        second = self.runtime.execute_recall_pipeline(dict(SAMPLE_QUERY))
        self.assertFalse(second["idempotent_replay"])
        self.assertNotEqual(
            first["ledger"]["idempotency_key"],
            second["ledger"]["idempotency_key"],
        )
        rows = self.runtime.ledger.list_recent(limit=50)
        matching = [r for r in rows if r["query_id"] == SAMPLE_QUERY["query_id"]]
        self.assertEqual(len(matching), 2)

    def test_receipt_pins_single_fault_and_throttle_versions(self) -> None:
        result = self.runtime.execute_recall_pipeline(dict(SAMPLE_QUERY))
        pin = result["state_version_pin"]
        self.assertTrue(pin["single_version_receipt"])
        # Every snapshot embedded in the receipt carries the pinned epoch/digest pair.
        self.assertEqual(result["fault_barrier"]["fault_epoch"], pin["fault_epoch"])
        self.assertEqual(result["fault_barrier"]["fault_digest"], pin["fault_digest"])
        self.assertEqual(
            result["fault_barrier"]["window_sweep"]["fault_epoch"],
            pin["fault_epoch"],
        )
        self.assertEqual(result["grid_throttler"]["throttle_epoch"], pin["throttle_epoch"])
        self.assertEqual(
            result["grid_throttler"]["window_sweep"]["throttle_digest"],
            pin["throttle_digest"],
        )
        self.assertEqual(result["ledger"]["fault_epoch"], pin["fault_epoch"])
        self.assertEqual(result["ledger"]["throttle_digest"], pin["throttle_digest"])

    def test_concurrent_fault_mutation_trips_epoch_pin_and_returns_409(self) -> None:
        original_assert = self.runtime.db.assert_epoch_pin

        def mutate_during_pipeline(domain_key: str, pinned_epoch: int, pinned_digest: str) -> None:
            if domain_key == "fault_barrier":
                # Simulate a concurrent writer advancing the fault epoch mid-pipeline.
                self.runtime.fault_barrier.register_rules(
                    [
                        {
                            "rule_id": "FR-RACE",
                            "station_id": "ST-HZ-004",
                            "action": "OFFLINE_HEARTBEAT_LOST",
                            "severity": 85,
                            "start_ts": 1764840000,
                            "end_ts": 1764850000,
                            "updated_at": 1764844500,
                            "reason": "concurrent outage report",
                        }
                    ]
                )
            original_assert(domain_key, pinned_epoch, pinned_digest)

        self.runtime.db.assert_epoch_pin = mutate_during_pipeline  # type: ignore[method-assign]
        with self.assertRaises(StateVersionConflictError):
            self.runtime.execute_recall_pipeline(dict(SAMPLE_QUERY))

        # The HTTP dispatch surfaces the version conflict as 409, not a mixed-version receipt.
        self.runtime.db.assert_epoch_pin = original_assert  # type: ignore[method-assign]

        def mutate_on_recall(domain_key: str, pinned_epoch: int, pinned_digest: str) -> None:
            if domain_key == "fault_barrier":
                self.runtime.fault_barrier.register_rules(
                    [
                        {
                            "rule_id": "FR-RACE-HTTP",
                            "station_id": "ST-HZ-005",
                            "action": "GRID_RELAY_TRIP",
                            "severity": 80,
                            "start_ts": 1764840000,
                            "end_ts": 1764850000,
                            "updated_at": 1764844600,
                            "reason": "http concurrent trip",
                        }
                    ]
                )
            original_assert(domain_key, pinned_epoch, pinned_digest)

        self.runtime.db.assert_epoch_pin = mutate_on_recall  # type: ignore[method-assign]
        status, body = dispatch(
            "POST",
            "/api/recall",
            {"query": SAMPLE_QUERY},
            runtime=self.runtime,
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "state_version_conflict")
        self.assertEqual(body["domain_key"], "fault_barrier")
        self.assertGreater(body["current_epoch"], body["pinned_epoch"])

    def test_idempotent_replay_flag_surfaced_over_http(self) -> None:
        dispatch("POST", "/api/recall", {"query": SAMPLE_QUERY}, runtime=self.runtime)
        status, body = dispatch(
            "POST",
            "/api/recall",
            {"query": SAMPLE_QUERY},
            runtime=self.runtime,
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["idempotent_replay"])
        self.assertTrue(body["state_version_pin"]["single_version_receipt"])


if __name__ == "__main__":
    unittest.main()
