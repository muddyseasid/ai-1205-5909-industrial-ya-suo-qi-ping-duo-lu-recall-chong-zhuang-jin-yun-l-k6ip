"""Pure order allocation engine for complete-set cylinder reservation.

The engine is side-effect free: it turns an order, the decoded catalog,
compliance verdicts and the set of already-active reservation ids into three
deterministic sourcing plans

1. ``HOME_IMMEDIATE``  - only the order home depot current stock;
2. ``CROSS_IMMEDIATE`` - every depot current stock (home edges preferred);
3. ``WAIT_REPLENISHMENT`` - home current stock plus same-batch replenishment
   offers whose ETA is in the future.

Hard rules enforced before any matching:

* species must match exactly;
* valve interface must match exactly (heterogeneous valves are never selected);
* volume must match exactly for the order line;
* cylinder working-pressure rating must be >= requested pressure;
* purity must not be below the requested grade (low-purity bottles rejected);
* a strictly higher purity is an allowed substitution only with explicit,
  purchaser-matching consent recorded on the line;
* every real cylinder must carry a deliverable hydrotest/embargo gate verdict;
* cylinders under an ACTIVE reservation are invisible to new allocations.

Complete-set matching uses deterministic Kuhn bipartite augmenting matching
over expanded demand units (one unit per bottle) so a multi-bottle line with
quantity > 1 never double-assigns one cylinder.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import CylinderComplianceVerdict
from gas_cylinder_recall.order_reservation.contracts import (
    MODE_CROSS_DEPOT,
    MODE_HOME_MULTI_LOT,
    MODE_HOME_SINGLE_LOT,
    MODE_WAIT_SAME_LOT,
    POLICY_BALANCED,
    POLICY_EARLIEST_DELIVERY,
    POLICY_HOME_ONLY,
    POLICY_MIN_PURGE_COST,
    RATIONALE_CROSS_EARLY,
    RATIONALE_CROSS_GAP_EXCEEDS,
    RATIONALE_EARLIEST_MODE,
    RATIONALE_HOME_ONLY_IMMEDIATE,
    RATIONALE_HOME_ONLY_WAIT,
    RATIONALE_HOME_SET_COMPLETE,
    RATIONALE_IMMEDIATE_ONLY,
    RATIONALE_MIN_PURGE_IMMEDIATE,
    RATIONALE_MIN_PURGE_WAIT,
    RATIONALE_NO_COMPLETE_SET,
    RATIONALE_WAIT_BEYOND_WINDOW,
    RATIONALE_WAIT_ONLY_VIABLE,
    RATIONALE_WAIT_PURGE_SAVING,
    REASON_ALREADY_RESERVED,
    REASON_CONSENT_INVALID,
    REASON_GATE_BLOCKED,
    REASON_GATE_VERDICT_MISSING,
    REASON_LOW_PURITY,
    REASON_PRESSURE_INSUFFICIENT,
    REASON_PURITY_INCOMPARABLE,
    REASON_SPECIES_MISMATCH,
    REASON_UPGRADE_NO_CONSENT,
    REASON_VALVE_HETEROGENEOUS,
    REASON_VOLUME_MISMATCH,
    OrderLineRequest,
    PurchaseOrderRequest,
    ReplenishmentOffer,
    SourcingPolicy,
)

# Half-step purity levels: 5N5 sits between 5N and 6N.
PURITY_LEVEL: dict[str, int] = {"4N": 40, "5N": 50, "5N5": 55, "6N": 60}

PLAN_KIND_HOME = "HOME_IMMEDIATE"
PLAN_KIND_CROSS = "CROSS_IMMEDIATE"
PLAN_KIND_WAIT = "WAIT_REPLENISHMENT"

SCOPE_HOME = "HOME"
SCOPE_CROSS_DEPOT = "CROSS_DEPOT"


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parse ISO-8601 timestamp normalized to UTC (local equivalent of gate helper)."""
    normalized = (ts_str or "").strip()
    if not normalized:
        raise ValueError("empty timestamp")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def purity_match_kind(requested: str, actual: str) -> str:
    """Classify purity relation as EXACT / HIGHER (upgrade) / LOWER / INCOMPARABLE."""
    if requested == actual:
        return "EXACT"
    # Calibration mixtures are composition-specific products: only exact code matches.
    if requested == "MIX" or actual == "MIX":
        return "INCOMPARABLE"
    requested_level = PURITY_LEVEL.get(requested)
    actual_level = PURITY_LEVEL.get(actual)
    if requested_level is None or actual_level is None:
        return "INCOMPARABLE"
    if actual_level > requested_level:
        return "HIGHER"
    return "LOWER"


