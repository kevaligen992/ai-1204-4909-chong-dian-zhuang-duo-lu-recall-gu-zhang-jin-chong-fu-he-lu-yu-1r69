"""Candidate set conservation verification and cross-module rejection ledger builder."""

from __future__ import annotations

import time

from ev_charger_recall.charger_recall_ledger.contracts import (
    ConservationCheckResult,
    RecallLedgerRecord,
    RejectedStationTicket,
)
from ev_charger_recall.charging_eta_scorer.contracts import ChargingEtaBatch
from ev_charger_recall.connector_compat_gate.contracts import ConnectorCompatBatch
from ev_charger_recall.core.grid_state_db import compute_stable_digest
from ev_charger_recall.grid_load_throttler.contracts import GridThrottleSnapshot
from ev_charger_recall.pile_fault_barrier.contracts import FaultBarrierSnapshot
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    RecallChannelBundle,
)

# Rejection stages are evaluated in strict precedence; the full-window guard (M6) runs after
# point-in-time gates (M3/M4/M5) and before ledger persistence.
KNOWN_REJECTION_STAGES: tuple[str, ...] = (
    "FAULT_BARRIER",
    "GRID_THROTTLE",
    "FULL_WINDOW_FAULT",
    "FULL_WINDOW_THROTTLE",
    "RANGE_UNREACHABLE",
    "CONNECTOR_OOD",
    "CONNECTOR_INCOMPATIBLE",
)


def build_pipeline_idempotency_key(
    query: DriverRecallQuery,
    recalled_ids: tuple[str, ...],
    playable_ids: tuple[str, ...],
    rejected_tickets: tuple[RejectedStationTicket, ...],
    fault_epoch: int,
    throttle_epoch: int,
    fault_digest: str,
    throttle_digest: str,
) -> str:
    """Derive a deterministic idempotency key so retried requests never write twice.

    The key binds the immutable query fingerprint, the exact state versions consumed, and
    the resulting candidate partition. Identical retries therefore resolve to the same key
    even though wall-clock ``created_at`` differs, while any state change yields a new key.
    """
    query_fingerprint = {
        "query_id": query.query_id,
        "driver_id": query.driver_id,
        "query_ts": query.query_ts,
        "origin": [query.origin_lat, query.origin_lon],
        "dest": [query.dest_lat, query.dest_lon],
        "corridor_radius_km": query.corridor_radius_km,
        "preferred_min_kw": query.preferred_min_kw,
        "required_charge_kw": query.required_charge_kw,
        "battery": [
            query.battery_soc_pct,
            query.target_soc_pct,
            query.battery_capacity_kwh,
        ],
        "vehicle_voltage_v": query.vehicle_voltage_v,
        "connector_protocol": query.connector_protocol,
        "history_station_ids": list(query.history_station_ids),
    }
    material = {
        "query": query_fingerprint,
        "state": {
            "fault_epoch": int(fault_epoch),
            "throttle_epoch": int(throttle_epoch),
            "fault_digest": str(fault_digest),
            "throttle_digest": str(throttle_digest),
        },
        "recalled": list(recalled_ids),
        "playable": list(playable_ids),
        "rejected": [t.to_dict() for t in rejected_tickets],
    }
    return compute_stable_digest(material)


def verify_candidate_conservation(
    recalled_ids: tuple[str, ...],
    playable_ids: tuple[str, ...],
    rejected_ids: tuple[str, ...],
) -> ConservationCheckResult:
    """Verify exact disjoint partition: recalled == playable U rejected, playable & rejected == {}."""
    recalled_set = set(recalled_ids)
    playable_set = set(playable_ids)
    rejected_set = set(rejected_ids)

    overlap = sorted(playable_set & rejected_set)
    seen_union = playable_set | rejected_set
    missing = sorted(recalled_set - seen_union)
    extra = sorted(seen_union - recalled_set)

    # Also detect duplicate entries within playable or rejected lists
    dup_playable = len(playable_ids) != len(playable_set)
    dup_rejected = len(rejected_ids) != len(rejected_set)
    if dup_playable or dup_rejected:
        seen_all: set[str] = set()
        for sid in list(playable_ids) + list(rejected_ids):
            if sid in seen_all and sid not in overlap:
                overlap.append(sid)
            seen_all.add(sid)
        overlap = sorted(set(overlap))

    conserved = (
        not overlap
        and not missing
        and not extra
        and (len(playable_ids) + len(rejected_ids) == len(recalled_set))
    )
    return ConservationCheckResult(
        recalled_count=len(recalled_set),
        playable_count=len(playable_set),
        rejected_count=len(rejected_set),
        missing_ids=tuple(missing),
        duplicate_or_overlap_ids=tuple(overlap),
        extra_ids=tuple(extra),
        conserved=conserved,
    )


