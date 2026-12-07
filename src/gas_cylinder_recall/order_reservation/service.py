"""Public service facade for multi-cylinder order complete-set reservation (M8).

Coordinates M1 decoding (optional raw-query lines), M4 hydrotest/hazmat gate,
the pure allocation engine and the shared SQLite WAL store. The service holds
one process-local re-entrant lock so in-process callers never race; the
partial-unique index on ``cylinder_reservation_items`` is the cross-process
hard guarantee that two purchases can never hold the same cylinder.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gas_cylinder_recall.core.gas_wal_store import (
    CylinderAlreadyReservedError,
    GasWalStore,
    atomic_write_json,
    compute_canonical_hash,
    utc_now_iso,
)
from gas_cylinder_recall.gas_grade_decoder.service import GasGradeDecoderService
from gas_cylinder_recall.hydrotest_hazmat_gate.service import HydrotestHazmatGateService
from gas_cylinder_recall.order_reservation.allocation import (
    PLAN_KIND_CROSS,
    PLAN_KIND_HOME,
    PLAN_KIND_WAIT,
    build_line_diagnostics,
    build_sourcing_plans,
    choose_sourcing_decision,
    parse_utc_timestamp,
)
from gas_cylinder_recall.order_reservation.contracts import (
    STATUS_AWAIT_WAIT,
    STATUS_INCOMPLETE,
    STATUS_RACE_LOST,
    STATUS_RESERVED_COMPLETE,
    OrderLineRequest,
    OrderValidationError,
    PurchaseOrderRequest,
    ReplenishmentOffer,
    ReservationItemReceipt,
    ReservationReceipt,
    SourcingPolicy,
    SubstitutionConsent,
)


def order_from_dict(
    payload: dict[str, Any],
    decoder: GasGradeDecoderService | None = None,
) -> PurchaseOrderRequest:
    """Parse an order JSON payload; canonical line fields may be derived from raw_query."""
    if not isinstance(payload, dict):
        raise OrderValidationError("ORDER_PAYLOAD_MUST_BE_OBJECT")
    order_id = str(payload.get("order_id", "")).strip()
    if not order_id:
        raise OrderValidationError("ORDER_ID_REQUIRED")
    home_depot = str(payload.get("home_depot_code", "")).strip()
    if not home_depot:
        raise OrderValidationError(f"HOME_DEPOT_REQUIRED: order {order_id}")
    evaluation_ts = str(payload.get("evaluation_ts", "")).strip() or utc_now_iso()
    try:
        parse_utc_timestamp(evaluation_ts)
    except ValueError as exc:
        raise OrderValidationError(f"INVALID_EVALUATION_TS: {evaluation_ts!r}") from exc

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise OrderValidationError(f"ORDER_LINES_REQUIRED: order {order_id} has no lines")

    lines: list[OrderLineRequest] = []
    for index, raw_line in enumerate(raw_lines, start=1):
        if not isinstance(raw_line, dict):
            raise OrderValidationError(f"LINE_MUST_BE_OBJECT at index {index}")
        line_id = str(raw_line.get("line_id", f"L{index}")).strip() or f"L{index}"
        species = str(raw_line.get("species_code", "")).strip()
        purity = str(raw_line.get("purity_code", "")).strip()
        volume = str(raw_line.get("volume_code", "")).strip()
        valve = str(raw_line.get("valve_code", "")).strip()
        raw_query = str(raw_line.get("raw_query", ""))
        if decoder is not None and raw_query and not (species and purity and volume and valve):
            attrs = decoder.decode_text_attributes(raw_query)
            species = species or attrs["species_code"]
            purity = purity or attrs["purity_code"]
            volume = volume or attrs["volume_code"]
            valve = valve or attrs["valve_code"]
        if not species or species == "UNKNOWN":
            raise OrderValidationError(f"LINE_SPECIES_REQUIRED: order {order_id} line {line_id}")
        if not valve or valve == "UNSPECIFIED":
            raise OrderValidationError(f"LINE_VALVE_REQUIRED: order {order_id} line {line_id}")
        quantity = int(raw_line.get("quantity", 1) or 1)
        if quantity < 1:
            raise OrderValidationError(f"LINE_QUANTITY_POSITIVE: order {order_id} line {line_id}")
        consent_data = raw_line.get("consent")
        consent = SubstitutionConsent.from_dict(consent_data) if isinstance(consent_data, dict) else None
        lines.append(
            OrderLineRequest(
                line_id=line_id,
                species_code=species,
                purity_code=purity or "UNSPECIFIED",
                volume_code=volume or "UNSPECIFIED",
                valve_code=valve,
                requested_pressure_mpa=float(raw_line.get("requested_pressure_mpa", 15.0) or 15.0),
                quantity=quantity,
                preferred_depot_code=str(raw_line.get("preferred_depot_code", "")).strip(),
                allow_high_purity_substitution=bool(
                    raw_line.get("allow_high_purity_substitution", False)
                ),
                consent=consent,
                raw_query=raw_query,
                batch_homogeneous_required=bool(
                    raw_line.get("batch_homogeneous_required", False)
                ),
            )
        )

    offers: list[ReplenishmentOffer] = []
    for raw_offer in payload.get("replenishment_offers", []) or []:
        if not isinstance(raw_offer, dict):
            raise OrderValidationError("REPLENISHMENT_OFFER_MUST_BE_OBJECT")
        offers.append(ReplenishmentOffer.from_dict(raw_offer))

    mode = str(payload.get("decision_mode", "")).strip()
    if mode:
        SourcingPolicy.from_dict({"decision_mode": mode})  # validates mode early

    return PurchaseOrderRequest(
        order_id=order_id,
        purchaser_id=str(payload.get("purchaser_id", "")).strip(),
        home_depot_code=home_depot,
        evaluation_ts=evaluation_ts,
        lines=tuple(lines),
        replenishment_offers=tuple(offers),
        decision_mode=mode.upper(),
        idempotency_key=str(payload.get("idempotency_key", "")).strip(),
        note=str(payload.get("note", "")),
    )


class OrderReservationService:
    """Reserve complete multi-bottle order sets with receipts and WAL audit."""

    def __init__(
        self,
        catalog: dict[str, Any],
        gate: HydrotestHazmatGateService,
        store: GasWalStore,
        decoder: GasGradeDecoderService | None = None,
        policy: SourcingPolicy | None = None,
    ) -> None:
        self._catalog = catalog
        self._gate = gate
        self._store = store
        self._decoder = decoder
        self._policy = policy or SourcingPolicy()
        self._lock = threading.RLock()

    @property
    def policy(self) -> SourcingPolicy:
        """Return the active sourcing trade-off policy."""
        return self._policy

    def update_policy(self, policy: SourcingPolicy) -> None:
        """Replace the default sourcing policy (config reload)."""
        self._policy = policy

    def active_reserved_cylinder_ids(self) -> set[str]:
        """Return cylinder ids currently held by ACTIVE reservations."""
        return self._store.get_active_reserved_cylinder_ids()

    def reserve_order(
        self,
        order: PurchaseOrderRequest | dict[str, Any],
        expected_config_hash: str | None = None,
    ) -> ReservationReceipt:
        """Adjudicate and (only when the whole set is legal and complete) reserve an order."""
        parsed = order if isinstance(order, PurchaseOrderRequest) else order_from_dict(order, self._decoder)
        with self._lock:
            return self._reserve_locked(parsed, expected_config_hash)

    # Convenience aliases for callers using procurement/recall vocabulary.
    def reserve(self, order: PurchaseOrderRequest | dict[str, Any], **kwargs: Any) -> ReservationReceipt:
        """Alias of :meth:`reserve_order`."""
        return self.reserve_order(order, **kwargs)

    def place_order(self, order: PurchaseOrderRequest | dict[str, Any], **kwargs: Any) -> ReservationReceipt:
        """Alias of :meth:`reserve_order`."""
        return self.reserve_order(order, **kwargs)

    def create_reservation(self, order: PurchaseOrderRequest | dict[str, Any], **kwargs: Any) -> ReservationReceipt:
        """Alias of :meth:`reserve_order`."""
        return self.reserve_order(order, **kwargs)

    def release_order(
        self,
        order_id: str = "",
        receipt_id: str = "",
        reason: str = "purchaser_cancel",
        actor: str = "api-operator",
    ) -> dict[str, Any]:
        """Release an order's active reservations, returning cylinders to the pool."""
        released = self._store.release_order_reservation(
            order_id=order_id,
            receipt_id=receipt_id,
            reason=reason,
            actor=actor,
        )
        return {"order_id": order_id, "receipt_id": receipt_id, "released_count": released}

    def recent_receipts(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch recent reservation receipts from the WAL store."""
        return self._store.fetch_recent_reservation_receipts(limit=limit)

    def list_active_items(self, order_id: str = "") -> list[dict[str, Any]]:
        """List active reservation item rows for ledger reconciliation."""
        return self._store.list_reservation_items(order_id=order_id, active_only=True)

    def export_snapshot(self, output_path: str | Path, limit: int = 100) -> dict[str, Any]:
        """Atomically export reservation receipts to a JSON ledger snapshot."""
        receipts = self._store.fetch_recent_reservation_receipts(limit=limit)
        payload = {
            "schema_version": "1.0",
            "exported_at": utc_now_iso(),
            "reservation_receipt_count": len(receipts),
            "active_reservation_count": self._store.count_active_reservations(),
            "receipts": receipts,
        }
        dest = atomic_write_json(output_path, payload)
        return {
            "output_path": str(dest),
            "receipt_count": len(receipts),
            "active_reservation_count": payload["active_reservation_count"],
            "export_sha256": compute_canonical_hash(payload),
        }

    # ------------------------------------------------------------------
    # Internal adjudication
    # ------------------------------------------------------------------

    def _reserve_locked(
        self,
        order: PurchaseOrderRequest,
        expected_config_hash: str | None,
    ) -> ReservationReceipt:
        # Idempotent retry: same key returns the original receipt without double booking.
        if order.idempotency_key:
            existing = self._store.fetch_receipt_by_idempotency_key(order.idempotency_key)
            if existing is not None:
                return ReservationReceipt.from_dict(existing)

        policy = self._policy.with_mode(order.decision_mode) if order.decision_mode else self._policy
        reserved_ids = self._store.get_active_reserved_cylinder_ids()

        batch = self._gate.evaluate_batch(
            list(self._catalog.values()),
            query_ts=order.evaluation_ts,
            expected_config_hash=expected_config_hash,
        )
        verdicts = batch.verdicts
        config_hash = batch.config_hash
        rule_version = batch.rule_version

        home_plan, cross_plan, wait_plan = build_sourcing_plans(
            order=order,
            catalog=self._catalog,
            verdicts=verdicts,
            reserved_ids=reserved_ids,
            policy=policy,
        )
        decision = choose_sourcing_decision(order, policy, home_plan, cross_plan, wait_plan)
        diagnostics = build_line_diagnostics(
            order=order,
            catalog=self._catalog,
            verdicts=verdicts,
            reserved_ids=reserved_ids,
            policy=policy,
        )
        options = (home_plan.to_dict(), cross_plan.to_dict(), wait_plan.to_dict())
        reserved_at = utc_now_iso()
        expires_at = (
            datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=policy.reservation_ttl_hours)
        ).isoformat().replace("+00:00", "Z")

        if decision.chosen_kind in (PLAN_KIND_HOME, PLAN_KIND_CROSS) and decision.plan is not None:
            receipt = self._build_reserved_receipt(
                order=order,
                plan=decision.plan,
                rationale=decision.rationale,
                diagnostics=diagnostics,
                options=options,
                policy=policy,
                config_hash=config_hash,
                rule_version=rule_version,
                reserved_at=reserved_at,
                expires_at=expires_at,
            )
            try:
                self._store.commit_reservation_receipt(receipt.to_dict(), [item.to_dict() for item in receipt.items])
                return receipt
            except CylinderAlreadyReservedError:
                # Cross-process race: refresh the active set and replan once under the lock.
                return self._replan_after_race(
                    order=order,
                    expected_config_hash=expected_config_hash,
                    policy=policy,
                    config_hash=config_hash,
                    rule_version=rule_version,
                    diagnostics=diagnostics,
                    options=options,
                    reserved_at=reserved_at,
                    expires_at=expires_at,
                )

        # Non-granted adjudication: wait for replenishment or incomplete set.
        if decision.chosen_kind == PLAN_KIND_WAIT and decision.plan is not None:
            status = STATUS_AWAIT_WAIT
            mode_code = decision.plan.mode_code
            rationale = decision.rationale
        else:
            status = STATUS_INCOMPLETE
            mode_code = ""
            rationale = decision.rationale or ("NO_COMPLETE_SET",)

        receipt = ReservationReceipt(
            receipt_id=f"RSV-{order.order_id}-{uuid.uuid4().hex[:12]}",
            order_id=order.order_id,
            purchaser_id=order.purchaser_id,
            status_code=status,
            decision_mode=mode_code,
            decision_rationale=tuple(rationale),
            evaluation_ts=order.evaluation_ts,
            reserved_at=reserved_at,
            expires_at="",
            config_hash=config_hash,
            rule_version=rule_version,
            total_bottles_required=order.total_bottles,
            reserved_bottle_count=0,
            items=(),
            line_diagnostics=diagnostics,
            sourcing_options=options,
            policy_snapshot=policy.to_dict(),
            idempotency_key=order.idempotency_key,
            note=order.note,
        )
        self._store.save_reservation_receipt(receipt.to_dict())
        return receipt

    def _replan_after_race(
        self,
        order: PurchaseOrderRequest,
        expected_config_hash: str | None,
        policy: SourcingPolicy,
        config_hash: str,
        rule_version: int,
        diagnostics: tuple[dict[str, Any], ...],
        options: tuple[dict[str, Any], ...],
        reserved_at: str,
        expires_at: str,
    ) -> ReservationReceipt:
        """Re-run planning with the freshest reservation set after a commit clash."""
        reserved_ids = self._store.get_active_reserved_cylinder_ids()
        batch = self._gate.evaluate_batch(
            list(self._catalog.values()),
            query_ts=order.evaluation_ts,
            expected_config_hash=expected_config_hash,
        )
        home_plan, cross_plan, wait_plan = build_sourcing_plans(
            order=order,
            catalog=self._catalog,
            verdicts=batch.verdicts,
            reserved_ids=reserved_ids,
            policy=policy,
        )
        decision = choose_sourcing_decision(order, policy, home_plan, cross_plan, wait_plan)
        fresh_options = (home_plan.to_dict(), cross_plan.to_dict(), wait_plan.to_dict())
        fresh_diagnostics = build_line_diagnostics(
            order=order,
            catalog=self._catalog,
            verdicts=batch.verdicts,
            reserved_ids=reserved_ids,
            policy=policy,
        )
        if decision.chosen_kind in (PLAN_KIND_HOME, PLAN_KIND_CROSS) and decision.plan is not None:
            receipt = self._build_reserved_receipt(
                order=order,
                plan=decision.plan,
                rationale=decision.rationale + ("CONCURRENT_RESERVATION_CONFLICT_REPLANNED",),
                diagnostics=fresh_diagnostics,
                options=fresh_options,
                policy=policy,
                config_hash=batch.config_hash or config_hash,
                rule_version=batch.rule_version or rule_version,
                reserved_at=reserved_at,
                expires_at=expires_at,
            )
            try:
                self._store.commit_reservation_receipt(
                    receipt.to_dict(), [item.to_dict() for item in receipt.items]
                )
                return receipt
            except CylinderAlreadyReservedError:
                pass

        status = STATUS_RACE_LOST if decision.chosen_kind in (PLAN_KIND_HOME, PLAN_KIND_CROSS) else (
            STATUS_AWAIT_WAIT if decision.chosen_kind == PLAN_KIND_WAIT else STATUS_INCOMPLETE
        )
        receipt = ReservationReceipt(
            receipt_id=f"RSV-{order.order_id}-{uuid.uuid4().hex[:12]}",
            order_id=order.order_id,
            purchaser_id=order.purchaser_id,
            status_code=status,
            decision_mode=decision.plan.mode_code if decision.plan is not None else "",
            decision_rationale=decision.rationale
            + ("CONCURRENT_RESERVATION_CONFLICT_UNRESOLVED",),
            evaluation_ts=order.evaluation_ts,
            reserved_at=reserved_at,
            expires_at="",
            config_hash=batch.config_hash or config_hash,
            rule_version=batch.rule_version or rule_version,
            total_bottles_required=order.total_bottles,
            reserved_bottle_count=0,
            items=(),
            line_diagnostics=fresh_diagnostics,
            sourcing_options=fresh_options,
            policy_snapshot=policy.to_dict(),
            idempotency_key=order.idempotency_key,
            note=order.note,
        )
        self._store.save_reservation_receipt(receipt.to_dict())
        return receipt

    def _build_reserved_receipt(
        self,
        order: PurchaseOrderRequest,
        plan: Any,
        rationale: tuple[str, ...],
        diagnostics: tuple[dict[str, Any], ...],
        options: tuple[dict[str, Any], ...],
        policy: SourcingPolicy,
        config_hash: str,
        rule_version: int,
        reserved_at: str,
        expires_at: str,
    ) -> ReservationReceipt:
        """Construct the granted receipt and its per-bottle ledger item rows."""
        receipt_id = f"RSV-{order.order_id}-{uuid.uuid4().hex[:12]}"
        items: list[ReservationItemReceipt] = []
        for assignment in plan.assignments:
            node = assignment.node
            line = next(ln for ln in order.lines if ln.line_id == assignment.line_id)
            requested_spec = {
                "species_code": line.species_code,
                "purity_code": line.purity_code,
                "volume_code": line.volume_code,
                "valve_code": line.valve_code,
                "requested_pressure_mpa": line.requested_pressure_mpa,
            }
            actual_spec = {
                "species_code": node.species_code,
                "purity_code": node.purity_code,
                "volume_code": node.volume_code,
                "valve_code": node.valve_code,
                "working_pressure_mpa": node.pressure_mpa,
            }
            gate = {
                "deliverable": True,
                "reason_codes": list(node.gate_reasons) or ["COMPLIANT_DELIVERABLE"],
                "matched_rule_ids": list(node.matched_rule_ids),
                "config_hash": node.config_hash or config_hash,
                "rule_version": node.rule_version or rule_version,
            }
            items.append(
                ReservationItemReceipt(
                    receipt_id=receipt_id,
                    order_id=order.order_id,
                    line_id=assignment.line_id,
                    cylinder_id=node.cylinder_id,
                    source_depot_code=node.depot_code,
                    lot_code=node.lot_code,
                    sourcing_mode=plan.mode_code,
                    requested_spec=requested_spec,
                    actual_spec=actual_spec,
                    substitution=dict(assignment.substitution),
                    gate=gate,
                    config_hash=config_hash,
                    rule_version=rule_version,
                    reserved_at=reserved_at,
                    expires_at=expires_at,
                )
            )
        return ReservationReceipt(
            receipt_id=receipt_id,
            order_id=order.order_id,
            purchaser_id=order.purchaser_id,
            status_code=STATUS_RESERVED_COMPLETE,
            decision_mode=plan.mode_code,
            decision_rationale=tuple(rationale),
            evaluation_ts=order.evaluation_ts,
            reserved_at=reserved_at,
            expires_at=expires_at,
            config_hash=config_hash,
            rule_version=rule_version,
            total_bottles_required=order.total_bottles,
            reserved_bottle_count=len(items),
            items=tuple(items),
            line_diagnostics=diagnostics,
            sourcing_options=options,
            policy_snapshot=policy.to_dict(),
            idempotency_key=order.idempotency_key,
            note=order.note,
        )