@dataclass(frozen=True)
class StockNode:
    """One assignable bottle: a real catalog cylinder or one replenishment unit."""

    node_id: str
    kind: str  # "CYLINDER" | "OFFER_UNIT"
    cylinder_id: str
    offer_id: str
    depot_code: str
    lot_code: str
    species_code: str
    purity_code: str
    volume_code: str
    valve_code: str
    pressure_mpa: float
    eta_ts: str = ""
    same_lot_code: str = ""
    gate_reasons: tuple[str, ...] = ()
    matched_rule_ids: tuple[str, ...] = ()
    config_hash: str = ""
    rule_version: int = 0


@dataclass(frozen=True)
class DemandUnit:
    """One bottle demand expanded from a line quantity."""

    demand_key: str
    line_id: str
    unit_seq: int
    line: OrderLineRequest
    home_depot: str


@dataclass(frozen=True)
class EdgeEvaluation:
    """Eligibility and deterministic preference cost of one line-unit -> stock edge."""

    eligible: bool
    is_substitution: bool
    substitution: dict[str, Any]
    exclusion_reasons: tuple[str, ...]
    edge_cost: float


@dataclass(frozen=True)
class PlanAssignment:
    """A single assigned bottle within a sourcing plan."""

    demand_key: str
    line_id: str
    unit_seq: int
    node: StockNode
    substitution: dict[str, Any]
    sourcing_scope: str
    edge_cost: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize assignment for receipt option comparison."""
        return {
            "demand_key": self.demand_key,
            "line_id": self.line_id,
            "unit_seq": self.unit_seq,
            "cylinder_id": self.node.cylinder_id or "",
            "offer_id": self.node.offer_id or "",
            "stock_kind": self.node.kind,
            "source_depot_code": self.node.depot_code,
            "lot_code": self.node.lot_code,
            "same_lot_code": self.node.same_lot_code,
            "species_code": self.node.species_code,
            "purity_code": self.node.purity_code,
            "volume_code": self.node.volume_code,
            "valve_code": self.node.valve_code,
            "working_pressure_mpa": self.node.pressure_mpa,
            "eta_ts": self.node.eta_ts,
            "sourcing_scope": self.sourcing_scope,
            "is_high_purity_substitution": bool(self.substitution),
            "substitution_spec": self.substitution,
            "gate_reason_codes": list(self.node.gate_reasons),
            "matched_rule_ids": list(self.node.matched_rule_ids),
        }


@dataclass(frozen=True)
class SourcingPlan:
    """A complete or partial sourcing candidate with trade-off metrics."""

    plan_kind: str
    mode_code: str
    feasible: bool
    assignments: tuple[PlanAssignment, ...]
    matched_count: int
    required_count: int
    unmet_by_line: dict[str, int] = field(default_factory=dict)
    eligible_counts_by_line: dict[str, int] = field(default_factory=dict)
    distinct_depots: int = 0
    cross_depot_bottles: int = 0
    cross_depot_shipments: int = 0
    distinct_lots: int = 0
    avoidable_purge_changeovers: int = 0
    purge_cost_index: float = 0.0
    transport_cost_index: float = 0.0
    substitution_count: int = 0
    delay_hours: float = 0.0
    delivery_eta_ts: str = ""
    total_cost_index: float = 0.0
    rationale_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize plan and its metrics for the receipt comparison block."""
        return {
            "plan_kind": self.plan_kind,
            "mode_code": self.mode_code,
            "feasible": self.feasible,
            "matched_count": self.matched_count,
            "required_count": self.required_count,
            "unmet_by_line": dict(self.unmet_by_line),
            "eligible_counts_by_line": dict(self.eligible_counts_by_line),
            "distinct_depots": self.distinct_depots,
            "cross_depot_bottles": self.cross_depot_bottles,
            "cross_depot_shipments": self.cross_depot_shipments,
            "distinct_lots": self.distinct_lots,
            "avoidable_purge_changeovers": self.avoidable_purge_changeovers,
            "purge_cost_index": round(self.purge_cost_index, 3),
            "transport_cost_index": round(self.transport_cost_index, 3),
            "substitution_count": self.substitution_count,
            "delivery_delay_hours": round(self.delay_hours, 2),
            "delivery_eta_ts": self.delivery_eta_ts,
            "total_cost_index": round(self.total_cost_index, 3),
            "rationale_codes": list(self.rationale_codes),
            "assignments": [a.to_dict() for a in self.assignments],
        }


