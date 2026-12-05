"""Full-window availability adjudication and the low-SOC reachable fallback boundary."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ev_charger_recall.charging_eta_scorer.contracts import (
    FullWindowGuardConfig,
    FullWindowGuardReport,
    StationAvailabilityVerdict,
)
from ev_charger_recall.grid_load_throttler.contracts import ThrottleWindowSweep
from ev_charger_recall.pile_fault_barrier.contracts import FaultWindowSweep
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)

# Availability tier labels used on recommendations and ledger attribution.
TIER_FULL_WINDOW = "FULL_WINDOW_COMPLIANT"
TIER_LOW_SOC_REACHABLE = "LOW_SOC_REACHABLE_FALLBACK"
TIER_EXCLUDED = "EXCLUDED_FULL_WINDOW"

# Decision codes map one-to-one to ledger rejection stages / reason codes.
CODE_HIGH_RISK = "HIGH_RISK_POWER_CUT_FAULT"
CODE_MAINTENANCE_WINDOW = "FULL_WINDOW_MAINTENANCE_FAULT"
CODE_OTHER_HARD_FAULT = "FULL_WINDOW_HARD_FAULT"
CODE_PEAK_LOAD_WINDOW = "FULL_WINDOW_PEAK_LOAD_THROTTLE"
CODE_RANGE_UNREACHABLE = "RANGE_UNREACHABLE_LOW_SOC"
CODE_COMPLIANT = "FULL_WINDOW_AVAILABLE"
CODE_RELAXED = "ARRIVAL_SAFE_LOW_SOC_REACHABLE"

# Ledger rejection stage names consumed by M7 conservation attribution.
STAGE_HIGH_RISK_FAULT = "FAULT_BARRIER"
STAGE_FULL_WINDOW_FAULT = "FULL_WINDOW_FAULT"
STAGE_FULL_WINDOW_THROTTLE = "FULL_WINDOW_THROTTLE"
STAGE_RANGE_UNREACHABLE = "RANGE_UNREACHABLE"


@dataclass(frozen=True)
class StationOccupancyTiming:
    """Predicted arrival -> full-charge occupancy timing for one station."""

    station_id: str
    travel_eta_min: float
    queue_wait_min: float
    charge_duration_min: float
    total_eta_min: float

    def occupancy_window(self, query_ts: int) -> tuple[int, int]:
        arrival_ts = int(query_ts + math.ceil(self.travel_eta_min * 60.0))
        full_charge_ts = int(
            query_ts
            + math.ceil((self.travel_eta_min + self.queue_wait_min + self.charge_duration_min) * 60.0)
        )
        return arrival_ts, max(full_charge_ts, arrival_ts + 1)


def compute_low_soc_reach_km(
    query: DriverRecallQuery,
    config: FullWindowGuardConfig,
) -> tuple[bool, float, float]:
    """Return (is_low_soc, usable_soc_pct, max_reach_km) under the policy energy budget."""
    is_low_soc = float(query.battery_soc_pct) <= float(config.low_soc_threshold_pct)
    usable_soc_pct = max(
        0.0,
        float(query.battery_soc_pct) - float(config.low_soc_reserve_pct),
    )
    usable_energy_kwh = usable_soc_pct / 100.0 * float(query.battery_capacity_kwh)
    max_reach_km = usable_energy_kwh / max(0.01, float(config.low_soc_energy_per_km_kwh))
    return is_low_soc, usable_soc_pct, max_reach_km


def estimate_occupancy_timing(
    query: DriverRecallQuery,
    station: StationCatalogEntry,
    detour_km: float,
    travel_speed_kmh: float,
    base_session_minutes: float,
    derate_eta_penalty_factor: float,
    derate_ratio: float = 1.0,
    feeder_available_kw: float | None = None,
) -> StationOccupancyTiming:
    """Predict travel/queue/charge minutes for one station from point-in-time state.

    Mirrors the ETA ranker math so the full-window sweep uses the same arrival and
    full-charge instants the driver would experience.
    """
    travel_eta_min = (float(detour_km) / max(10.0, float(travel_speed_kmh))) * 60.0
    free_stalls = max(0, station.total_stalls - station.busy_stalls)
    is_derated = float(derate_ratio) < 0.999
    if free_stalls > 0 and station.queue_cars == 0:
        queue_wait_min = 0.0
    else:
        effective_queue = station.queue_cars + (1 if free_stalls == 0 else 0)
        active_stalls = max(1, station.total_stalls)
        penalty = float(derate_eta_penalty_factor) if is_derated else 1.0
        queue_wait_min = (
            effective_queue / float(active_stalls)
        ) * float(base_session_minutes) * penalty

    energy_needed_kwh = max(
        0.0,
        (query.target_soc_pct - query.battery_soc_pct) / 100.0 * query.battery_capacity_kwh,
    )
    derated_station_kw = station.rated_kw * float(derate_ratio)
    cap_kw = float(feeder_available_kw) if feeder_available_kw is not None else station.rated_kw
    effective_kw = max(7.0, min(derated_station_kw, cap_kw))
    charge_duration_min = (energy_needed_kwh / effective_kw) * 60.0
    if is_derated:
        charge_duration_min *= 1.05
    total_eta_min = travel_eta_min + queue_wait_min + charge_duration_min
    return StationOccupancyTiming(
        station_id=station.station_id,
        travel_eta_min=travel_eta_min,
        queue_wait_min=queue_wait_min,
        charge_duration_min=charge_duration_min,
        total_eta_min=total_eta_min,
    )


class FullWindowGuardEngine:
    """Adjudicates strict full-window compliance against the relaxed low-SOC boundary."""

    def __init__(self, config: FullWindowGuardConfig) -> None:
        self.config = config

    def adjudicate(
        self,
        query: DriverRecallQuery,
        station_index: dict[str, StationCatalogEntry],
        candidate_station_ids: tuple[str, ...],
        occupancy_timing: dict[str, StationOccupancyTiming],
        fault_sweep: FaultWindowSweep,
        throttle_sweep: ThrottleWindowSweep,
    ) -> FullWindowGuardReport:
        """Decide every recalled station's full-window availability and delivery tier."""
        is_low_soc, usable_soc_pct, max_reach_km = compute_low_soc_reach_km(query, self.config)
        guard_mode = "LOW_SOC_RELAXED" if is_low_soc else "STRICT_FULL_WINDOW"

        compliant: list[str] = []
        relaxed: list[str] = []
        excluded: list[str] = []
        high_risk_banned: list[str] = []
        verdicts: dict[str, StationAvailabilityVerdict] = {}

        for sid in candidate_station_ids:
            timing = occupancy_timing.get(sid)
            station = station_index.get(sid)
            fault_v = fault_sweep.verdicts.get(sid)
            throttle_v = throttle_sweep.verdicts.get(sid)
            if timing is None or station is None or fault_v is None or throttle_v is None:
                continue

            window_start_ts, window_end_ts = timing.occupancy_window(query.query_ts)
            fault_blocked = bool(fault_v.hard_block_intersects)
            throttle_blocked = bool(throttle_v.throttled_in_window)
            high_risk = bool(fault_v.high_risk_power_cut)
            full_window_ok = not fault_blocked and not throttle_blocked
            arrival_ok = bool(fault_v.arrival_available) and not bool(throttle_v.arrival_throttled)

            # Low-SOC reachability budget uses straight-line origin -> station distance.
            reachable_km = _origin_station_km(query, station)
            low_soc_reachable = reachable_km <= max_reach_km

            decision_code, tier, reason = self._decide(
                guard_mode=guard_mode,
                high_risk=high_risk,
                fault_blocked=fault_blocked,
                throttle_blocked=throttle_blocked,
                full_window_ok=full_window_ok,
                arrival_ok=arrival_ok,
                low_soc_reachable=low_soc_reachable,
                maintenance=bool(fault_v.maintenance_intersects),
            )

            if tier == TIER_FULL_WINDOW:
                compliant.append(sid)
            elif tier == TIER_LOW_SOC_REACHABLE:
                relaxed.append(sid)
            else:
                excluded.append(sid)
                if high_risk:
                    high_risk_banned.append(sid)

            verdicts[sid] = StationAvailabilityVerdict(
                station_id=sid,
                guard_mode=guard_mode,
                full_window_available=full_window_ok,
                arrival_available=arrival_ok,
                high_risk_power_cut=high_risk,
                fault_window_blocked=fault_blocked,
                throttle_window_blocked=throttle_blocked,
                low_soc_reachable=low_soc_reachable,
                reachable_km=reachable_km,
                max_reach_km=max_reach_km,
                availability_tier=tier,
                decision_code=decision_code,
                reason=reason,
                occupancy_window_start_ts=window_start_ts,
                occupancy_window_end_ts=window_end_ts,
                fault_blocking_windows=tuple(w.to_dict() for w in fault_v.blocking_windows),
                throttle_blocking_windows=tuple(w.to_dict() for w in throttle_v.blocking_windows),
            )

        return FullWindowGuardReport(
            enabled=self.config.enabled,
            guard_mode=guard_mode,
            low_soc_relaxed=is_low_soc,
            battery_soc_pct=float(query.battery_soc_pct),
            usable_soc_pct=usable_soc_pct,
            max_reach_km=max_reach_km,
            compliant_station_ids=tuple(compliant),
            relaxed_reachable_station_ids=tuple(relaxed),
            excluded_station_ids=tuple(excluded),
            high_risk_banned_station_ids=tuple(high_risk_banned),
            verdicts=verdicts,
        )

    def _decide(
        self,
        guard_mode: str,
        high_risk: bool,
        fault_blocked: bool,
        throttle_blocked: bool,
        full_window_ok: bool,
        arrival_ok: bool,
        low_soc_reachable: bool,
        maintenance: bool,
    ) -> tuple[str, str, str]:
        """Apply the boundary precedence: high-risk ban > range > strict/relaxed availability."""
        # 1. High-risk power-cut faults never occupy a compliant (or relaxed) slot.
        if high_risk:
            return (
                CODE_HIGH_RISK,
                TIER_EXCLUDED,
                "high_risk_power_cut_fault_intersects_occupancy_window_banned_from_all_slots",
            )

        # 2. Full-window compliant stations are always eligible (subject to range budget).
        if full_window_ok:
            if guard_mode == "LOW_SOC_RELAXED" and self.config.enforce_range_budget and not low_soc_reachable:
                return (
                    CODE_RANGE_UNREACHABLE,
                    TIER_EXCLUDED,
                    "full_window_clean_station_beyond_low_soc_reach_budget",
                )
            return (
                CODE_COMPLIANT,
                TIER_FULL_WINDOW,
                "available_throughout_arrival_to_full_charge_window",
            )

        # 3. Strict mode: any mid-window maintenance or peak-load interruption rejects.
        if guard_mode != "LOW_SOC_RELAXED":
            return self._reject_full_window(fault_blocked, throttle_blocked, maintenance)

        # 4. Low-SOC relaxed boundary: arrival-safe and in-range stations survive as fallback.
        if not arrival_ok:
            return self._reject_full_window(fault_blocked, throttle_blocked, maintenance)
        if self.config.enforce_range_budget and not low_soc_reachable:
            return (
                CODE_RANGE_UNREACHABLE,
                TIER_EXCLUDED,
                "arrival_safe_but_beyond_low_soc_reach_budget",
            )
        return (
            CODE_RELAXED,
            TIER_LOW_SOC_REACHABLE,
            "arrival_safe_relaxed_for_low_soc_mid_window_service_change_acknowledged",
        )

    @staticmethod
    def _reject_full_window(
        fault_blocked: bool,
        throttle_blocked: bool,
        maintenance: bool,
    ) -> tuple[str, str, str]:
        if fault_blocked:
            if maintenance:
                return (
                    CODE_MAINTENANCE_WINDOW,
                    TIER_EXCLUDED,
                    "scheduled_maintenance_intersects_arrival_to_full_charge_window",
                )
            return (
                CODE_OTHER_HARD_FAULT,
                TIER_EXCLUDED,
                "hard_fault_intersects_arrival_to_full_charge_window",
            )
        if throttle_blocked:
            return (
                CODE_PEAK_LOAD_WINDOW,
                TIER_EXCLUDED,
                "peak_load_quota_violation_intersects_arrival_to_full_charge_window",
            )
        return (
            CODE_OTHER_HARD_FAULT,
            TIER_EXCLUDED,
            "full_window_availability_violation",
        )


def _origin_station_km(query: DriverRecallQuery, station: StationCatalogEntry) -> float:
    """Great-circle distance from the driver's current origin to the candidate station."""
    # Local import keeps the DAG edge explicit (M6 may read M1 geometry helpers via its engine).
    from ev_charger_recall.route_grid_retriever.corridor_recall_engine import haversine_km

    return haversine_km(
        query.origin_lat,
        query.origin_lon,
        station.lat,
        station.lon,
    )