class ConservationLedgerBuilder:
    """Constructs tamper-evident recall and rejection conservation ledgers."""

    def build_record(
        self,
        query: DriverRecallQuery,
        recall_bundle: RecallChannelBundle,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
        compat_batch: ConnectorCompatBatch,
        eta_batch: ChargingEtaBatch,
        created_at: int | None = None,
    ) -> RecallLedgerRecord:
        """Attribute every recalled station to either playable output or one rejection stage."""
        recalled_ids = tuple(sorted(set(recall_bundle.unique_station_ids)))
        playable_ids = tuple(rec.station_id for rec in eta_batch.recommendations)
        playable_set = set(playable_ids)
        guard_report = eta_batch.full_window_report
        guard_verdicts = guard_report.verdicts if guard_report is not None else {}

        rejected_tickets: list[RejectedStationTicket] = []
        breakdown: dict[str, int] = {stage: 0 for stage in KNOWN_REJECTION_STAGES}

        for sid in recalled_ids:
            if sid in playable_set:
                continue

            # Stage 1: point-in-time hard fault barrier (includes high-risk power-cut faults).
            fault_v = fault_snapshot.verdicts.get(sid)
            if fault_v is not None and fault_v.blocked:
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage="FAULT_BARRIER",
                    reason_code=fault_v.winning_action,
                    detail=fault_v.reason,
                    epoch_ref=fault_snapshot.fault_epoch,
                )
                rejected_tickets.append(ticket)
                breakdown["FAULT_BARRIER"] += 1
                continue

            # Stage 2: point-in-time peak-load feeder throttle.
            throttle_v = throttle_snapshot.verdicts.get(sid)
            if throttle_v is not None and throttle_v.throttled:
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage="GRID_THROTTLE",
                    reason_code=throttle_v.tariff_band,
                    detail=throttle_v.reason,
                    epoch_ref=throttle_snapshot.throttle_epoch,
                )
                rejected_tickets.append(ticket)
                breakdown["GRID_THROTTLE"] += 1
                continue

            # Stage 3: full-window guard (arrival -> full-charge) adjudicated inside M6.
            guard_v = guard_verdicts.get(sid)
            if guard_v is not None and guard_v.availability_tier == "EXCLUDED_FULL_WINDOW":
                stage, epoch_ref = self._guard_stage_and_epoch(
                    guard_v.decision_code,
                    fault_snapshot,
                    throttle_snapshot,
                )
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage=stage,
                    reason_code=guard_v.decision_code,
                    detail=guard_v.reason,
                    epoch_ref=epoch_ref,
                )
                rejected_tickets.append(ticket)
                breakdown[stage] += 1
                continue

            # Stage 4: connector OOD / hardware compatibility gate.
            compat_v = compat_batch.verdicts.get(sid)
            if compat_v is not None and not compat_v.compatible:
                stage = "CONNECTOR_OOD" if compat_v.ood_rejected else "CONNECTOR_INCOMPATIBLE"
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage=stage,
                    reason_code=compat_v.decision_code,
                    detail=compat_v.reason,
                    epoch_ref=fault_snapshot.fault_epoch,
                )
                rejected_tickets.append(ticket)
                breakdown[stage] += 1
                continue

            # Fallback attribution if excluded by missing catalog metadata
            ticket = RejectedStationTicket(
                station_id=sid,
                rejection_stage="CONNECTOR_INCOMPATIBLE",
                reason_code="UPSTREAM_EXCLUDED",
                detail="excluded_before_eta_ranking",
                epoch_ref=fault_snapshot.fault_epoch,
            )
            rejected_tickets.append(ticket)
            breakdown["CONNECTOR_INCOMPATIBLE"] += 1

        rejected_ids = tuple(t.station_id for t in rejected_tickets)
        conservation = verify_candidate_conservation(
            recalled_ids=recalled_ids,
            playable_ids=playable_ids,
            rejected_ids=rejected_ids,
        )
        now_ts = int(time.time()) if created_at is None else int(created_at)
        idempotency_key = build_pipeline_idempotency_key(
            query=query,
            recalled_ids=recalled_ids,
            playable_ids=playable_ids,
            rejected_tickets=tuple(rejected_tickets),
            fault_epoch=fault_snapshot.fault_epoch,
            throttle_epoch=throttle_snapshot.throttle_epoch,
            fault_digest=fault_snapshot.fault_digest,
            throttle_digest=throttle_snapshot.throttle_digest,
        )
        # Deterministic ledger id derived from the idempotency key keeps retries identical.
        ledger_id = f"LDG-{query.query_id}-{idempotency_key[:12].upper()}"

        checksum_material = {
            "ledger_id": ledger_id,
            "idempotency_key": idempotency_key,
            "query_id": query.query_id,
            "fault_epoch": fault_snapshot.fault_epoch,
            "throttle_epoch": throttle_snapshot.throttle_epoch,
            "fault_digest": fault_snapshot.fault_digest,
            "throttle_digest": throttle_snapshot.throttle_digest,
            "recalled": list(recalled_ids),
            "playable": list(playable_ids),
            "rejected": [t.to_dict() for t in rejected_tickets],
            "conserved": conservation.conserved,
        }
        checksum = compute_stable_digest(checksum_material)[:24]

        return RecallLedgerRecord(
            ledger_id=ledger_id,
            query_id=query.query_id,
            driver_id=query.driver_id,
            query_ts=query.query_ts,
            created_at=now_ts,
            fault_epoch=fault_snapshot.fault_epoch,
            throttle_epoch=throttle_snapshot.throttle_epoch,
            fault_digest=fault_snapshot.fault_digest,
            throttle_digest=throttle_snapshot.throttle_digest,
            recalled_station_ids=recalled_ids,
            playable_station_ids=playable_ids,
            rejected_tickets=tuple(rejected_tickets),
            rejection_breakdown=breakdown,
            conservation=conservation,
            record_checksum=checksum,
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _guard_stage_and_epoch(
        decision_code: str,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
    ) -> tuple[str, int]:
        """Map a full-window guard decision code to its unique ledger rejection stage."""
        if decision_code in (
            "HIGH_RISK_POWER_CUT_FAULT",
            "FULL_WINDOW_MAINTENANCE_FAULT",
            "FULL_WINDOW_HARD_FAULT",
        ):
            return "FULL_WINDOW_FAULT", fault_snapshot.fault_epoch
        if decision_code == "FULL_WINDOW_PEAK_LOAD_THROTTLE":
            return "FULL_WINDOW_THROTTLE", throttle_snapshot.throttle_epoch
        # RANGE_UNREACHABLE and any future guard code fall back to the range stage.
        return "RANGE_UNREACHABLE", fault_snapshot.fault_epoch