@dataclass(frozen=True)
class SourcingDecision:
    """Policy adjudication selecting one of the computed plans."""

    chosen_kind: str  # PLAN_KIND_HOME | PLAN_KIND_CROSS | PLAN_KIND_WAIT | ""
    plan: SourcingPlan | None
    rationale: tuple[str, ...]
    wait_within_window: bool = False
    lead_time_gap_hours: float = 0.0


def build_cylinder_nodes(
    catalog: list[DecodedCylinderRecord] | dict[str, DecodedCylinderRecord],
    verdicts: dict[str, CylinderComplianceVerdict],
) -> list[StockNode]:
    """Convert decoded catalog records into assignable real-cylinder nodes."""
    records = list(catalog.values()) if isinstance(catalog, dict) else list(catalog)
    nodes: list[StockNode] = []
    for rec in records:
        verdict = verdicts.get(rec.cylinder_id)
        nodes.append(
            StockNode(
                node_id=rec.cylinder_id,
                kind="CYLINDER",
                cylinder_id=rec.cylinder_id,
                offer_id="",
                depot_code=rec.depot_code,
                lot_code=rec.lot_code,
                species_code=rec.species_code,
                purity_code=rec.purity_code,
                volume_code=rec.volume_code,
                valve_code=rec.valve_code,
                pressure_mpa=rec.working_pressure_mpa,
                gate_reasons=tuple(verdict.reason_codes) if verdict is not None else (),
                matched_rule_ids=tuple(verdict.matched_rule_ids) if verdict is not None else (),
                config_hash=verdict.config_hash if verdict is not None else "",
                rule_version=verdict.rule_version if verdict is not None else 0,
            )
        )
    return nodes


def build_offer_nodes(offers: tuple[ReplenishmentOffer, ...] | list[ReplenishmentOffer]) -> list[StockNode]:
    """Expand each replenishment offer into quantity-many pseudo stock units."""
    nodes: list[StockNode] = []
    for offer in offers:
        for seq in range(1, max(1, offer.quantity) + 1):
            nodes.append(
                StockNode(
                    node_id=f"OFFER:{offer.offer_id}#{seq}",
                    kind="OFFER_UNIT",
                    cylinder_id="",
                    offer_id=offer.offer_id,
                    depot_code=offer.depot_code,
                    lot_code=offer.lot_code,
                    species_code=offer.species_code,
                    purity_code=offer.purity_code,
                    volume_code=offer.volume_code,
                    valve_code=offer.valve_code,
                    pressure_mpa=offer.requested_pressure_mpa,
                    eta_ts=offer.eta_ts,
                    same_lot_code=offer.same_lot_code or offer.lot_code,
                )
            )
    return nodes


def build_demand_units(order: PurchaseOrderRequest) -> list[DemandUnit]:
    """Expand order line quantities into deterministic bottle-level demand units."""
    units: list[DemandUnit] = []
    for line in order.lines:
        home = line.effective_home_depot(order.home_depot_code)
        for seq in range(1, max(1, line.quantity) + 1):
            units.append(
                DemandUnit(
                    demand_key=f"{line.line_id}#{seq}",
                    line_id=line.line_id,
                    unit_seq=seq,
                    line=line,
                    home_depot=home,
                )
            )
    return units


