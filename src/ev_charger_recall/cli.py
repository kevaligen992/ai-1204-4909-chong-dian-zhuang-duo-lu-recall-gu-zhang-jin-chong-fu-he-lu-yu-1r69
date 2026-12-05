"""CLI entry point and 7-module pipeline runtime for EV charger multi-channel recall."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from typing import Any


def _ceil_minutes_to_seconds(minutes: float) -> int:
    """Convert a duration in minutes to whole seconds, rounding up to avoid window shrink."""
    return int(math.ceil(max(0.0, float(minutes)) * 60.0))

from ev_charger_recall.charger_recall_ledger.service import ChargerRecallLedgerService
from ev_charger_recall.charging_eta_scorer.service import ChargingEtaScorerService
from ev_charger_recall.connector_compat_gate.service import ConnectorCompatGateService
from ev_charger_recall.core.grid_state_db import (
    GridStateDatabase,
    load_json_file,
    load_policy_config,
)
from ev_charger_recall.grid_load_throttler.service import GridLoadThrottlerService
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)
from ev_charger_recall.route_grid_retriever.service import RouteGridRetrieverService
from ev_charger_recall.station_channel_merger.service import StationChannelMergerService


def default_sample_dir() -> Path:
    """Resolve sample_data directory from env var or repository root."""
    env_dir = os.environ.get("EV_CHARGER_SAMPLE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[2] / "sample_data"


class EvChargerRecallRuntime:
    """Coordinates all seven domain services over a shared SQLite WAL state database."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.sample_dir = Path(sample_dir) if sample_dir is not None else default_sample_dir()
        self.policy = load_policy_config(policy_path)
        self.db = GridStateDatabase(self.db_path)

        self.retriever = RouteGridRetrieverService(self.policy)
        self.merger = StationChannelMergerService(self.policy)
        self.fault_barrier = PileFaultBarrierService(self.db, self.policy)
        self.throttler = GridLoadThrottlerService(self.db, self.policy)
        self.compat_gate = ConnectorCompatGateService(self.policy)
        self.eta_scorer = ChargingEtaScorerService(self.policy)
        self.ledger = ChargerRecallLedgerService(self.db)
        self._catalog: list[StationCatalogEntry] = []

    def bootstrap_sample_state(self, force_reload: bool = False) -> dict[str, Any]:
        """Load sample station catalog, fault rules, and grid schedules into SQLite WAL."""
        cat_raw = load_json_file(self.sample_dir / "station_catalog.json")
        self._catalog = self.retriever.build_catalog(cat_raw.get("stations", []))

        fault_epoch, fault_digest = self.fault_barrier.current_epoch()
        if force_reload or not self.fault_barrier.list_rules():
            faults_raw = load_json_file(self.sample_dir / "fault_barrier_rules.json")
            fault_epoch, fault_digest = self.fault_barrier.register_rules(faults_raw.get("rules", []))

        throttle_epoch, throttle_digest = self.throttler.current_epoch()
        if force_reload or not self.throttler.list_schedules():
            throttles_raw = load_json_file(self.sample_dir / "grid_throttle_schedules.json")
            throttle_epoch, throttle_digest = self.throttler.register_schedules(
                throttles_raw.get("schedules", [])
            )

        return {
            "catalog_size": len(self._catalog),
            "journal_mode": self.db.get_journal_mode(),
            "fault_epoch": fault_epoch,
            "fault_digest": fault_digest,
            "throttle_epoch": throttle_epoch,
            "throttle_digest": throttle_digest,
        }

    def get_catalog(self) -> list[StationCatalogEntry]:
        if not self._catalog:
            cat_raw = load_json_file(self.sample_dir / "station_catalog.json")
            self._catalog = self.retriever.build_catalog(cat_raw.get("stations", []))
        return self._catalog

    def execute_recall_pipeline(
        self,
        raw_query: dict[str, Any],
        score_overrides: dict[str, dict[str, float]] | None = None,
        enable_ips: bool = True,
    ) -> dict[str, Any]:
        """Run M1 -> M2 -> M3 & M4 -> M5 -> M6 -> M7 end-to-end and persist conservation ledger.

        The whole run holds the shared SQLite WAL state lock and stamps one fault/throttle
        version pin, so a single receipt can never mix two state versions under concurrent
        fault changes. Ledger writes are idempotent: retried identical requests return the
        original ledger with ``idempotent_replay=True`` and never insert a second row.
        """
        with self.db.state_lock():
            return self._execute_recall_pipeline_locked(raw_query, score_overrides, enable_ips)

    def _execute_recall_pipeline_locked(
        self,
        raw_query: dict[str, Any],
        score_overrides: dict[str, dict[str, float]] | None,
        enable_ips: bool,
    ) -> dict[str, Any]:
        catalog = self.get_catalog()
        query = DriverRecallQuery.from_dict(raw_query)

        # Pin the state versions before any domain read; every snapshot in this receipt
        # must carry these exact epoch/digest pairs.
        fault_pin = self.fault_barrier.current_epoch()
        throttle_pin = self.throttler.current_epoch()

        # M1: Three-channel corridor / power / history recall ( safe metrics)
        recall_bundle = self.retriever.recall(
            query=query,
            catalog=catalog,
            score_overrides=score_overrides,
        )

        # M2: Welford Z-score / quantile calibration + RRF + clipped IPS debiasing
        fusion_report = self.merger.merge(recall_bundle, enable_ips=enable_ips)
        recalled_ids = tuple(c.station_id for c in fusion_report.candidates)

        # M3: Pile fault priority arbitration & half-open window union
        fault_snapshot = self.fault_barrier.evaluate_stations(
            station_ids=recalled_ids,
            query_ts=query.query_ts,
        )

        # M4: Grid peak-load half-open throttling & epoch-fingerprinted cache
        station_feeder_map = {
            sid: recall_bundle.station_index[sid].feeder_id
            for sid in recalled_ids
            if sid in recall_bundle.station_index
        }
        throttle_snapshot = self.throttler.evaluate_stations(
            station_feeder_map=station_feeder_map,
            query_ts=query.query_ts,
            required_charge_kw=query.required_charge_kw,
        )

        # M5: Vehicle protocol/voltage matching & temperature-calibrated OOD gating
        compat_batch = self.compat_gate.filter_candidates(
            query=query,
            candidate_station_ids=recalled_ids,
            station_index=recall_bundle.station_index,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
        )

        # M6 pass 1: travel + queue + derated charge ETA (point-in-time state only).
        eta_timing_batch = self.eta_scorer.rank_playable_stations(
            query=query,
            station_index=recall_bundle.station_index,
            fusion_report=fusion_report,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
        )

        # Full-window sweeps across every recalled station's predicted arrival ->
        # full-charge window, including point-in-time blocked stations, so a high-risk
        # power-cut fault can never occupy a compliant chargeable slot.
        occupancy_windows, station_window_feeder = self._build_occupancy_windows(
            query=query,
            candidate_station_ids=recalled_ids,
            station_index=recall_bundle.station_index,
            fusion_report=fusion_report,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
        )
        fault_window_sweep = self.fault_barrier.evaluate_station_windows(occupancy_windows)
        throttle_window_sweep = self.throttler.evaluate_station_windows(
            station_windows=station_window_feeder,
            required_charge_kw=query.required_charge_kw,
        )

        # M6 pass 2: full-window guard adjudication and low-SOC reachable fallback ranking.
        eta_batch = self.eta_scorer.rank_playable_stations(
            query=query,
            station_index=recall_bundle.station_index,
            fusion_report=fusion_report,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
            fault_window_sweep=fault_window_sweep,
            throttle_window_sweep=throttle_window_sweep,
        )

        # Single-version receipt: reject the run if any domain mutated after the pin.
        self.db.assert_epoch_pin("fault_barrier", fault_pin[0], fault_pin[1])
        self.db.assert_epoch_pin("grid_throttler", throttle_pin[0], throttle_pin[1])
        self._assert_snapshot_versions(
            fault_pin=fault_pin,
            throttle_pin=throttle_pin,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            fault_window_sweep=fault_window_sweep,
            throttle_window_sweep=throttle_window_sweep,
            eta_batch=eta_batch,
        )

        # M7: Cross-module candidate conservation ledger (recalled == playable + rejected).
        ledger_record, idempotent_replay = self.ledger.record_pipeline_run(
            query=query,
            recall_bundle=recall_bundle,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
            eta_batch=eta_batch,
        )

        return {
            "query_id": query.query_id,
            "driver_id": query.driver_id,
            "query_ts": query.query_ts,
            "state_version_pin": {
                "fault_epoch": fault_pin[0],
                "fault_digest": fault_pin[1],
                "throttle_epoch": throttle_pin[0],
                "throttle_digest": throttle_pin[1],
                "single_version_receipt": True,
            },
            "idempotent_replay": idempotent_replay,
            "recall_metrics": recall_bundle.metrics.to_dict(),
            "fusion": fusion_report.to_dict(),
            "fault_barrier": {
                "fault_epoch": fault_snapshot.fault_epoch,
                "fault_digest": fault_snapshot.fault_digest,
                "blocked_station_ids": list(fault_snapshot.blocked_station_ids()),
                "high_risk_power_cut_actions": list(self.fault_barrier.high_risk_actions),
                "window_sweep": fault_window_sweep.to_dict(),
            },
            "grid_throttler": {
                "throttle_epoch": throttle_snapshot.throttle_epoch,
                "throttle_digest": throttle_snapshot.throttle_digest,
                "throttled_station_ids": list(throttle_snapshot.throttled_station_ids()),
                "cache_telemetry": throttle_snapshot.cache_telemetry.to_dict(),
                "window_sweep": throttle_window_sweep.to_dict(),
            },
            "connector_gate": {
                "eligible_station_ids": list(compat_batch.eligible_station_ids),
                "compat_rejected_ids": list(compat_batch.compat_rejected_ids),
                "ood_rejected_ids": list(compat_batch.ood_rejected_ids),
            },
            "full_window_availability": (
                eta_batch.full_window_report.to_dict()
                if eta_batch.full_window_report is not None
                else None
            ),
            "playable_chargers": [rec.to_dict() for rec in eta_batch.recommendations],
            "eta_cache_stats": eta_batch.cache_stats.to_dict(),
            "ledger": ledger_record.to_dict(),
        }

    @staticmethod
    def _assert_snapshot_versions(
        fault_pin: tuple[int, str],
        throttle_pin: tuple[int, str],
        fault_snapshot: Any,
        throttle_snapshot: Any,
        fault_window_sweep: Any,
        throttle_window_sweep: Any,
        eta_batch: Any,
    ) -> None:
        """Ensure every snapshot embedded in the receipt shares one pinned state version."""
        from ev_charger_recall.core.grid_state_db import StateVersionConflictError

        f_epoch, f_digest = fault_pin
        fault_epochs = (
            fault_snapshot.fault_epoch,
            fault_window_sweep.fault_epoch,
            eta_batch.fault_epoch,
        )
        fault_digests = (
            fault_snapshot.fault_digest,
            fault_window_sweep.fault_digest,
            eta_batch.fault_digest,
        )
        if any(ep != f_epoch for ep in fault_epochs) or any(dg != f_digest for dg in fault_digests):
            raise StateVersionConflictError("fault_barrier", f_epoch, fault_snapshot.fault_epoch)

        t_epoch, t_digest = throttle_pin
        throttle_epochs = (
            throttle_snapshot.throttle_epoch,
            throttle_window_sweep.throttle_epoch,
            eta_batch.throttle_epoch,
        )
        throttle_digests = (
            throttle_snapshot.throttle_digest,
            throttle_window_sweep.throttle_digest,
            eta_batch.throttle_digest,
        )
        if any(ep != t_epoch for ep in throttle_epochs) or any(
            dg != t_digest for dg in throttle_digests
        ):
            raise StateVersionConflictError(
                "grid_throttler", t_epoch, throttle_snapshot.throttle_epoch
            )

    def _build_occupancy_windows(
        self,
        query: Any,
        candidate_station_ids: tuple[str, ...],
        station_index: dict[str, Any],
        fusion_report: Any,
        fault_snapshot: Any,
        throttle_snapshot: Any,
    ) -> tuple[dict[str, tuple[int, int]], dict[str, tuple[tuple[int, int], str]]]:
        """Derive (arrival_ts, full_charge_ts) windows for every recalled station."""
        from ev_charger_recall.charging_eta_scorer.full_window_guard import estimate_occupancy_timing

        detour_by_id = {c.station_id: c.detour_km for c in fusion_report.candidates}
        eta_cfg = self.eta_scorer.config
        occupancy_windows: dict[str, tuple[int, int]] = {}
        station_window_feeder: dict[str, tuple[tuple[int, int], str]] = {}
        for sid in candidate_station_ids:
            station = station_index.get(sid)
            if station is None or sid not in detour_by_id:
                continue
            fault_v = fault_snapshot.verdicts.get(sid)
            throttle_v = throttle_snapshot.verdicts.get(sid)
            derate_ratio = fault_v.effective_derate_ratio if fault_v is not None else 1.0
            feeder_available_kw = (
                throttle_v.available_kw if throttle_v is not None else station.rated_kw
            )
            timing = estimate_occupancy_timing(
                query=query,
                station=station,
                detour_km=detour_by_id[sid],
                travel_speed_kmh=eta_cfg.travel_speed_kmh,
                base_session_minutes=eta_cfg.base_session_minutes,
                derate_eta_penalty_factor=eta_cfg.derate_eta_penalty_factor,
                derate_ratio=derate_ratio,
                feeder_available_kw=feeder_available_kw,
            )
            arrival_ts = int(query.query_ts + _ceil_minutes_to_seconds(timing.travel_eta_min))
            full_charge_ts = int(
                query.query_ts
                + _ceil_minutes_to_seconds(
                    timing.travel_eta_min + timing.queue_wait_min + timing.charge_duration_min
                )
            )
            full_charge_ts = max(full_charge_ts, arrival_ts + 1)
            window = (arrival_ts, full_charge_ts)
            occupancy_windows[sid] = window
            station_window_feeder[sid] = (window, station.feeder_id)
        return occupancy_windows, station_window_feeder

    def run_demo_suite(self) -> dict[str, Any]:
        """Run all normal driver queries from sample_data and summarize results."""
        boot = self.bootstrap_sample_state(force_reload=False)
        queries_raw = load_json_file(self.sample_dir / "driver_queries.json").get("queries", [])
        results = [self.execute_recall_pipeline(q) for q in queries_raw]
        return {
            "mode": "demo",
            "bootstrap": boot,
            "query_count": len(results),
            "all_conserved": all(r["ledger"]["conserved"] for r in results),
            "results": results,
        }

    def run_degraded_suite(self) -> dict[str, Any]:
        """Run all degraded edge-case scenarios from sample_data."""
        boot = self.bootstrap_sample_state(force_reload=False)
        scenarios = load_json_file(self.sample_dir / "degraded_scenarios.json").get("scenarios", [])
        outcomes = []
        for sc in scenarios:
            res = self.execute_recall_pipeline(
                raw_query=sc["query"],
                score_overrides=sc.get("score_overrides"),
            )
            outcomes.append(
                {
                    "scenario_id": sc["scenario_id"],
                    "description": sc["description"],
                    "recalled_count": res["ledger"]["recalled_count"],
                    "playable_count": res["ledger"]["playable_count"],
                    "rejected_count": res["ledger"]["rejected_count"],
                    "conserved": res["ledger"]["conserved"],
                    "empty_hit_flag": res["recall_metrics"]["empty_hit_flag"],
                    "ood_rejected_ids": res["connector_gate"]["ood_rejected_ids"],
                    "rejection_breakdown": res["ledger"]["rejection_breakdown"],
                    "channel_stats": res["fusion"]["channel_stats"],
                    "playable_station_ids": [p["station_id"] for p in res["playable_chargers"]],
                }
            )
        return {
            "mode": "degraded",
            "bootstrap": boot,
            "scenario_count": len(outcomes),
            "all_conserved": all(o["conserved"] for o in outcomes),
            "scenarios": outcomes,
        }


