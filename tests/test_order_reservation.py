"""Tests for M8 order_reservation.

Covers the procurement multi-bottle complete-set reservation contract:

* all-or-nothing complete set (one missing bottle -> whole order not reserved);
* heterogeneous valve and low-purity cylinders never selected;
* high-purity substitution requires explicit purchaser-matching consent;
* hydrotest/embargo gate enforcement before reservation;
* already-reserved cylinders excluded from later allocation and recall;
* thread + SQLite unique-index concurrency safety (same bottle never twice);
* the BALANCED wait-same-lot vs cross-depot-cross-batch trade-off thresholds
  and the EARLIEST_DELIVERY / MIN_PURGE_COST / HOME_ONLY mode overrides;
* receipt source-depot/lot/substitution-spec fields, idempotent replay, release,
  atomic snapshot export, live HTTP API and CLI wiring.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from gas_cylinder_recall.cli import GasCylinderPipeline, main as cli_main, run_order_demo_command
from gas_cylinder_recall.core.gas_wal_store import CylinderAlreadyReservedError, GasWalStore
from gas_cylinder_recall.gas_grade_decoder.service import GasGradeDecoderService
from gas_cylinder_recall.hazmat_rule_vault.service import HazmatRuleVaultService
from gas_cylinder_recall.hydrotest_hazmat_gate.service import HydrotestHazmatGateService
from gas_cylinder_recall.order_reservation.contracts import (
    MODE_CROSS_DEPOT,
    MODE_WAIT_SAME_LOT,
    STATUS_AWAIT_WAIT,
    STATUS_INCOMPLETE,
    STATUS_RESERVED_COMPLETE,
    SourcingPolicy,
)
from gas_cylinder_recall.order_reservation.service import OrderReservationService, order_from_dict
from gas_cylinder_recall.server import create_server

ROOT = Path(__file__).resolve().parent.parent
ORDERS_FILE = ROOT / "sample_data" / "procurement_orders.json"
POLICY_FILE = ROOT / "configs" / "hazmat_policies.json"


def http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def raw_cylinder(
    cid: str,
    depot: str,
    lot: str,
    *,
    species_label: str = "高纯氮气",
    purity_label: str = "5N",
    volume_label: str = "47L",
    valve_label: str = "CGA-580",
    pressure: float = 15.0,
    hazard: str = "inert",
    last_ts: str = "2025-01-01T00:00:00Z",
    due_ts: str = "2099-01-01T00:00:00Z",
) -> dict:
    return {
        "cylinder_id": cid,
        "lot_code": lot,
        "depot_code": depot,
        "species_label": species_label,
        "purity_label": purity_label,
        "volume_label": volume_label,
        "valve_label": valve_label,
        "working_pressure_mpa": pressure,
        "hazard_class": hazard,
        "last_hydrotest_ts": last_ts,
        "next_hydrotest_due_ts": due_ts,
        "historical_exposure_pos": 1,
        "historical_click_rate": 0.3,
    }


def line_req(
    line_id: str = "L1",
    *,
    species: str = "N2",
    purity: str = "5N",
    volume: str = "47L",
    valve: str = "CGA-580",
    pressure: float = 15.0,
    quantity: int = 1,
    allow_sub: bool = False,
    consent: dict | None = None,
) -> dict:
    row = {
        "line_id": line_id,
        "species_code": species,
        "purity_code": purity,
        "volume_code": volume,
        "valve_code": valve,
        "requested_pressure_mpa": pressure,
        "quantity": quantity,
        "allow_high_purity_substitution": allow_sub,
    }
    if consent is not None:
        row["consent"] = consent
    return row


def consent(
    consent_id: str = "CONSENT-TEST-1",
    purchaser: str = "PUR-TEST",
    granted_at: str = "2026-12-06T00:00:00Z",
) -> dict:
    return {
        "purchaser_id": purchaser,
        "consent_id": consent_id,
        "granted_at_ts": granted_at,
        "note": "explicit purchaser permission",
    }


def order_req(
    order_id: str = "PO-TEST-1",
    lines: list[dict] | None = None,
    *,
    home: str = "HOME-1",
    purchaser: str = "PUR-TEST",
    ts: str = "2026-12-07T09:00:00Z",
    offers: list[dict] | None = None,
    mode: str = "",
    idempotency_key: str = "",
) -> dict:
    return {
        "order_id": order_id,
        "purchaser_id": purchaser,
        "home_depot_code": home,
        "evaluation_ts": ts,
        "lines": lines or [line_req()],
        "replenishment_offers": offers or [],
        "decision_mode": mode,
        "idempotency_key": idempotency_key,
        "note": "test order",
    }


def offer_req(
    offer_id: str = "RPL-1",
    *,
    depot: str = "HOME-1",
    lot: str = "LOT-BATCH-A",
    eta: str = "2026-12-08T05:00:00Z",
    purity: str = "5N",
    quantity: int = 1,
) -> dict:
    return {
        "offer_id": offer_id,
        "depot_code": depot,
        "lot_code": lot,
        "same_lot_code": lot,
        "species_code": "N2",
        "purity_code": purity,
        "volume_code": "47L",
        "valve_code": "CGA-580",
        "requested_pressure_mpa": 15.0,
        "quantity": quantity,
        "eta_ts": eta,
    }


def build_custom_service(tmpdir: str, cylinders: list[dict], policy: SourcingPolicy | None = None):
    """Build an M8 service over a synthetic catalog with the seeded real hazmat policy."""
    db_path = Path(tmpdir) / "custom_reservation.db"
    vault = HazmatRuleVaultService(db_path=db_path)
    vault.bootstrap_from_file(POLICY_FILE)
    gate = HydrotestHazmatGateService()
    gate.sync_policy(vault.get_active_policy())
    decoder = GasGradeDecoderService()
    catalog = {rec.cylinder_id: rec for rec in (decoder.decode_cylinder(c) for c in cylinders)}
    service = OrderReservationService(
        catalog=catalog,
        gate=gate,
        store=vault.store,
        decoder=decoder,
        policy=policy or SourcingPolicy(),
    )
    return service, vault


class TestSampleOrderDemo(unittest.TestCase):
    """The shipped sample orders exercise every headline scenario end to end."""

    def test_order_demo_six_scenarios_match_design(self) -> None:
        report = run_order_demo_command()
        self.assertEqual(report["mode"], "order-demo")
        self.assertTrue(report["isolated"])
        self.assertEqual(report["order_count"], 6)
        receipts = {r["order_id"]: r for r in report["receipts"]}
        self.assertEqual(set(receipts), {f"PO-DEMO-00{i}" for i in range(1, 7)})

        # Every receipt is JSON-serializable (HTTP/ledger boundary).
        for receipt in report["receipts"]:
            json.dumps(receipt, ensure_ascii=False)
            self.assertTrue(receipt["receipt_id"].startswith("RSV-"))
            self.assertTrue(receipt["config_hash"])

        p1 = receipts["PO-DEMO-001"]
        self.assertEqual(p1["status_code"], STATUS_RESERVED_COMPLETE)
        self.assertEqual(p1["decision_mode"], "HOME_MULTI_LOT")
        self.assertEqual(p1["reserved_bottle_count"], 3)
        self.assertEqual(
            {i["cylinder_id"] for i in p1["items"]},
            {"CYL-SUZ-001", "CYL-SUZ-011", "CYL-SUZ-016"},
        )
        for item in p1["items"]:
            self.assertTrue(item["source_depot_code"])
            self.assertTrue(item["lot_code"])
            self.assertEqual(item["substitution"], {})
            self.assertIn("requested_spec", item)
            self.assertIn("actual_spec", item)
            self.assertEqual(item["gate"]["reason_codes"], ["COMPLIANT_DELIVERABLE"])

        p2 = receipts["PO-DEMO-002"]
        self.assertEqual(p2["status_code"], STATUS_RESERVED_COMPLETE)
        self.assertEqual(p2["decision_mode"], MODE_CROSS_DEPOT)
        by_line = {i["line_id"]: i for i in p2["items"]}
        self.assertEqual(by_line["L1"]["cylinder_id"], "CYL-SUZ-008")
        self.assertEqual(by_line["L1"]["source_depot_code"], "SUZ-FAB1")
        sub = by_line["L1"]["substitution"]
        self.assertEqual(sub["substitution_type"], "HIGH_PURITY")
        self.assertEqual(sub["requested_spec"], "5N")
        self.assertEqual(sub["actual_spec"], "6N")
        self.assertEqual(sub["consent_id"], "CONSENT-H2-5N-TO-6N-20261207-01")
        self.assertEqual(by_line["L2"]["cylinder_id"], "CYL-SHA-006")
        self.assertEqual(by_line["L2"]["source_depot_code"], "SHA-CHEM")

        p3 = receipts["PO-DEMO-003"]
        self.assertEqual(p3["status_code"], STATUS_AWAIT_WAIT)
        self.assertEqual(p3["decision_mode"], MODE_WAIT_SAME_LOT)
        self.assertEqual(p3["reserved_bottle_count"], 0)
        self.assertEqual(p3["items"], [])
        self.assertIn("SAME_LOT_REPLENISHMENT_ONLY_VIABLE_PLAN", p3["decision_rationale"])

        p4 = receipts["PO-DEMO-004"]
        self.assertEqual(p4["status_code"], STATUS_AWAIT_WAIT)
        self.assertIn(
            "SAME_LOT_REPLENISHMENT_PURGE_SAVING_WITHIN_LEAD_TOLERANCE",
            p4["decision_rationale"],
        )
        options = {o["plan_kind"]: o for o in p4["sourcing_options"]}
        self.assertTrue(options["CROSS_IMMEDIATE"]["feasible"])
        self.assertEqual(options["CROSS_IMMEDIATE"]["substitution_count"], 1)
        self.assertTrue(options["WAIT_REPLENISHMENT"]["feasible"])
        self.assertEqual(options["WAIT_REPLENISHMENT"]["distinct_lots"], 1)
        self.assertEqual(options["WAIT_REPLENISHMENT"]["avoidable_purge_changeovers"], 0)

        p5 = receipts["PO-DEMO-005"]
        self.assertEqual(p5["status_code"], STATUS_RESERVED_COMPLETE)
        self.assertEqual(p5["reserved_bottle_count"], 2)
        self.assertIn(
            "REPLENISH_ETA_BEYOND_MAX_WAIT_EARLY_DELIVERY_WINS",
            p5["decision_rationale"],
        )
        self.assertEqual(
            {i["cylinder_id"] for i in p5["items"]},
            {"CYL-SUZ-001", "CYL-SUZ-014"},
        )

        p6 = receipts["PO-DEMO-006"]
        self.assertEqual(p6["status_code"], STATUS_INCOMPLETE)
        self.assertEqual(p6["reserved_bottle_count"], 0)
        diag_l1 = p6["line_diagnostics"][0]
        excluded_ids = {e["cylinder_id"]: e["exclusion_reasons"] for e in diag_l1["excluded_candidates"]}
        self.assertIn("CYL-SUZ-001", excluded_ids)
        self.assertIn("HIGH_PURITY_SUBSTITUTION_CONSENT_REQUIRED", excluded_ids["CYL-SUZ-001"])


class TestPipelineReservationRules(unittest.TestCase):
    """Rule enforcement through the fully wired GasCylinderPipeline + sample catalog."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "pipeline_reservation.db"
        self.pipeline = GasCylinderPipeline(db_path=self.db)
        self.svc = self.pipeline.order_reservation

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load_order(self, order_id: str) -> dict:
        orders = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
        return next(o for o in orders if o["order_id"] == order_id)

    def test_happy_path_persists_receipt_and_items(self) -> None:
        receipt = self.svc.reserve_order(self._load_order("PO-DEMO-001"))
        self.assertTrue(receipt.is_reserved)
        self.assertEqual(self.svc.active_reserved_cylinder_ids(),
                         {"CYL-SUZ-001", "CYL-SUZ-011", "CYL-SUZ-016"})
        recent = self.svc.recent_receipts(limit=10)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["receipt_id"], receipt.receipt_id)
        items = self.svc.list_active_items()
        self.assertEqual(len(items), 3)
        snapshot = Path(self._tmp.name) / "reservation_snapshot.json"
        export = self.svc.export_snapshot(snapshot)
        self.assertEqual(export["receipt_count"], 1)
        self.assertTrue(snapshot.exists())
        self.assertTrue(json.loads(snapshot.read_text(encoding="utf-8"))["receipts"])

    def test_all_or_nothing_short_line_leaves_every_bottle_free(self) -> None:
        # 3 x 6N N2 47 CGA-580 at SUZ: only CYL-SUZ-001 is exact 6N; 014 is 5N.
        order = order_req(
            "PO-SHORT-3",
            [line_req(quantity=3, purity="6N")],
            home="SUZ-FAB1",
            purchaser="PUR-FAB1-SEM",
        )
        receipt = self.svc.reserve_order(order)
        self.assertEqual(receipt.status_code, STATUS_INCOMPLETE)
        self.assertEqual(receipt.reserved_bottle_count, 0)
        self.assertEqual(self.svc.active_reserved_cylinder_ids(), set())

        # The one compliant exact bottle must still be allocatable to a later order.
        follow_up = order_req(
            "PO-SHORT-FOLLOW",
            [line_req(quantity=1, purity="6N")],
            home="SUZ-FAB1",
            purchaser="PUR-FAB1-SEM",
        )
        granted = self.svc.reserve_order(follow_up)
        self.assertEqual(granted.status_code, STATUS_RESERVED_COMPLETE)
        self.assertEqual(
            {i.cylinder_id for i in granted.items}, {"CYL-SUZ-001"}
        )

    def test_heterogeneous_valve_is_rejected_but_matching_valve_succeeds(self) -> None:
        # CYL-SUZ-002 is N2 5N 40L with QF-2A; ordering CGA-580 must reject it.
        bad_valve = order_req(
            "PO-VALVE-BAD",
            [line_req(purity="5N", volume="40L", valve="CGA-580")],
            home="SUZ-FAB1",
        )
        receipt = self.svc.reserve_order(bad_valve)
        self.assertEqual(receipt.status_code, STATUS_INCOMPLETE)
        diag = receipt.line_diagnostics[0]
        by_cyl = {e["cylinder_id"]: e["exclusion_reasons"] for e in diag["excluded_candidates"]}
        self.assertIn("CYL-SUZ-002", by_cyl)
        self.assertIn("HETEROGENEOUS_VALVE_REJECTED", by_cyl["CYL-SUZ-002"])
        self.assertEqual(self.svc.active_reserved_cylinder_ids(), set())

        good_valve = order_req(
            "PO-VALVE-OK",
            [line_req(purity="5N", volume="40L", valve="QF-2A")],
            home="SUZ-FAB1",
        )
        granted = self.svc.reserve_order(good_valve)
        self.assertEqual(granted.status_code, STATUS_RESERVED_COMPLETE)
        self.assertEqual(granted.items[0].cylinder_id, "CYL-SUZ-002")
        self.assertEqual(granted.items[0].source_depot_code, "SUZ-FAB1")

    def test_low_purity_rejected_and_upgrade_needs_matching_consent(self) -> None:
        # qty 2 of 5N N2 47 CGA-580: CYL-SUZ-014 exact 5N; CYL-SUZ-001 is 6N upgrade.
        no_permission = order_req(
            "PO-PURITY-NOCONSENT",
            [line_req(quantity=2, purity="5N", allow_sub=False)],
            home="SUZ-FAB1",
        )
        r1 = self.svc.reserve_order(no_permission)
        self.assertEqual(r1.status_code, STATUS_INCOMPLETE)
        diag = r1.line_diagnostics[0]
        reasons = {e["cylinder_id"]: e["exclusion_reasons"] for e in diag["excluded_candidates"]}
        self.assertIn("HIGH_PURITY_SUBSTITUTION_CONSENT_REQUIRED", reasons["CYL-SUZ-001"])
        # CYL-SUZ-014 (exact) is eligible but the set is still short -> nothing reserved.
        self.assertEqual(self.svc.active_reserved_cylinder_ids(), set())

        flag_without_consent_artifact = order_req(
            "PO-PURITY-FLAGONLY",
            [line_req(quantity=2, purity="5N", allow_sub=True)],
            home="SUZ-FAB1",
        )
        r2 = self.svc.reserve_order(flag_without_consent_artifact)
        self.assertEqual(r2.status_code, STATUS_INCOMPLETE)

        wrong_purchaser_consent = order_req(
            "PO-PURITY-WRONGPURCHASER",
            [line_req(quantity=2, purity="5N", allow_sub=True,
                      consent=consent(purchaser="PUR-OTHER"))],
            home="SUZ-FAB1",
            purchaser="PUR-SUZ-FAB1",
        )
        r3 = self.svc.reserve_order(wrong_purchaser_consent)
        self.assertEqual(r3.status_code, STATUS_INCOMPLETE)
        reasons3 = {e["cylinder_id"]: e["exclusion_reasons"]
                    for e in r3.line_diagnostics[0]["excluded_candidates"]}
        self.assertIn("SUBSTITUTION_CONSENT_INVALID", reasons3["CYL-SUZ-001"])

        with_consent = order_req(
            "PO-PURITY-CONSENT",
            [line_req(quantity=2, purity="5N", allow_sub=True,
                      consent=consent(consent_id="CONSENT-OK-1", purchaser="PUR-SUZ-FAB1"))],
            home="SUZ-FAB1",
            purchaser="PUR-SUZ-FAB1",
        )
        r4 = self.svc.reserve_order(with_consent)
        self.assertEqual(r4.status_code, STATUS_RESERVED_COMPLETE)
        items_by_cyl = {i.cylinder_id: i for i in r4.items}
        self.assertEqual(set(items_by_cyl), {"CYL-SUZ-001", "CYL-SUZ-014"})
        upgraded = items_by_cyl["CYL-SUZ-001"]
        self.assertEqual(upgraded.substitution["requested_spec"], "5N")
        self.assertEqual(upgraded.substitution["actual_spec"], "6N")
        self.assertEqual(upgraded.substitution["consent_id"], "CONSENT-OK-1")
        self.assertEqual(items_by_cyl["CYL-SUZ-014"].substitution, {})

    def test_gate_blocks_expired_hydrotest_and_active_embargo(self) -> None:
        expired = order_req(
            "PO-GATE-HYDRO",
            [line_req(species="AR", purity="5N", volume="40L", valve="DIN-477-6", pressure=15.0)],
            home="WUX-SPEC",
        )
        r1 = self.svc.reserve_order(expired)
        self.assertEqual(r1.status_code, STATUS_INCOMPLETE)
        excluded = {e["cylinder_id"]: e for e in r1.line_diagnostics[0]["excluded_candidates"]}
        self.assertIn("CYL-WUX-004", excluded)
        self.assertIn("HYDROTEST_EXPIRED", excluded["CYL-WUX-004"]["gate_reason_codes"])

        embargoed_nh3 = order_req(
            "PO-GATE-EMBARGO",
            [line_req(species="NH3", purity="5N", volume="47L", valve="DIN-477-6", pressure=4.0)],
            home="WUX-SPEC",
        )
        r2 = self.svc.reserve_order(embargoed_nh3)
        self.assertEqual(r2.status_code, STATUS_INCOMPLETE)
        excluded2 = {e["cylinder_id"]: e for e in r2.line_diagnostics[0]["excluded_candidates"]}
        self.assertIn("CYL-WUX-012", excluded2)
        self.assertIn("CORROSIVE_MANIFOLD_OVERHAUL", excluded2["CYL-WUX-012"]["gate_reason_codes"])

        embargoed_h2 = order_req(
            "PO-GATE-H2",
            [line_req(species="H2", purity="5N", volume="40L", valve="CGA-350", pressure=15.0)],
            home="SHA-CHEM",
            purchaser="PUR-SHA-CHEM",
        )
        r3 = self.svc.reserve_order(embargoed_h2)
        self.assertEqual(r3.status_code, STATUS_INCOMPLETE)
        excluded3 = {e["cylinder_id"]: e for e in r3.line_diagnostics[0]["excluded_candidates"]}
        self.assertIn("CYL-SHA-007", excluded3)
        self.assertIn("REGIONAL_FLAMMABLE_FILL_EMBARGO", excluded3["CYL-SHA-007"]["gate_reason_codes"])

    def test_reserved_cylinder_excluded_from_later_order_and_recall(self) -> None:
        granted = self.svc.reserve_order(self._load_order("PO-DEMO-001"))
        self.assertTrue(granted.is_reserved)

        # The O2 line's only cylinder CYL-SUZ-011 is now held.
        o2_order = order_req(
            "PO-AFTER-RESERVE-O2",
            [line_req(species="O2", purity="5N", volume="40L", valve="CGA-540")],
            home="SUZ-FAB1",
            purchaser="PUR-FAB1-SEM",
        )
        receipt = self.svc.reserve_order(o2_order)
        self.assertEqual(receipt.status_code, STATUS_INCOMPLETE)
        reasons = {e["cylinder_id"]: e["exclusion_reasons"]
                   for e in receipt.line_diagnostics[0]["excluded_candidates"]}
        self.assertIn("CYL-SUZ-011", reasons)
        self.assertIn("CYLINDER_ALREADY_RESERVED", reasons["CYL-SUZ-011"])

        # The legacy multi-path recall API must also hide reserved cylinders.
        outcome, _entry = self.pipeline.execute_recall(
            {
                "query_id": "Q-AFTER-RESERVE",
                "raw_query": "高纯氧气 O2 5N 40L CGA-540 15MPa",
                "target_depot": "SUZ-FAB1",
                "query_ts": "2026-12-07T09:00:00Z",
            }
        )
        pool_ids = {c.cylinder_id for c in outcome.deliverable_pool}
        self.assertNotIn("CYL-SUZ-011", pool_ids)

    def test_release_returns_cylinder_and_allows_rebooking(self) -> None:
        granted = self.svc.reserve_order(self._load_order("PO-DEMO-001"))
        order_id = granted.order_id
        result = self.svc.release_order(order_id=order_id, reason="purchaser_cancel")
        self.assertEqual(result["released_count"], 3)
        self.assertEqual(self.svc.active_reserved_cylinder_ids(), set())
        # Releasing twice is idempotent (second call releases nothing).
        again = self.svc.release_order(order_id=order_id)
        self.assertEqual(again["released_count"], 0)

        rebook = self.svc.reserve_order(self._load_order("PO-DEMO-001"))
        self.assertEqual(rebook.status_code, STATUS_RESERVED_COMPLETE)
        self.assertEqual(
            {i.cylinder_id for i in rebook.items},
            {"CYL-SUZ-001", "CYL-SUZ-011", "CYL-SUZ-016"},
        )

    def test_idempotency_key_replays_original_receipt(self) -> None:
        payload = self._load_order("PO-DEMO-001")
        payload["idempotency_key"] = "IDEM-PO001-UNIQUE"
        first = self.svc.reserve_order(payload)
        second = self.svc.reserve_order(payload)
        self.assertEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(first.reserved_bottle_count, second.reserved_bottle_count)
        receipts = self.svc.recent_receipts(limit=50)
        idem_rows = [r for r in receipts if r.get("idempotency_key") == "IDEM-PO001-UNIQUE"]
        self.assertEqual(len(idem_rows), 1)
        self.assertEqual(len(self.svc.list_active_items()), 3)


