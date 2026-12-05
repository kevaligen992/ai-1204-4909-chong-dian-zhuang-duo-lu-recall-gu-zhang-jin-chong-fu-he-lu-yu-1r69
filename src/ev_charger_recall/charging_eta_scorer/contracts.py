"""Data contracts for EV charging queue wait ETA estimation and composite ranking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FullWindowGuardConfig:
    """Boundary between strict full-window validation and the low-SOC reachable fallback."""

    enabled: bool = True
    low_soc_threshold_pct: float = 20.0
    low_soc_reserve_pct: float = 5.0
    low_soc_energy_per_km_kwh: float = 0.17
    enforce_range_budget: bool = True

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> FullWindowGuardConfig:
        cfg = (policy or {}).get("full_window_guard", {})
        return cls(
            enabled=bool(cfg.get("enabled", True)),
            low_soc_threshold_pct=max(1.0, float(cfg.get("low_soc_threshold_pct", 20.0))),
            low_soc_reserve_pct=max(0.0, float(cfg.get("low_soc_reserve_pct", 5.0))),
            low_soc_energy_per_km_kwh=max(0.01, float(cfg.get("low_soc_energy_per_km_kwh", 0.17))),
            enforce_range_budget=bool(cfg.get("enforce_range_budget", True)),
        )


@dataclass(frozen=True)
class EtaScorerConfig:
    """Weights and physical speed parameters for travel, queue, and charge ETA scoring."""

    base_session_minutes: float = 24.0
    travel_speed_kmh: float = 42.0
    derate_eta_penalty_factor: float = 1.35
    fusion_weight: float = 0.50
    eta_weight: float = 0.35
    power_headroom_weight: float = 0.15
    max_cache_entries: int = 256

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> EtaScorerConfig:
        cfg = (policy or {}).get("eta_scorer", {})
        return cls(
            base_session_minutes=max(5.0, float(cfg.get("base_session_minutes", 24.0))),
            travel_speed_kmh=max(10.0, float(cfg.get("travel_speed_kmh", 42.0))),
            derate_eta_penalty_factor=max(1.0, float(cfg.get("derate_eta_penalty_factor", 1.35))),
            fusion_weight=float(cfg.get("fusion_weight", 0.50)),
            eta_weight=float(cfg.get("eta_weight", 0.35)),
            power_headroom_weight=float(cfg.get("power_headroom_weight", 0.15)),
            max_cache_entries=max(16, int(cfg.get("max_cache_entries", 256))),
        )


@dataclass(frozen=True)
class EtaRecommendation:
    """Final playable charging station recommendation with ETA breakdown and power headroom."""

    station_id: str
    station_name: str
    feeder_id: str
    final_rank: int
    recommend_score: float
    fused_score: float
    effective_kw: float
    effective_derate_ratio: float
    calibrated_confidence: float
    travel_eta_min: float
    queue_wait_min: float
    charge_duration_min: float
    total_eta_min: float
    free_stalls: int
    detour_km: float
    availability_tier: str = "FULL_WINDOW_COMPLIANT"
    full_window_available: bool = True
    arrival_available: bool = True
    high_risk_power_cut: bool = False
    low_soc_reachable: bool = True
    occupancy_window_start_ts: int = 0
    occupancy_window_end_ts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "station_name": self.station_name,
            "feeder_id": self.feeder_id,
            "final_rank": self.final_rank,
            "recommend_score": round(self.recommend_score, 6),
            "fused_score": round(self.fused_score, 6),
            "effective_kw": round(self.effective_kw, 2),
            "effective_derate_ratio": round(self.effective_derate_ratio, 4),
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "travel_eta_min": round(self.travel_eta_min, 2),
            "queue_wait_min": round(self.queue_wait_min, 2),
            "charge_duration_min": round(self.charge_duration_min, 2),
            "total_eta_min": round(self.total_eta_min, 2),
            "free_stalls": self.free_stalls,
            "detour_km": round(self.detour_km, 3),
            "availability_tier": self.availability_tier,
            "full_window_available": self.full_window_available,
            "arrival_available": self.arrival_available,
            "high_risk_power_cut": self.high_risk_power_cut,
            "low_soc_reachable": self.low_soc_reachable,
            "occupancy_window_start_ts": self.occupancy_window_start_ts,
            "occupancy_window_end_ts": self.occupancy_window_end_ts,
        }


@dataclass(frozen=True)
class EtaCacheStats:
    """Cache telemetry confirming ETA cache invalidation on fault/throttle digest shifts."""

    cache_hits: int
    cache_misses: int
    digest_invalidations: int
    cached_entries: int
    served_from_cache: bool
    cache_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "digest_invalidations": self.digest_invalidations,
            "cached_entries": self.cached_entries,
            "served_from_cache": self.served_from_cache,
            "cache_key": self.cache_key,
        }


@dataclass(frozen=True)
class StationAvailabilityVerdict:
    """Full-window availability conclusion for one recalled station."""

    station_id: str
    guard_mode: str
    full_window_available: bool
    arrival_available: bool
    high_risk_power_cut: bool
    fault_window_blocked: bool
    throttle_window_blocked: bool
    low_soc_reachable: bool
    reachable_km: float
    max_reach_km: float
    availability_tier: str
    decision_code: str
    reason: str
    occupancy_window_start_ts: int
    occupancy_window_end_ts: int
    fault_blocking_windows: tuple[dict[str, Any], ...]
    throttle_blocking_windows: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "guard_mode": self.guard_mode,
            "full_window_available": self.full_window_available,
            "arrival_available": self.arrival_available,
            "high_risk_power_cut": self.high_risk_power_cut,
            "fault_window_blocked": self.fault_window_blocked,
            "throttle_window_blocked": self.throttle_window_blocked,
            "low_soc_reachable": self.low_soc_reachable,
            "reachable_km": round(self.reachable_km, 3),
            "max_reach_km": round(self.max_reach_km, 3),
            "availability_tier": self.availability_tier,
            "decision_code": self.decision_code,
            "reason": self.reason,
            "occupancy_window_start_ts": self.occupancy_window_start_ts,
            "occupancy_window_end_ts": self.occupancy_window_end_ts,
            "fault_blocking_windows": list(self.fault_blocking_windows),
            "throttle_blocking_windows": list(self.throttle_blocking_windows),
        }


@dataclass(frozen=True)
class FullWindowGuardReport:
    """Adjudication of full-window validation vs low-SOC reachability across all stations."""

    enabled: bool
    guard_mode: str
    low_soc_relaxed: bool
    battery_soc_pct: float
    usable_soc_pct: float
    max_reach_km: float
    compliant_station_ids: tuple[str, ...]
    relaxed_reachable_station_ids: tuple[str, ...]
    excluded_station_ids: tuple[str, ...]
    high_risk_banned_station_ids: tuple[str, ...]
    verdicts: dict[str, StationAvailabilityVerdict]

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "guard_mode": self.guard_mode,
            "low_soc_relaxed": self.low_soc_relaxed,
            "battery_soc_pct": round(self.battery_soc_pct, 3),
            "usable_soc_pct": round(self.usable_soc_pct, 3),
            "max_reach_km": round(self.max_reach_km, 3),
            "compliant_station_ids": list(self.compliant_station_ids),
            "relaxed_reachable_station_ids": list(self.relaxed_reachable_station_ids),
            "excluded_station_ids": list(self.excluded_station_ids),
            "high_risk_banned_station_ids": list(self.high_risk_banned_station_ids),
            "verdicts": {sid: v.to_dict() for sid, v in sorted(self.verdicts.items())},
        }


@dataclass(frozen=True)
class ChargingEtaBatch:
    """Ranked list of playable charging stations stamped with upstream state digests."""

    query_id: str
    fault_epoch: int
    fault_digest: str
    throttle_epoch: int
    throttle_digest: str
    recommendations: tuple[EtaRecommendation, ...]
    cache_stats: EtaCacheStats
    full_window_report: FullWindowGuardReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "fault_epoch": self.fault_epoch,
            "fault_digest": self.fault_digest,
            "throttle_epoch": self.throttle_epoch,
            "throttle_digest": self.throttle_digest,
            "playable_count": len(self.recommendations),
            "cache_stats": self.cache_stats.to_dict(),
            "full_window_guard": (
                self.full_window_report.to_dict() if self.full_window_report is not None else None
            ),
            "recommendations": [r.to_dict() for r in self.recommendations],
        }