def evaluate_edge(
    line: OrderLineRequest,
    purchaser_id: str,
    home_depot: str,
    node: StockNode,
    policy: SourcingPolicy,
    verdict: CylinderComplianceVerdict | None = None,
    reserved: bool = False,
) -> EdgeEvaluation:
    """Apply all hard business rules to one line/node pair."""
    reasons: list[str] = []
    substitution: dict[str, Any] = {}
    is_substitution = False

    if node.species_code != line.species_code:
        reasons.append(REASON_SPECIES_MISMATCH)
    if node.valve_code != line.valve_code:
        # 异种瓶阀（CGA/DIN/QF 接口物理不兼容）永远不得入选，无替代许可通道。
        reasons.append(REASON_VALVE_HETEROGENEOUS)
    if node.volume_code != line.volume_code:
        reasons.append(REASON_VOLUME_MISMATCH)
    if node.pressure_mpa + 1e-9 < float(line.requested_pressure_mpa):
        reasons.append(REASON_PRESSURE_INSUFFICIENT)

    purity_kind = purity_match_kind(line.purity_code, node.purity_code)
    if purity_kind == "LOWER":
        # 低纯瓶不得入选（纯度只能向上兼容，且升级另需许可）。
        reasons.append(REASON_LOW_PURITY)
    elif purity_kind == "HIGHER":
        consent = line.consent
        consent_valid = (
            line.allow_high_purity_substitution
            and consent is not None
            and consent.is_valid_for(purchaser_id)
        )
        if not consent_valid:
            if line.allow_high_purity_substitution and consent is not None:
                reasons.append(REASON_CONSENT_INVALID)
            else:
                reasons.append(REASON_UPGRADE_NO_CONSENT)
        else:
            is_substitution = True
            substitution = {
                "substitution_type": "HIGH_PURITY",
                "field": "purity_code",
                "requested_spec": line.purity_code,
                "actual_spec": node.purity_code,
                "purity_level_delta": PURITY_LEVEL[node.purity_code]
                - PURITY_LEVEL[line.purity_code],
                "consent_id": consent.consent_id,
                "consent_purchaser_id": consent.purchaser_id,
                "consent_granted_at_ts": consent.granted_at_ts,
                "consent_note": consent.note,
            }
    elif purity_kind == "INCOMPARABLE":
        reasons.append(REASON_PURITY_INCOMPARABLE)

    if node.kind == "CYLINDER":
        if verdict is None:
            reasons.append(REASON_GATE_VERDICT_MISSING)
        elif not verdict.deliverable:
            reasons.append(REASON_GATE_BLOCKED)

    if reserved:
        reasons.append(REASON_ALREADY_RESERVED)

    edge_cost = 0.0
    if is_substitution:
        edge_cost += policy.high_purity_substitution_penalty
    if node.depot_code != home_depot:
        # Soft preference inside an all-depot plan: home stock first, but never a hard block.
        edge_cost += 1000.0

    return EdgeEvaluation(
        eligible=not reasons,
        is_substitution=is_substitution,
        substitution=substitution,
        exclusion_reasons=tuple(reasons),
        edge_cost=edge_cost,
    )


def _kuhn_match(
    demand_units: list[DemandUnit],
    adjacency: dict[str, list[str]],
) -> dict[str, str]:
    """Deterministic Kuhn augmenting matching; returns demand_key -> node_id."""
    owner: dict[str, str] = {}
    assignment: dict[str, str] = {}

    def augment(demand_key: str, seen_nodes: set[str]) -> bool:
        for node_id in adjacency.get(demand_key, ()):  # already preference-sorted
            if node_id in seen_nodes:
                continue
            seen_nodes.add(node_id)
            previous_demand = owner.get(node_id)
            if previous_demand is None or augment(previous_demand, seen_nodes):
                owner[node_id] = demand_key
                assignment[demand_key] = node_id
                return True
        return False

    # Most constrained demand first (fewest compatible nodes), then stable ids.
    ordered = sorted(
        demand_units,
        key=lambda du: (len(adjacency.get(du.demand_key, ())), du.line_id, du.unit_seq),
    )
    for du in ordered:
        augment(du.demand_key, set())
    return assignment


def _spec_key(assignment: PlanAssignment) -> tuple[str, str, str, str]:
    node = assignment.node
    return (node.species_code, node.purity_code, node.volume_code, node.valve_code)


