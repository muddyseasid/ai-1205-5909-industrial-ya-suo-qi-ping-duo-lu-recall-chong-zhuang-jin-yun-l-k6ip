"""Contracts for multi-cylinder procurement order complete-set reservation (M8).

The interface turns a multi-line procurement order into either an atomic
``RESERVED_COMPLETE_SET`` receipt (every bottle gate-passed, spec-legal and
unreserved) or an explicit non-reservation adjudication (waiting for
same-lot replenishment or an incomplete set). Every granted receipt carries
the source depot, lot/batch and substitution spec of each bottle for ledger
reconciliation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Receipt / decision status codes
# ---------------------------------------------------------------------------

STATUS_RESERVED_COMPLETE = "RESERVED_COMPLETE_SET"
STATUS_AWAIT_WAIT = "AWAITING_SAME_LOT_REPLENISHMENT"
STATUS_INCOMPLETE = "ORDER_NOT_RESERVED_INCOMPLETE"
STATUS_RACE_LOST = "ORDER_RESERVATION_RACE_LOST"

# Sourcing plan / decision mode codes returned in receipts.
MODE_HOME_SINGLE_LOT = "HOME_SINGLE_LOT"
MODE_HOME_MULTI_LOT = "HOME_MULTI_LOT"
MODE_CROSS_DEPOT = "CROSS_DEPOT_MULTI_LOT"
MODE_WAIT_SAME_LOT = "WAIT_SAME_LOT_REPLENISHMENT"

# Configurable trade-off policy modes.
POLICY_BALANCED = "BALANCED"
POLICY_EARLIEST_DELIVERY = "EARLIEST_DELIVERY"
POLICY_MIN_PURGE_COST = "MIN_PURGE_COST"
POLICY_HOME_ONLY = "HOME_ONLY"
VALID_POLICY_MODES = frozenset(
    {POLICY_BALANCED, POLICY_EARLIEST_DELIVERY, POLICY_MIN_PURGE_COST, POLICY_HOME_ONLY}
)

# Exclusion / diagnostic reason codes (Chinese business rules mapped to stable codes).
REASON_SPECIES_MISMATCH = "SPECIES_MISMATCH"
REASON_VALVE_HETEROGENEOUS = "HETEROGENEOUS_VALVE_REJECTED"
REASON_VOLUME_MISMATCH = "VOLUME_MISMATCH"
REASON_PRESSURE_INSUFFICIENT = "WORKING_PRESSURE_RATING_INSUFFICIENT"
REASON_LOW_PURITY = "LOW_PURITY_CYLINDER_REJECTED"
REASON_UPGRADE_NO_CONSENT = "HIGH_PURITY_SUBSTITUTION_CONSENT_REQUIRED"
REASON_CONSENT_INVALID = "SUBSTITUTION_CONSENT_INVALID"
REASON_PURITY_INCOMPARABLE = "PURITY_SPEC_INCOMPARABLE"
REASON_GATE_BLOCKED = "GATE_COMPLIANCE_BLOCKED"
REASON_GATE_VERDICT_MISSING = "GATE_VERDICT_MISSING"
REASON_ALREADY_RESERVED = "CYLINDER_ALREADY_RESERVED"

# Decision rationale codes explaining the 本仓等待补货 vs 跨仓跨批取舍.
RATIONALE_HOME_SET_COMPLETE = "HOME_DEPOT_COMPLETE_SET_RESERVED"
RATIONALE_IMMEDIATE_ONLY = "IMMEDIATE_COMPLETE_SET_NO_WAIT_OPTION"
RATIONALE_CROSS_EARLY = "CROSS_DEPOT_EARLY_DELIVERY_SELECTED"
RATIONALE_WAIT_PURGE_SAVING = "SAME_LOT_REPLENISHMENT_PURGE_SAVING_WITHIN_LEAD_TOLERANCE"
RATIONALE_WAIT_ONLY_VIABLE = "SAME_LOT_REPLENISHMENT_ONLY_VIABLE_PLAN"
RATIONALE_WAIT_BEYOND_WINDOW = "REPLENISH_ETA_BEYOND_MAX_WAIT_EARLY_DELIVERY_WINS"
RATIONALE_CROSS_GAP_EXCEEDS = "CROSS_DEPOT_DELIVERY_ADVANTAGE_EXCEEDS_LEAD_TOLERANCE"
RATIONALE_EARLIEST_MODE = "EARLIEST_DELIVERY_POLICY_FORCES_IMMEDIATE_RESERVATION"
RATIONALE_MIN_PURGE_WAIT = "MIN_PURGE_COST_POLICY_SELECTS_SAME_LOT_WAIT"
RATIONALE_MIN_PURGE_IMMEDIATE = "MIN_PURGE_COST_POLICY_SELECTS_BEST_IMMEDIATE_SET"
RATIONALE_HOME_ONLY_IMMEDIATE = "HOME_ONLY_POLICY_RESERVES_LOCAL_SET"
RATIONALE_HOME_ONLY_WAIT = "HOME_ONLY_POLICY_WAITS_FOR_LOCAL_REPLENISHMENT"
RATIONALE_NO_COMPLETE_SET = "NO_COMPLETE_SET_ACROSS_ALL_SOURCING_OPTIONS"
RATIONALE_RACE_REPLAN = "CONCURRENT_RESERVATION_CONFLICT_REPLANNED"
RATIONALE_RACE_LOST = "CONCURRENT_RESERVATION_CONFLICT_UNRESOLVED"


class OrderValidationError(ValueError):
    """Raised when an order payload fails structural validation."""


@dataclass(frozen=True)
class SubstitutionConsent:
    """Explicit purchaser permission artifact for a high-purity substitution."""

    purchaser_id: str
    consent_id: str
    granted_at_ts: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize consent to JSON-safe dictionary."""
        return {
            "purchaser_id": self.purchaser_id,
            "consent_id": self.consent_id,
            "granted_at_ts": self.granted_at_ts,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SubstitutionConsent":
        """Build consent from a JSON dictionary."""
        return cls(
            purchaser_id=str(data.get("purchaser_id", "")),
            consent_id=str(data.get("consent_id", "")),
            granted_at_ts=str(data.get("granted_at_ts", "")),
            note=str(data.get("note", "")),
        )

    def is_valid_for(self, purchaser_id: str) -> bool:
        """A consent is explicit only when id/grant time exist and match the order purchaser."""
        return (
            bool(self.consent_id.strip())
            and bool(self.granted_at_ts.strip())
            and self.purchaser_id.strip() == purchaser_id.strip()
        )


@dataclass(frozen=True)
class OrderLineRequest:
    """One procurement line: a canonical gas spec plus requested bottle quantity."""

    line_id: str
    species_code: str
    purity_code: str
    volume_code: str
    valve_code: str
    requested_pressure_mpa: float = 15.0
    quantity: int = 1
    preferred_depot_code: str = ""
    allow_high_purity_substitution: bool = False
    consent: SubstitutionConsent | None = None
    raw_query: str = ""
    batch_homogeneous_required: bool = False

    def effective_home_depot(self, order_home_depot: str) -> str:
        """Return the line's 本仓, falling back to the order-level home depot."""
        return self.preferred_depot_code.strip() or order_home_depot.strip()

    def to_dict(self) -> dict[str, Any]:
        """Serialize line to JSON-safe dictionary."""
        return {
            "line_id": self.line_id,
            "species_code": self.species_code,
            "purity_code": self.purity_code,
            "volume_code": self.volume_code,
            "valve_code": self.valve_code,
            "requested_pressure_mpa": self.requested_pressure_mpa,
            "quantity": self.quantity,
            "preferred_depot_code": self.preferred_depot_code,
            "allow_high_purity_substitution": self.allow_high_purity_substitution,
            "consent": self.consent.to_dict() if self.consent is not None else None,
            "raw_query": self.raw_query,
            "batch_homogeneous_required": self.batch_homogeneous_required,
        }


@dataclass(frozen=True)
class ReplenishmentOffer:
    """Future same-batch replenishment offer used by the wait-for-batch plan."""

    offer_id: str
    depot_code: str
    lot_code: str
    species_code: str
    purity_code: str
    volume_code: str
    valve_code: str
    eta_ts: str
    quantity: int = 1
    requested_pressure_mpa: float = 15.0
    same_lot_code: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize offer to JSON-safe dictionary."""
        return {
            "offer_id": self.offer_id,
            "depot_code": self.depot_code,
            "lot_code": self.lot_code,
            "species_code": self.species_code,
            "purity_code": self.purity_code,
            "volume_code": self.volume_code,
            "valve_code": self.valve_code,
            "eta_ts": self.eta_ts,
            "quantity": self.quantity,
            "requested_pressure_mpa": self.requested_pressure_mpa,
            "same_lot_code": self.same_lot_code,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReplenishmentOffer":
        """Build offer from a JSON dictionary."""
        return cls(
            offer_id=str(data["offer_id"]),
            depot_code=str(data["depot_code"]),
            lot_code=str(data["lot_code"]),
            species_code=str(data["species_code"]),
            purity_code=str(data["purity_code"]),
            volume_code=str(data["volume_code"]),
            valve_code=str(data["valve_code"]),
            eta_ts=str(data.get("eta_ts", "")),
            quantity=max(1, int(data.get("quantity", 1))),
            requested_pressure_mpa=float(data.get("requested_pressure_mpa", 15.0) or 15.0),
            same_lot_code=str(data.get("same_lot_code", "")),
            note=str(data.get("note", "")),
        )


@dataclass(frozen=True)
class PurchaseOrderRequest:
    """A multi-bottle procurement order evaluated at one UTC timestamp."""

    order_id: str
    purchaser_id: str
    home_depot_code: str
    evaluation_ts: str
    lines: tuple[OrderLineRequest, ...]
    replenishment_offers: tuple[ReplenishmentOffer, ...] = field(default_factory=tuple)
    decision_mode: str = ""
    idempotency_key: str = ""
    note: str = ""

    @property
    def total_bottles(self) -> int:
        """Sum of all line quantities."""
        return sum(max(1, line.quantity) for line in self.lines)

    def to_dict(self) -> dict[str, Any]:
        """Serialize order to JSON-safe dictionary."""
        return {
            "order_id": self.order_id,
            "purchaser_id": self.purchaser_id,
            "home_depot_code": self.home_depot_code,
            "evaluation_ts": self.evaluation_ts,
            "lines": [line.to_dict() for line in self.lines],
            "replenishment_offers": [offer.to_dict() for offer in self.replenishment_offers],
            "decision_mode": self.decision_mode,
            "idempotency_key": self.idempotency_key,
            "note": self.note,
        }


@dataclass(frozen=True)
class SourcingPolicy:
    """Deterministic trade-off parameters for wait-for-batch vs cross-depot sourcing."""

    decision_mode: str = POLICY_BALANCED
    reservation_ttl_hours: float = 24.0
    home_delivery_hours: float = 4.0
    cross_depot_transit_hours: float = 24.0
    depot_transit_hours: dict[str, float] = field(default_factory=dict)
    wait_max_hours: float = 72.0
    cross_earlier_threshold_hours: float = 24.0
    purge_cost_per_changeover: float = 120.0
    transport_cost_per_cross_shipment: float = 80.0
    high_purity_substitution_penalty: float = 100.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SourcingPolicy":
        """Build policy from a JSON config dictionary with safe defaults."""
        data = data or {}
        mode = str(data.get("decision_mode", POLICY_BALANCED)).upper()
        if mode not in VALID_POLICY_MODES:
            raise OrderValidationError(
                f"INVALID_SOURCING_MODE: {mode!r} not in {sorted(VALID_POLICY_MODES)}"
            )
        depot_hours = {
            str(k): float(v) for k, v in dict(data.get("depot_transit_hours", {})).items()
        }
        return cls(
            decision_mode=mode,
            reservation_ttl_hours=float(data.get("reservation_ttl_hours", 24.0)),
            home_delivery_hours=float(data.get("home_delivery_hours", 4.0)),
            cross_depot_transit_hours=float(data.get("cross_depot_transit_hours", 24.0)),
            depot_transit_hours=depot_hours,
            wait_max_hours=float(data.get("wait_max_hours", 72.0)),
            cross_earlier_threshold_hours=float(data.get("cross_earlier_threshold_hours", 24.0)),
            purge_cost_per_changeover=float(data.get("purge_cost_per_changeover", 120.0)),
            transport_cost_per_cross_shipment=float(
                data.get("transport_cost_per_cross_shipment", 80.0)
            ),
            high_purity_substitution_penalty=float(
                data.get("high_purity_substitution_penalty", 100.0)
            ),
        )

    def with_mode(self, mode: str) -> "SourcingPolicy":
        """Return a copy with an order-level decision mode override."""
        mode_upper = (mode or self.decision_mode).upper()
        if mode_upper not in VALID_POLICY_MODES:
            raise OrderValidationError(
                f"INVALID_SOURCING_MODE: {mode_upper!r} not in {sorted(VALID_POLICY_MODES)}"
            )
        return SourcingPolicy(
            decision_mode=mode_upper,
            reservation_ttl_hours=self.reservation_ttl_hours,
            home_delivery_hours=self.home_delivery_hours,
            cross_depot_transit_hours=self.cross_depot_transit_hours,
            depot_transit_hours=dict(self.depot_transit_hours),
            wait_max_hours=self.wait_max_hours,
            cross_earlier_threshold_hours=self.cross_earlier_threshold_hours,
            purge_cost_per_changeover=self.purge_cost_per_changeover,
            transport_cost_per_cross_shipment=self.transport_cost_per_cross_shipment,
            high_purity_substitution_penalty=self.high_purity_substitution_penalty,
        )

    def transit_hours(self, depot_code: str, home_depot: str) -> float:
        """Estimate delivery lead time for a source depot relative to the line home.

        Home-depot bottles use ``home_delivery_hours``; cross-depot bottles use
        the per-source ``depot_transit_hours`` override or the generic
        ``cross_depot_transit_hours``.
        """
        if depot_code == home_depot:
            return self.home_delivery_hours
        return self.depot_transit_hours.get(depot_code, self.cross_depot_transit_hours)

    def to_dict(self) -> dict[str, Any]:
        """Serialize policy for receipt audit."""
        return {
            "decision_mode": self.decision_mode,
            "reservation_ttl_hours": self.reservation_ttl_hours,
            "home_delivery_hours": self.home_delivery_hours,
            "cross_depot_transit_hours": self.cross_depot_transit_hours,
            "depot_transit_hours": dict(self.depot_transit_hours),
            "wait_max_hours": self.wait_max_hours,
            "cross_earlier_threshold_hours": self.cross_earlier_threshold_hours,
            "purge_cost_per_changeover": self.purge_cost_per_changeover,
            "transport_cost_per_cross_shipment": self.transport_cost_per_cross_shipment,
            "high_purity_substitution_penalty": self.high_purity_substitution_penalty,
        }


@dataclass(frozen=True)
class ReservationItemReceipt:
    """One reserved bottle line in the complete-set receipt (ledger reconciliation row)."""

    receipt_id: str
    order_id: str
    line_id: str
    cylinder_id: str
    source_depot_code: str
    lot_code: str
    sourcing_mode: str
    requested_spec: dict[str, Any]
    actual_spec: dict[str, Any]
    substitution: dict[str, Any]
    gate: dict[str, Any]
    config_hash: str
    rule_version: int
    reserved_at: str
    expires_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize item receipt to JSON-safe dictionary."""
        return {
            "receipt_id": self.receipt_id,
            "order_id": self.order_id,
            "line_id": self.line_id,
            "cylinder_id": self.cylinder_id,
            "source_depot_code": self.source_depot_code,
            "lot_code": self.lot_code,
            "sourcing_mode": self.sourcing_mode,
            "requested_spec": dict(self.requested_spec),
            "actual_spec": dict(self.actual_spec),
            "substitution": dict(self.substitution),
            "gate": dict(self.gate),
            "config_hash": self.config_hash,
            "rule_version": self.rule_version,
            "reserved_at": self.reserved_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class ReservationReceipt:
    """Complete-set reservation adjudication returned to the procurement caller."""

    receipt_id: str
    order_id: str
    purchaser_id: str
    status_code: str
    decision_mode: str
    decision_rationale: tuple[str, ...]
    evaluation_ts: str
    reserved_at: str
    expires_at: str
    config_hash: str
    rule_version: int
    total_bottles_required: int
    reserved_bottle_count: int
    items: tuple[ReservationItemReceipt, ...]
    line_diagnostics: tuple[dict[str, Any], ...]
    sourcing_options: tuple[dict[str, Any], ...]
    policy_snapshot: dict[str, Any]
    idempotency_key: str = ""
    note: str = ""

    @property
    def is_reserved(self) -> bool:
        """True only when the atomic complete-set reservation was committed."""
        return self.status_code == STATUS_RESERVED_COMPLETE

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full receipt to a JSON-safe dictionary."""
        return {
            "receipt_id": self.receipt_id,
            "order_id": self.order_id,
            "purchaser_id": self.purchaser_id,
            "status_code": self.status_code,
            "decision_mode": self.decision_mode,
            "decision_rationale": list(self.decision_rationale),
            "evaluation_ts": self.evaluation_ts,
            "reserved_at": self.reserved_at,
            "expires_at": self.expires_at,
            "config_hash": self.config_hash,
            "rule_version": self.rule_version,
            "total_bottles_required": self.total_bottles_required,
            "reserved_bottle_count": self.reserved_bottle_count,
            "is_reserved": self.is_reserved,
            "items": [item.to_dict() for item in self.items],
            "line_diagnostics": [dict(row) for row in self.line_diagnostics],
            "sourcing_options": [dict(plan) for plan in self.sourcing_options],
            "policy_snapshot": dict(self.policy_snapshot),
            "idempotency_key": self.idempotency_key,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReservationReceipt":
        """Reconstruct a receipt from a persisted JSON dictionary (idempotent replay)."""
        items = tuple(
            ReservationItemReceipt(
                receipt_id=str(item["receipt_id"]),
                order_id=str(item["order_id"]),
                line_id=str(item["line_id"]),
                cylinder_id=str(item["cylinder_id"]),
                source_depot_code=str(item["source_depot_code"]),
                lot_code=str(item["lot_code"]),
                sourcing_mode=str(item["sourcing_mode"]),
                requested_spec=dict(item.get("requested_spec", {})),
                actual_spec=dict(item.get("actual_spec", {})),
                substitution=dict(item.get("substitution", {})),
                gate=dict(item.get("gate", {})),
                config_hash=str(item.get("config_hash", "")),
                rule_version=int(item.get("rule_version", 0)),
                reserved_at=str(item.get("reserved_at", "")),
                expires_at=str(item.get("expires_at", "")),
            )
            for item in data.get("items", [])
        )
        return cls(
            receipt_id=str(data["receipt_id"]),
            order_id=str(data["order_id"]),
            purchaser_id=str(data.get("purchaser_id", "")),
            status_code=str(data["status_code"]),
            decision_mode=str(data.get("decision_mode", "")),
            decision_rationale=tuple(data.get("decision_rationale", ())),
            evaluation_ts=str(data.get("evaluation_ts", "")),
            reserved_at=str(data.get("reserved_at", "")),
            expires_at=str(data.get("expires_at", "")),
            config_hash=str(data.get("config_hash", "")),
            rule_version=int(data.get("rule_version", 0)),
            total_bottles_required=int(data.get("total_bottles_required", 0)),
            reserved_bottle_count=int(data.get("reserved_bottle_count", 0)),
            items=items,
            line_diagnostics=tuple(dict(row) for row in data.get("line_diagnostics", ())),
            sourcing_options=tuple(dict(row) for row in data.get("sourcing_options", ())),
            policy_snapshot=dict(data.get("policy_snapshot", {})),
            idempotency_key=str(data.get("idempotency_key", "")),
            note=str(data.get("note", "")),
        )