class TestConcurrency(unittest.TestCase):
    """Concurrent purchases must never receive the same cylinder."""

    def test_threaded_orders_share_one_service_exactly_one_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = GasCylinderPipeline(db_path=Path(tmp) / "concurrent.db")
            svc = pipeline.order_reservation
            barrier = threading.Barrier(12)
            outcomes: list[dict] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def worker(index: int) -> None:
                barrier.wait()
                payload = order_req(
                    f"PO-CONC-{index:02d}",
                    [line_req(species="O2", purity="5N", volume="40L", valve="CGA-540")],
                    home="SUZ-FAB1",
                    purchaser="PUR-CONC",
                )
                try:
                    receipt = svc.reserve_order(payload)
                    with lock:
                        outcomes.append({"idx": index, "status": receipt.status_code,
                                         "cylinders": [i.cylinder_id for i in receipt.items]})
                except BaseException as exc:  # pragma: no cover - recorded for assertion
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

            self.assertEqual(errors, [])
            self.assertEqual(len(outcomes), 12)
            wins = [o for o in outcomes if o["status"] == STATUS_RESERVED_COMPLETE]
            self.assertEqual(len(wins), 1)
            self.assertEqual(wins[0]["cylinders"], ["CYL-SUZ-011"])
            losses = [o for o in outcomes if o["status"] != STATUS_RESERVED_COMPLETE]
            self.assertEqual(len(losses), 11)
            self.assertEqual(svc.active_reserved_cylinder_ids(), {"CYL-SUZ-011"})

    def test_wal_partial_unique_index_blocks_cross_store_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "race.db"
            store_a = GasWalStore(db_path)
            store_b = GasWalStore(db_path)
            barrier = threading.Barrier(4)
            results: list[str] = []
            results_lock = threading.Lock()

            now = "2026-12-07T09:00:00Z"

            def make_receipt(rid: str) -> dict:
                return {
                    "receipt_id": rid, "order_id": "PO-RACE-DB", "purchaser_id": "P",
                    "status_code": STATUS_RESERVED_COMPLETE, "decision_mode": "HOME_SINGLE_LOT",
                    "config_hash": "h", "rule_version": 1, "total_bottles_required": 1,
                    "reserved_bottle_count": 1, "reserved_at": now, "idempotency_key": "",
                }

            def make_item(rid: str) -> dict:
                return {
                    "receipt_id": rid, "order_id": "PO-RACE-DB", "line_id": "L1",
                    "cylinder_id": "CYL-RACE-ONLY", "source_depot_code": "D1",
                    "lot_code": "LOT-RACE", "sourcing_mode": "HOME_SINGLE_LOT",
                    "requested_spec": {}, "actual_spec": {}, "substitution": {}, "gate": {},
                    "config_hash": "h", "rule_version": 1, "reserved_at": now, "expires_at": "",
                }

            def commit(store: GasWalStore, rid: str) -> None:
                barrier.wait()
                try:
                    store.commit_reservation_receipt(make_receipt(rid), [make_item(rid)])
                    with results_lock:
                        results.append("OK")
                except CylinderAlreadyReservedError:
                    with results_lock:
                        results.append("CLASH")

            threads = [
                threading.Thread(target=commit, args=(store_a if i % 2 == 0 else store_b, f"RSV-RACE-{i}"))
                for i in range(4)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(sorted(results), ["CLASH", "CLASH", "CLASH", "OK"])
            self.assertEqual(store_a.get_active_reserved_cylinder_ids(), {"CYL-RACE-ONLY"})
            items = store_a.list_reservation_items(active_only=True)
            self.assertEqual(len(items), 1)


class TestTradeOffPolicy(unittest.TestCase):
    """Deterministic 等待同批补货(省吹扫) vs 跨仓跨批(早交货) adjudication."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # Home depot holds one exact 5N bottle and one consented 6N upgrade;
        # the order needs 2 bottles -> immediate set relies on the upgrade.
        self.cylinders = [
            raw_cylinder("CYL-HOME-EXACT", "HOME-1", "LOT-H", purity_label="5N"),
            raw_cylinder("CYL-HOME-6N", "HOME-1", "LOT-H2", purity_label="6N"),
            raw_cylinder("CYL-REMOTE-6N", "REMOTE-1", "LOT-R1", purity_label="6N"),
        ]
        self.policy_dict = {
            "decision_mode": "BALANCED",
            "home_delivery_hours": 4.0,
            "cross_depot_transit_hours": 30.0,
            "depot_transit_hours": {},
            "wait_max_hours": 72.0,
            "cross_earlier_threshold_hours": 24.0,
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _service(self, policy: SourcingPolicy | None = None):
        svc, _vault = build_custom_service(
            self._tmp.name, self.cylinders, policy or SourcingPolicy.from_dict(self.policy_dict)
        )
        return svc

    def _qty2_order(self, eta: str, mode: str = "", consent_ok: bool = True) -> dict:
        return order_req(
            "PO-TRADE",
            [line_req(
                quantity=2, purity="5N", allow_sub=True,
                consent=consent(consent_id="CONSENT-TRADE", purchaser="PUR-TEST") if consent_ok else None,
            )],
            offers=[offer_req(eta=eta, lot="LOT-H")],
            mode=mode,
        )

    def test_balanced_near_same_lot_wait_wins_and_reserves_nothing(self) -> None:
        svc = self._service()
        # Offer ETA +20h; immediate home set delivers in 4h -> gap 16h <= 24h.
        receipt = svc.reserve_order(self._qty2_order("2026-12-08T05:00:00Z"))
        self.assertEqual(receipt.status_code, STATUS_AWAIT_WAIT)
        self.assertEqual(receipt.decision_mode, MODE_WAIT_SAME_LOT)
        self.assertEqual(receipt.items, ())
        self.assertEqual(svc.active_reserved_cylinder_ids(), set())
        options = {o["plan_kind"]: o for o in receipt.sourcing_options}
        wait = options["WAIT_REPLENISHMENT"]
        self.assertEqual(wait["distinct_lots"], 1)
        self.assertEqual(wait["substitution_count"], 0)
        immediate = options["CROSS_IMMEDIATE"]
        self.assertEqual(immediate["substitution_count"], 1)

    def test_balanced_threshold_boundary_is_inclusive(self) -> None:
        svc = self._service()
        # +28h wait vs 4h immediate -> gap exactly 24h -> wait still wins (<=).
        receipt = svc.reserve_order(self._qty2_order("2026-12-08T13:00:00Z"))
        self.assertEqual(receipt.status_code, STATUS_AWAIT_WAIT)
        self.assertIn(
            "SAME_LOT_REPLENISHMENT_PURGE_SAVING_WITHIN_LEAD_TOLERANCE",
            receipt.decision_rationale,
        )

    def test_balanced_gap_beyond_threshold_picks_immediate(self) -> None:
        svc = self._service()
        # +29h wait -> gap 25h > 24h -> immediate complete set reserved now.
        receipt = svc.reserve_order(self._qty2_order("2026-12-08T14:00:00Z"))
        self.assertEqual(receipt.status_code, STATUS_RESERVED_COMPLETE)
        self.assertEqual(receipt.reserved_bottle_count, 2)
        self.assertIn("CROSS_DEPOT_DELIVERY_ADVANTAGE_EXCEEDS_LEAD_TOLERANCE",
                      receipt.decision_rationale)
        self.assertEqual(svc.active_reserved_cylinder_ids(),
                         {"CYL-HOME-EXACT", "CYL-HOME-6N"})

    def test_balanced_wait_beyond_max_window_picks_immediate(self) -> None:
        svc = self._service()
        # +80h > wait_max 72h.
        receipt = svc.reserve_order(self._qty2_order("2026-12-10T17:00:00Z"))
        self.assertEqual(receipt.status_code, STATUS_RESERVED_COMPLETE)
        self.assertIn("REPLENISH_ETA_BEYOND_MAX_WAIT_EARLY_DELIVERY_WINS",
                      receipt.decision_rationale)

    def test_earliest_delivery_mode_reserves_immediate_when_faster(self) -> None:
        svc = self._service()
        receipt = svc.reserve_order(self._qty2_order("2026-12-08T05:00:00Z", mode="EARLIEST_DELIVERY"))
        self.assertEqual(receipt.status_code, STATUS_RESERVED_COMPLETE)
        self.assertIn("EARLIEST_DELIVERY_POLICY_FORCES_IMMEDIATE_RESERVATION",
                      receipt.decision_rationale)

    def test_min_purge_mode_prefers_in_window_same_lot_wait(self) -> None:
        svc = self._service()
        # +29h would lose under BALANCED, but MIN_PURGE_COST takes the same-lot wait.
        receipt = svc.reserve_order(self._qty2_order("2026-12-08T14:00:00Z", mode="MIN_PURGE_COST"))
        self.assertEqual(receipt.status_code, STATUS_AWAIT_WAIT)
        self.assertIn("MIN_PURGE_COST_POLICY_SELECTS_SAME_LOT_WAIT", receipt.decision_rationale)

    def test_home_only_mode_never_sources_cross_depot(self) -> None:
        # Only REMOTE-1 stock remains; HOME_ONLY must not source it.
        svc, _vault = build_custom_service(
            self._tmp.name, [self.cylinders[2]], SourcingPolicy.from_dict(self.policy_dict)
        )
        receipt = svc.reserve_order(order_req(
            "PO-HOME-ONLY-CROSS",
            [line_req(purity="6N", allow_sub=False)],
            home="HOME-1",
            mode="HOME_ONLY",
        ))
        self.assertEqual(receipt.status_code, STATUS_INCOMPLETE)
        self.assertIn("NO_COMPLETE_SET_ACROSS_ALL_SOURCING_OPTIONS", receipt.decision_rationale)

        # A home replenishment offer is the only viable HOME_ONLY path -> wait.
        with_offer = order_req(
            "PO-HOME-ONLY-WAIT",
            [line_req(purity="5N")],
            home="HOME-1",
            offers=[offer_req(eta="2026-12-08T05:00:00Z", lot="LOT-H")],
            mode="HOME_ONLY",
        )
        receipt2 = svc.reserve_order(with_offer)
        self.assertEqual(receipt2.status_code, STATUS_AWAIT_WAIT)
        self.assertIn("HOME_ONLY_POLICY_WAITS_FOR_LOCAL_REPLENISHMENT", receipt2.decision_rationale)

    def test_exact_home_complete_set_short_circuits_wait_comparison(self) -> None:
        svc = self._service()
        # qty 1 is exactly covered by CYL-HOME-EXACT even though a near same-lot
        # offer exists; the order is 齐套 at home and must be reserved immediately.
        payload = order_req(
            "PO-HOME-EXACT",
            [line_req(quantity=1, purity="5N", allow_sub=False)],
            offers=[offer_req(eta="2026-12-07T21:00:00Z", lot="LOT-H")],
        )
        receipt = svc.reserve_order(payload)
        self.assertEqual(receipt.status_code, STATUS_RESERVED_COMPLETE)
        self.assertEqual(receipt.items[0].cylinder_id, "CYL-HOME-EXACT")
        self.assertIn("HOME_DEPOT_COMPLETE_SET_RESERVED", receipt.decision_rationale)


class TestOrderParsingAndHttpCli(unittest.TestCase):
    """Parsing helpers, live HTTP API and CLI entrypoints."""

    def test_order_from_dict_decodes_raw_query_line(self) -> None:
        decoder = GasGradeDecoderService()
        payload = {
            "order_id": "PO-RAW-1",
            "purchaser_id": "PUR-X",
            "home_depot_code": "SUZ-FAB1",
            "evaluation_ts": "2026-12-07T09:00:00Z",
            "lines": [
                {"line_id": "L1", "raw_query": "5N 氮气 47L CGA-580 15MPa", "quantity": 2}
            ],
        }
        order = order_from_dict(payload, decoder)
        self.assertEqual(order.lines[0].species_code, "N2")
        self.assertEqual(order.lines[0].purity_code, "5N")
        self.assertEqual(order.lines[0].volume_code, "47L")
        self.assertEqual(order.lines[0].valve_code, "CGA-580")
        self.assertEqual(order.total_bottles, 2)

    def test_order_validation_rejects_bad_payload(self) -> None:
        with self.assertRaises(Exception):
            order_from_dict({"order_id": "X", "home_depot_code": "H", "lines": []})
        with self.assertRaises(Exception):
            order_from_dict({"order_id": "X", "home_depot_code": "H",
                             "lines": [{"line_id": "L1", "species_code": "N2"}]})

    def test_live_http_order_reserve_receipts_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, db_path=Path(tmp) / "http_orders.db")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                st_routes, routes = http_json(f"{base}/routes")
                self.assertEqual(st_routes, 200)
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/v1/gas/orders/reserve", paths)
                self.assertIn("/api/v1/gas/orders/release", paths)
                self.assertIn("/api/v1/gas/orders/receipts/recent", paths)
                self.assertGreaterEqual(len(routes["routes"]), 9)

                order = next(o for o in json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
                             if o["order_id"] == "PO-DEMO-001")
                st, receipt = http_json(f"{base}/api/v1/gas/orders/reserve", method="POST", body=order)
                self.assertEqual(st, 200)
                self.assertEqual(receipt["status_code"], STATUS_RESERVED_COMPLETE)
                self.assertEqual(receipt["reserved_bottle_count"], 3)
                self.assertTrue(all(i["source_depot_code"] and i["lot_code"] for i in receipt["items"]))

                st_bad, bad = http_json(
                    f"{base}/api/v1/gas/orders/reserve",
                    method="POST",
                    body={"order_id": "PO-BAD", "home_depot_code": "H", "lines": []},
                )
                self.assertEqual(st_bad, 400)
                self.assertEqual(bad["error"], "ORDER_INVALID")

                st_list, listed = http_json(f"{base}/api/v1/gas/orders/receipts/recent?limit=10")
                self.assertEqual(st_list, 200)
                self.assertEqual(listed["count"], 1)

                st_h, health = http_json(f"{base}/healthz")
                self.assertEqual(st_h, 200)
                self.assertEqual(health["active_reservation_count"], 3)

                st_rel, released = http_json(
                    f"{base}/api/v1/gas/orders/release",
                    method="POST",
                    body={"order_id": "PO-DEMO-001", "reason": "test-cancel", "actor": "pytest"},
                )
                self.assertEqual(st_rel, 200)
                self.assertEqual(released["released_count"], 3)

                st_h2, health2 = http_json(f"{base}/healthz")
                self.assertEqual(health2["active_reservation_count"], 0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_cli_order_demo_and_reserve_order_main(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["order-demo"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["mode"], "order-demo")
        self.assertEqual(report["order_count"], 6)

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cli_orders.db"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli_main([
                    "--db", str(db),
                    "reserve-order",
                    "--orders-json", str(ORDERS_FILE),
                    "--order-id", "PO-DEMO-002",
                ])
            self.assertEqual(rc, 0)
            receipt = json.loads(out.getvalue())
            self.assertEqual(receipt["status_code"], STATUS_RESERVED_COMPLETE)
            self.assertEqual(receipt["decision_mode"], MODE_CROSS_DEPOT)
            self.assertEqual(receipt["reserved_bottle_count"], 2)

            # Release via CLI too.
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc = cli_main([
                    "--db", str(db),
                    "release-order",
                    "--order-id", "PO-DEMO-002",
                    "--reason", "cli-test",
                ])
            self.assertEqual(rc, 0)
            released = json.loads(out2.getvalue())
            self.assertEqual(released["released_count"], 2)


if __name__ == "__main__":
    unittest.main()