def _compute_metrics(
    plan_kind: str,
    mode_code: str,
    assignments: list[PlanAssignment],
    required_count: int,
    demand_units: list[DemandUnit],
    policy: SourcingPolicy,
    evaluation_ts: str,
) -> SourcingPlan:
    """Compute purge/transport/lead-time trade-off metrics for a matched plan."""
    assignments_tuple = tuple(assignments)
    matched = len(assignments_tuple)
    unmet_by_line: dict[str, int] = {}
    required_by_line: dict[str, int] = {}
    matched_by_line: dict[str, int] = {}
    for du in demand_units:
        required_by_line[du.line_id] = required_by_line.get(du.line_id, 0) + 1
    for assignment in assignments_tuple:
        matched_by_line[assignment.line_id] = matched_by_line.get(assignment.line_id, 0) + 1
    for line_id, required in required_by_line.items():
        unmet = required - matched_by_line.get(line_id, 0)
        if unmet > 0:
            unmet_by_line[line_id] = unmet

    depots = {a.node.depot_code for a in assignments_tuple}
    cross_bottles = sum(1 for a in assignments_tuple if a.sourcing_scope == SCOPE_CROSS_DEPOT)
    cross_shipments = len({a.node.depot_code for a in assignments_tuple if a.sourcing_scope == SCOPE_CROSS_DEPOT})
    lots = {a.node.lot_code for a in assignments_tuple}

    # Avoidable purge changeovers: adjacent lot runs within the SAME spec family
    # (same gas/purity/volume/valve). Cross-spec switches need purge regardless
    # of batch strategy and are not attributed to cross-batch sourcing.
    purge_changeovers = 0
    grouped: dict[tuple[str, str, str, str], list[str]] = {}
    for a in assignments_tuple:
        grouped.setdefault(_spec_key(a), []).append(a.node.lot_code)
    for lot_list in grouped.values():
        runs = 1
        for prev, curr in zip(lot_list, lot_list[1:]):
            if curr != prev:
                runs += 1
        purge_changeovers += max(0, runs - 1)

    purge_cost = purge_changeovers * policy.purge_cost_per_changeover
    transport_cost = cross_shipments * policy.transport_cost_per_cross_shipment
    substitution_count = sum(1 for a in assignments_tuple if a.substitution)
    total_cost = purge_cost + transport_cost + substitution_count * policy.high_purity_substitution_penalty

    now_dt = parse_utc_timestamp(evaluation_ts)
    delay_hours = 0.0
    for a in assignments_tuple:
        if a.node.kind == "OFFER_UNIT" and a.node.eta_ts:
            wait_h = (parse_utc_timestamp(a.node.eta_ts) - now_dt).total_seconds() / 3600.0
            delay_hours = max(delay_hours, max(0.0, wait_h))
        else:
            delay_hours = max(
                delay_hours,
                policy.transit_hours(a.node.depot_code, demand_home(demand_units, a.demand_key)),
            )
    eta_dt = now_dt + timedelta(hours=delay_hours)
    delivery_eta_ts = eta_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    feasible = matched == required_count and required_count > 0
    return SourcingPlan(
        plan_kind=plan_kind,
        mode_code=mode_code if feasible else "",
        feasible=feasible,
        assignments=assignments_tuple,
        matched_count=matched,
        required_count=required_count,
        unmet_by_line=unmet_by_line,
        distinct_depots=len(depots),
        cross_depot_bottles=cross_bottles,
        cross_depot_shipments=cross_shipments,
        distinct_lots=len(lots),
        avoidable_purge_changeovers=purge_changeovers,
        purge_cost_index=purge_cost,
        transport_cost_index=transport_cost,
        substitution_count=substitution_count,
        delay_hours=round(delay_hours, 2),
        delivery_eta_ts=delivery_eta_ts,
        total_cost_index=total_cost,
    )


def demand_home(demand_units: list[DemandUnit], demand_key: str) -> str:
    """Look up the effective home depot of a demand unit."""
    for du in demand_units:
        if du.demand_key == demand_key:
            return du.home_depot
    return ""


def _solve_plan(
    plan_kind: str,
    order: PurchaseOrderRequest,
    demand_units: list[DemandUnit],
    nodes: list[StockNode],
    verdicts: dict[str, CylinderComplianceVerdict],
    reserved_ids: set[str],
    policy: SourcingPolicy,
    *,
    home_real_only: bool,
    include_offers: bool,
) -> SourcingPlan:
    """Build adjacency, run matching, and materialize one sourcing plan."""
    node_by_id = {n.node_id: n for n in nodes}
    adjacency: dict[str, list[str]] = {}
    eligible_counts: dict[str, int] = {}
    edge_by_pair: dict[tuple[str, str], EdgeEvaluation] = {}

    for du in demand_units:
        eligible_node_ids: list[str] = []
        line_eligible = 0
        for node in nodes:
            if node.kind == "CYLINDER":
                if home_real_only and node.depot_code != du.home_depot:
                    continue
            else:  # OFFER_UNIT
                if not include_offers:
                    continue
                if node.depot_code != du.home_depot:
                    continue
            verdict = verdicts.get(node.cylinder_id) if node.kind == "CYLINDER" else None
            evaluation = evaluate_edge(
                line=du.line,
                purchaser_id=order.purchaser_id,
                home_depot=du.home_depot,
                node=node,
                policy=policy,
                verdict=verdict,
                reserved=node.cylinder_id in reserved_ids,
            )
            edge_by_pair[(du.demand_key, node.node_id)] = evaluation
            if evaluation.eligible:
                line_eligible += 1
                eligible_node_ids.append(node.node_id)
        eligible_counts[du.line_id] = max(eligible_counts.get(du.line_id, 0), line_eligible)
        eligible_node_ids.sort(
            key=lambda nid: (edge_by_pair[(du.demand_key, nid)].edge_cost, nid)
        )
        adjacency[du.demand_key] = eligible_node_ids

    assignment_map = _kuhn_match(demand_units, adjacency)
    assignments: list[PlanAssignment] = []
    for du in demand_units:
        node_id = assignment_map.get(du.demand_key)
        if node_id is None:
            continue
        node = node_by_id[node_id]
        evaluation = edge_by_pair[(du.demand_key, node_id)]
        if node.depot_code == du.home_depot:
            sourcing_scope = SCOPE_HOME
        else:
            sourcing_scope = SCOPE_CROSS_DEPOT
        assignments.append(
            PlanAssignment(
                demand_key=du.demand_key,
                line_id=du.line_id,
                unit_seq=du.unit_seq,
                node=node,
                substitution=evaluation.substitution,
                sourcing_scope=sourcing_scope,
                edge_cost=evaluation.edge_cost,
            )
        )

    required = len(demand_units)
    # Determine mode code from the matched assignment shape.
    matched = len(assignments)
    mode_code = ""
    if matched == required and required > 0:
        if plan_kind == PLAN_KIND_WAIT:
            mode_code = MODE_WAIT_SAME_LOT
        elif all(a.sourcing_scope == SCOPE_HOME for a in assignments):
            lots = {a.node.lot_code for a in assignments}
            mode_code = MODE_HOME_SINGLE_LOT if len(lots) == 1 else MODE_HOME_MULTI_LOT
        else:
            mode_code = MODE_CROSS_DEPOT

    metrics = _compute_metrics(
        plan_kind=plan_kind,
        mode_code=mode_code,
        assignments=assignments,
        required_count=required,
        demand_units=demand_units,
        policy=policy,
        evaluation_ts=order.evaluation_ts,
    )
    return SourcingPlan(
        plan_kind=metrics.plan_kind,
        mode_code=metrics.mode_code,
        feasible=metrics.feasible,
        assignments=metrics.assignments,
        matched_count=metrics.matched_count,
        required_count=metrics.required_count,
        unmet_by_line=metrics.unmet_by_line,
        eligible_counts_by_line=dict(eligible_counts),
        distinct_depots=metrics.distinct_depots,
        cross_depot_bottles=metrics.cross_depot_bottles,
        cross_depot_shipments=metrics.cross_depot_shipments,
        distinct_lots=metrics.distinct_lots,
        avoidable_purge_changeovers=metrics.avoidable_purge_changeovers,
        purge_cost_index=metrics.purge_cost_index,
        transport_cost_index=metrics.transport_cost_index,
        substitution_count=metrics.substitution_count,
        delay_hours=metrics.delay_hours,
        delivery_eta_ts=metrics.delivery_eta_ts,
        total_cost_index=metrics.total_cost_index,
    )