def _resolve_db_path(explicit_path: str | None) -> Path:
    if explicit_path:
        return Path(explicit_path)
    env_db = os.environ.get("EV_CHARGER_DB_PATH")
    if env_db:
        return Path(env_db)
    return Path(tempfile.gettempdir()) / "ev_charger_recall_4909.sqlite3"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ev-charger-recall",
        description="EV charger multi-channel recall coupled with fault barriers and grid throttling",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL state database")
    parser.add_argument("--policy-path", default=None, help="Path to charger_recall_policy.json")
    parser.add_argument("--sample-dir", default=None, help="Path to sample_data directory")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run standard sample driver recall scenarios")
    sub.add_parser("degraded", help="Run degraded resilience scenarios (scale distortion, OOD, zero-hit)")

    fault_p = sub.add_parser("fault", help="Inspect or mutate pile fault barrier rules")
    fault_p.add_argument("--station", default=None, help="Filter rules by station_id")
    fault_p.add_argument("--add-json", default=None, help="JSON string of a fault rule or list of rules")
    fault_p.add_argument("--remove-id", default=None, help="Remove fault rule by rule_id")
    fault_p.add_argument("--merged", action="store_true", help="Inspect merged non-overlapping outage windows")

    recall_p = sub.add_parser("recall", help="Execute recall pipeline for one driver query")
    recall_p.add_argument("--query-json", default=None, help="Inline JSON string for driver query")
    recall_p.add_argument("--query-file", default=None, help="Path to JSON file containing a driver query")
    recall_p.add_argument("--protocol", default=None, help="Override vehicle connector_protocol")
    recall_p.add_argument("--voltage", type=int, default=None, help="Override vehicle_voltage_v")
    recall_p.add_argument("--query-ts", type=int, default=None, help="Override query_ts epoch seconds")
    recall_p.add_argument("--export-ledger", default=None, help="Atomically export ledger JSON to path")

    ledger_p = sub.add_parser("ledger", help="Inspect or atomically export recall conservation ledgers")
    ledger_p.add_argument("--limit", type=int, default=20, help="Number of recent ledger records")
    ledger_p.add_argument("--export", default=None, help="Atomically export ledgers to JSON file")
    return parser