def build_sourcing_plans(
    order: PurchaseOrderRequest,
    catalog: list[DecodedCylinderRecord] | dict[str, DecodedCylinderRecord],
    verdicts: dict[str, CylinderComplianceVerdict],
    reserved_ids: set[str],
    policy: SourcingPolicy,
) -> tuple[SourcingPlan, SourcingPlan, SourcingPlan]:
    """Compute the home-immediate, cross-immediate and wait-replenishment plans."""
    demand_units = build_demand_units(order)
    real_nodes = build_cylinder_nodes(catalog, verdicts)
    offer_nodes = build_offer_nodes(order.replenishment_offers)

    home_plan = _solve_plan(
        PLAN_KIND_HOME,
        order,
        demand_units,
        real_nodes,
        verdicts,
        reserved_ids,
        policy,
        home_real_only=True,
        include_offers=False,
    )
    cross_plan = _solve_plan(
        PLAN_KIND_CROSS,
        order,
        demand_units,
        real_nodes,
        verdicts,
        reserved_ids,
        policy,
        home_real_only=False,
        include_offers=False,
    )
    wait_plan = _solve_plan(
        PLAN_KIND_WAIT,
        order,
        demand_units,
        real_nodes + offer_nodes,
        verdicts,
        reserved_ids,
        policy,
        home_real_only=True,  # wait strategy stays at 本仓: home stock + home offers
        include_offers=True,
    )
    # A wait option exists only when replenishment offers are present and the
    # matched wait plan actually relies on at least one future offer unit.
    # Otherwise the "wait" solve merely re-matches current home stock and must
    # not be presented as a same-lot replenishment choice.
    uses_offer = any(a.node.kind == "OFFER_UNIT" for a in wait_plan.assignments)
    if not order.replenishment_offers or not uses_offer:
        wait_plan = replace(wait_plan, feasible=False, mode_code="")
    return home_plan, cross_plan, wait_plan


def choose_sourcing_decision(
    order: PurchaseOrderRequest,
    policy: SourcingPolicy,
    home_plan: SourcingPlan,
    cross_plan: SourcingPlan,
    wait_plan: SourcingPlan,
) -> SourcingDecision:
    """Apply the deterministic trade-off policy and pick the plan to act on.

    Default BALANCED rule (the answer to 本仓禁运/凑不齐时的取舍)::

      * 本仓立即齐套且无等待选项       -> reserve home set now;
      * 跨仓立即齐套但无补货选项       -> reserve cross-depot set now;
      * 两套都可行时：等同批补货 ETA 在 ``wait_max_hours`` 内，且其比即时
        交付晚不超过 ``cross_earlier_threshold_hours`` -> 等待同批补货（省吹扫）；
        否则跨仓跨批早交货胜出并立即预占；
      * 只有等待可行                 -> 返回等待裁决，不预占；
      * 都不可行                     -> 整单不占，返回缺口诊断。

    ``EARLIEST_DELIVERY`` always takes a feasible immediate set;
    ``MIN_PURGE_COST`` prefers an in-window same-lot wait;
    ``HOME_ONLY`` never sources outside the home depot.
    """
    mode = (order.decision_mode or policy.decision_mode or POLICY_BALANCED).upper()
    immediate = cross_plan if cross_plan.feasible else (home_plan if home_plan.feasible else None)
    immediate_kind = PLAN_KIND_CROSS if immediate is cross_plan else PLAN_KIND_HOME
    wait_feasible = wait_plan.feasible

    if mode == POLICY_HOME_ONLY:
        if home_plan.feasible:
            return SourcingDecision(
                chosen_kind=PLAN_KIND_HOME,
                plan=home_plan,
                rationale=(RATIONALE_HOME_ONLY_IMMEDIATE,),
            )
        if wait_feasible:
            return SourcingDecision(
                chosen_kind=PLAN_KIND_WAIT,
                plan=wait_plan,
                rationale=(RATIONALE_HOME_ONLY_WAIT,),
                wait_within_window=wait_plan.delay_hours <= policy.wait_max_hours,
            )
        return SourcingDecision(chosen_kind="", plan=None, rationale=(RATIONALE_NO_COMPLETE_SET,))

    if mode == POLICY_EARLIEST_DELIVERY:
        if immediate is not None:
            rationale = (RATIONALE_EARLIEST_MODE,)
            if immediate.mode_code in (MODE_HOME_SINGLE_LOT, MODE_HOME_MULTI_LOT):
                rationale += (RATIONALE_HOME_SET_COMPLETE,)
            return SourcingDecision(
                chosen_kind=immediate_kind,
                plan=immediate,
                rationale=rationale,
            )
        if wait_feasible:
            return SourcingDecision(
                chosen_kind=PLAN_KIND_WAIT,
                plan=wait_plan,
                rationale=(RATIONALE_WAIT_ONLY_VIABLE,),
                wait_within_window=wait_plan.delay_hours <= policy.wait_max_hours,
            )
        return SourcingDecision(chosen_kind="", plan=None, rationale=(RATIONALE_NO_COMPLETE_SET,))

    if mode == POLICY_MIN_PURGE_COST:
        if wait_feasible and wait_plan.delay_hours <= policy.wait_max_hours:
            return SourcingDecision(
                chosen_kind=PLAN_KIND_WAIT,
                plan=wait_plan,
                rationale=(RATIONALE_MIN_PURGE_WAIT,),
                wait_within_window=True,
                lead_time_gap_hours=round(
                    wait_plan.delay_hours - (immediate.delay_hours if immediate else 0.0), 2
                ),
            )
        if immediate is not None:
            return SourcingDecision(
                chosen_kind=immediate_kind,
                plan=immediate,
                rationale=(RATIONALE_MIN_PURGE_IMMEDIATE,),
            )
        if wait_feasible:
            return SourcingDecision(
                chosen_kind=PLAN_KIND_WAIT,
                plan=wait_plan,
                rationale=(RATIONALE_WAIT_ONLY_VIABLE,),
                wait_within_window=False,
            )
        return SourcingDecision(chosen_kind="", plan=None, rationale=(RATIONALE_NO_COMPLETE_SET,))

    # POLICY_BALANCED (default)
    # Fast path: the home depot already forms an exact-spec, substitution-free
    # complete set. The trade-off in the brief is triggered only when the home
    # depot is embargoed or short (or can only close the set via consented
    # high-purity substitution); a complete exact home set is reserved at once.
    home_exact_complete = home_plan.feasible and home_plan.substitution_count == 0
    if home_exact_complete:
        return SourcingDecision(
            chosen_kind=PLAN_KIND_HOME,
            plan=home_plan,
            rationale=(RATIONALE_HOME_SET_COMPLETE,),
        )

    if immediate is None:
        if wait_feasible:
            return SourcingDecision(
                chosen_kind=PLAN_KIND_WAIT,
                plan=wait_plan,
                rationale=(RATIONALE_WAIT_ONLY_VIABLE,),
                wait_within_window=wait_plan.delay_hours <= policy.wait_max_hours,
            )
        return SourcingDecision(chosen_kind="", plan=None, rationale=(RATIONALE_NO_COMPLETE_SET,))

    if not wait_feasible:
        is_home_set = immediate.mode_code in (MODE_HOME_SINGLE_LOT, MODE_HOME_MULTI_LOT)
        rationale = (
            RATIONALE_HOME_SET_COMPLETE
            if is_home_set
            else RATIONALE_IMMEDIATE_ONLY
        )
        return SourcingDecision(
            chosen_kind=immediate_kind,
            plan=immediate,
            rationale=(rationale,),
        )

    gap_hours = round(wait_plan.delay_hours - immediate.delay_hours, 2)
    within_window = wait_plan.delay_hours <= policy.wait_max_hours
    if within_window and gap_hours <= policy.cross_earlier_threshold_hours:
        return SourcingDecision(
            chosen_kind=PLAN_KIND_WAIT,
            plan=wait_plan,
            rationale=(RATIONALE_WAIT_PURGE_SAVING,),
            wait_within_window=True,
            lead_time_gap_hours=gap_hours,
        )
    if not within_window:
        return SourcingDecision(
            chosen_kind=immediate_kind,
            plan=immediate,
            rationale=(RATIONALE_WAIT_BEYOND_WINDOW,),
            wait_within_window=False,
            lead_time_gap_hours=gap_hours,
        )
    return SourcingDecision(
        chosen_kind=immediate_kind,
        plan=immediate,
        rationale=(RATIONALE_CROSS_GAP_EXCEEDS, RATIONALE_CROSS_EARLY),
        wait_within_window=False,
        lead_time_gap_hours=gap_hours,
    )