def run_cli(argv: list[str] | None = None) -> dict[str, Any]:
    parser = build_parser()
    args = parser.parse_args(argv)
    runtime = EvChargerRecallRuntime(
        db_path=_resolve_db_path(args.db_path),
        policy_path=args.policy_path,
        sample_dir=args.sample_dir,
    )

    if args.command == "demo":
        return runtime.run_demo_suite()

    if args.command == "degraded":
        return runtime.run_degraded_suite()

    if args.command == "fault":
        runtime.bootstrap_sample_state(force_reload=False)
        if args.add_json:
            parsed = json.loads(args.add_json)
            batch = parsed if isinstance(parsed, list) else [parsed]
            epoch, digest = runtime.fault_barrier.register_rules(batch)
            return {
                "action": "fault_registered",
                "registered_count": len(batch),
                "fault_epoch": epoch,
                "fault_digest": digest,
            }
        if args.remove_id:
            removed, epoch, digest = runtime.fault_barrier.remove_rule(args.remove_id)
            return {
                "action": "fault_removed",
                "rule_id": args.remove_id,
                "removed": removed,
                "fault_epoch": epoch,
                "fault_digest": digest,
            }
        if args.merged and args.station:
            return runtime.fault_barrier.inspect_merged_outage(args.station)
        epoch, digest = runtime.fault_barrier.current_epoch()
        rules = runtime.fault_barrier.list_rules(station_id=args.station)
        return {
            "fault_epoch": epoch,
            "fault_digest": digest,
            "rule_count": len(rules),
            "rules": [r.to_dict() for r in rules],
        }

    if args.command == "recall":
        runtime.bootstrap_sample_state(force_reload=False)
        if args.query_json:
            raw_query = json.loads(args.query_json)
        elif args.query_file:
            raw_query = load_json_file(args.query_file)
        else:
            raw_query = load_json_file(runtime.sample_dir / "driver_queries.json")["queries"][0]
        if args.protocol:
            raw_query["connector_protocol"] = args.protocol
        if args.voltage is not None:
            raw_query["vehicle_voltage_v"] = args.voltage
        if args.query_ts is not None:
            raw_query["query_ts"] = args.query_ts
        result = runtime.execute_recall_pipeline(raw_query)
        if args.export_ledger:
            receipt = runtime.ledger.export_atomic_json(args.export_ledger)
            result["export_receipt"] = receipt.to_dict()
        return result

    if args.command == "ledger":
        runtime.bootstrap_sample_state(force_reload=False)
        records = runtime.ledger.list_recent(limit=args.limit)
        out: dict[str, Any] = {
            "record_count": len(records),
            "all_conserved": all(bool(r.get("conserved")) for r in records),
            "records": records,
        }
        if args.export:
            receipt = runtime.ledger.export_atomic_json(args.export, limit=args.limit)
            out["export_receipt"] = receipt.to_dict()
        return out

    raise ValueError(f"Unsupported command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    try:
        payload = run_cli(argv)
    except Exception as exc:
        err = {"error": type(exc).__name__, "message": str(exc)}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