def build_line_diagnostics(
    order: PurchaseOrderRequest,
    catalog: list[DecodedCylinderRecord] | dict[str, DecodedCylinderRecord],
    verdicts: dict[str, CylinderComplianceVerdict],
    reserved_ids: set[str],
    policy: SourcingPolicy,
) -> tuple[dict[str, Any], ...]:
    """Build per-line audit diagnostics over every real cylinder and offer."""
    real_nodes = build_cylinder_nodes(catalog, verdicts)
    offer_nodes = build_offer_nodes(order.replenishment_offers)
    rows: list[dict[str, Any]] = []
    for line in order.lines:
        home = line.effective_home_depot(order.home_depot_code)
        eligible_cylinders: list[str] = []
        eligible_offers: list[str] = []
        excluded: list[dict[str, Any]] = []
        for node in real_nodes + offer_nodes:
            verdict = verdicts.get(node.cylinder_id) if node.kind == "CYLINDER" else None
            evaluation = evaluate_edge(
                line=line,
                purchaser_id=order.purchaser_id,
                home_depot=home,
                node=node,
                policy=policy,
                verdict=verdict,
                reserved=node.cylinder_id in reserved_ids,
            )
            if evaluation.eligible:
                if node.kind == "CYLINDER":
                    eligible_cylinders.append(node.cylinder_id)
                else:
                    eligible_offers.append(node.node_id)
            else:
                entry: dict[str, Any] = {
                    "stock_kind": node.kind,
                    "cylinder_id": node.cylinder_id or "",
                    "offer_id": node.offer_id or "",
                    "node_id": node.node_id,
                    "source_depot_code": node.depot_code,
                    "lot_code": node.lot_code,
                    "exclusion_reasons": list(evaluation.exclusion_reasons),
                }
                if node.kind == "CYLINDER" and verdict is not None:
                    entry["gate_reason_codes"] = list(verdict.reason_codes)
                    entry["matched_rule_ids"] = list(verdict.matched_rule_ids)
                rows_excluded = entry
                excluded.append(rows_excluded)
        rows.append(
            {
                "line_id": line.line_id,
                "required_quantity": max(1, line.quantity),
                "home_depot_code": home,
                "requested_spec": {
                    "species_code": line.species_code,
                    "purity_code": line.purity_code,
                    "volume_code": line.volume_code,
                    "valve_code": line.valve_code,
                    "requested_pressure_mpa": line.requested_pressure_mpa,
                },
                "allow_high_purity_substitution": line.allow_high_purity_substitution,
                "consent_id": line.consent.consent_id if line.consent is not None else "",
                "batch_homogeneous_required": line.batch_homogeneous_required,
                "eligible_cylinder_ids": sorted(eligible_cylinders),
                "eligible_offer_units": sorted(eligible_offers),
                "excluded_candidates": excluded,
            }
        )
    return tuple(rows)
