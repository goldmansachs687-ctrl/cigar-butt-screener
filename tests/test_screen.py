"""Purely synthetic boundary cases. No issuer observations or price data."""
import hashlib
import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import screen


def fact(value, unit="USD", source="statement"):
    return {"v": str(value), "unit": unit, "src": source}


def source(observed, available, kind):
    item = {"observed": observed, "available": available, "kind": kind,
            "url": "https://example.invalid/synthetic", "locator": "Synthetic boundary case"}
    if kind == "assumption":
        item["rationale"] = "Synthetic recovery range to test the calculation"
    return item


def deductions(base, stress):
    return {key: {"base": fact(base if key == "liabilities" else 0),
                  "stress": fact(stress if key == "liabilities" else 0)} for key in screen.DEDUCTIONS}


def asset(asset_id, amount, base, stress):
    return {"id": asset_id, "amount": fact(amount),
            "base": fact(base, "ratio", "assumption"), "stress": fact(stress, "ratio", "assumption")}


def lot():
    return {"id": "listed-stake", "shares": fact(20, "shares"), "close": fact(10, "USD/share", "quote"),
            "base": fact("0.9", "ratio", "assumption"), "stress": fact("0.8", "ratio", "assumption")}


def document():
    issuer = {
        "id": "SYNTHETIC", "period_end": "2025-03-31", "currency": "USD", "all_common_classes": True,
        "sources": {
            "statement": source("2025-03-31", "2025-04-24", "filing"),
            "registry": source("2025-06-01", "2025-06-02", "shares"),
            "quote": source("2025-06-30", "2025-06-30", "raw_close"),
            "assumption": source("2025-06-25", "2025-06-25", "assumption"),
        },
        "equity": [
            {"id": "A", "shares": fact(8, "shares", "registry"), "close": fact(10, "USD/share", "quote")},
            {"id": "B", "shares": fact(2, "shares", "registry"), "close": fact(5, "USD/share", "quote")},
        ],
        "routes": {
            "ncav": {"basis": "consolidated", "current_assets": fact(220), "total_liabilities": fact(65),
                     "preferred": fact(10), "outside_interests": fact(10)},
            "asset": {"basis": "consolidated", "scope_note": "Synthetic consolidated scope",
                      "assets": [asset("inventory", 200, "0.9", "0.8")], "deductions": deductions(40, 50)},
            "holdco": {"basis": "parent_only", "scope_note": "Synthetic parent-only scope", "lots": [lot()],
                       "assets": [asset("cash", 20, 1, 1)], "deductions": deductions(45, 50)},
        },
    }
    return {"version": 1, "as_of": "2025-06-30", "issuers": [issuer]}


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.doc = document()
        self.issuer = self.doc["issuers"][0]
        self.routes = self.issuer["routes"]

    def report(self):
        return screen.run(json.dumps(self.doc).encode())

    def row(self):
        return self.report()["results"][0]

    def test_three_routes_and_all_common_market_cap(self):
        report = self.report()
        issuer = report["results"][0]
        self.assertEqual(issuer["market_cap"], 90)
        n, a, h = [issuer["routes"][k] for k in ("ncav", "asset", "holdco")]
        self.assertEqual((n["reported_ncav"], n["common_ncav"], n["status"]), (155, 135, "numerical_match"))
        self.assertEqual((a["base_nav"], a["stress_nav"], a["status"]), (140, 110, "base_only"))
        self.assertEqual((h["gross_listed_value"], h["base_nav"], h["stress_nav"], h["status"]),
                         (200, 155, 130, "numerical_match"))
        self.assertEqual(h["gross_coverage"], Decimal(200) / 90)
        self.assertEqual(h["gross_discount"], Decimal("0.55"))
        self.assertEqual(issuer["review"], "not_human_verified")
        self.assertEqual(report["route_counts"], {"numerical_match": 2, "base_only": 1})
        self.assertEqual(issuer["audit"]["holdco.lots.listed-stake.close"]["src"], "quote")
        self.assertEqual(report["input_sha256"], hashlib.sha256(json.dumps(self.doc).encode()).hexdigest())

    def test_ncav_threshold_is_inclusive_and_uses_senior_claims(self):
        self.assertEqual(self.row()["routes"]["ncav"]["status"], "numerical_match")
        self.routes["ncav"]["preferred"]["v"] = "10.01"
        self.doc["min_discount"] = 0
        self.assertEqual(self.row()["routes"]["ncav"]["status"], "no_match")
        self.routes["ncav"].pop("outside_interests")
        self.assertEqual(self.row()["routes"]["ncav"]["status"], "incomplete")

    def test_negative_ncav_stops_on_upper_bound_even_if_senior_claim_unknown(self):
        n = self.routes["ncav"]
        n["current_assets"]["v"] = "50"
        n.pop("outside_interests")
        result = self.row()["routes"]["ncav"]
        self.assertEqual((result["status"], result["reported_ncav"]), ("no_match", -15))
        self.assertNotIn("common_ncav", result)

    def test_missing_market_cap_does_not_hide_a_conclusive_ncav_rejection(self):
        self.issuer.pop("equity")
        self.routes["ncav"]["current_assets"]["v"] = "50"
        result = self.row()
        self.assertEqual(result["routes"]["ncav"]["status"], "no_match")
        self.assertEqual(result["routes"]["holdco"]["status"], "incomplete")
        self.assertIsNone(result["market_cap"])

    def test_positive_ncav_demands_same_report_period(self):
        self.issuer["sources"]["earlier"] = source("2024-12-31", "2025-02-17", "filing")
        self.routes["ncav"]["total_liabilities"]["src"] = "earlier"
        self.assertEqual(self.row()["routes"]["ncav"]["status"], "incomplete")

    def test_same_period_different_filing_cannot_supply_the_two_totals(self):
        earlier_version = dict(self.issuer["sources"]["statement"])
        earlier_version["url"] = "https://example.invalid/other-version"
        self.issuer["sources"]["other-version"] = earlier_version
        self.routes["ncav"]["total_liabilities"]["src"] = "other-version"
        self.assertEqual(self.row()["routes"]["ncav"]["status"], "incomplete")

    def test_analyst_assumption_cannot_supply_reported_totals_or_stake_quantity(self):
        assumed = dict(self.issuer["sources"]["statement"], kind="assumption", rationale="Synthetic disputed estimate")
        self.issuer["sources"]["assumed"] = assumed
        self.routes["ncav"]["current_assets"]["src"] = "assumed"
        self.routes["holdco"]["lots"][0]["shares"]["src"] = "assumed"
        r = self.row()["routes"]
        self.assertEqual(r["ncav"]["status"], "incomplete")
        self.assertEqual(r["holdco"]["status"], "incomplete")
        self.assertNotIn("gross_listed_value", r["holdco"])

    def test_whitespace_source_id_never_crashes_the_batch(self):
        self.routes["ncav"]["current_assets"]["src"] = " statement "
        r = self.row()["routes"]
        self.assertIn(r["ncav"]["status"], ("incomplete", "numerical_match"))
        self.assertEqual(r["asset"]["status"], "base_only")

    def test_consolidated_stake_or_parent_only_ncav_is_rejected(self):
        self.routes["holdco"]["basis"] = "consolidated"
        self.routes["ncav"]["basis"] = "parent_only"
        r = self.row()["routes"]
        self.assertEqual(r["ncav"]["status"], "incomplete")
        self.assertEqual(r["holdco"]["status"], "incomplete")

    def test_realization_can_fail_even_when_the_gross_stake_exceeds_cap(self):
        self.routes["holdco"]["deductions"] = deductions(230, 250)
        h = self.row()["routes"]["holdco"]
        self.assertTrue(h["gross_exceeds_cap"])
        self.assertEqual((h["base_nav"], h["stress_nav"], h["status"]), (-30, -70, "no_match"))
        self.assertIsNone(h["base_discount"])
        self.assertIsNone(h["stress_discount"])

    def test_unknown_cost_preserves_only_the_gross_lead(self):
        self.routes["holdco"]["deductions"].pop("incremental_tax")
        h = self.row()["routes"]["holdco"]
        self.assertEqual(h["status"], "gross_lead_only")
        self.assertEqual(h["gross_listed_value"], 200)
        self.assertNotIn("base_nav", h)

    def test_duplicate_economic_interest_either_within_or_across_tables(self):
        self.routes["asset"]["assets"].append(asset("inventory", 22, 1, 1))
        self.routes["holdco"]["assets"][0]["id"] = "listed-stake"
        r = self.row()["routes"]
        self.assertEqual(r["asset"]["status"], "incomplete")
        self.assertNotIn(r["holdco"]["status"], ("numerical_match", "base_only"))
        self.assertNotIn("base_nav", r["holdco"])

    def test_surrounding_whitespace_cannot_evade_cross_table_overlap(self):
        self.routes["holdco"]["assets"][0]["id"] = " listed-stake "
        h = self.row()["routes"]["holdco"]
        self.assertNotIn(h["status"], ("numerical_match", "base_only"))
        self.assertNotIn("base_nav", h)

    def test_future_reporting_period_cannot_pass_any_route(self):
        self.issuer["period_end"] = "2025-12-31"
        result = self.row()
        self.assertFalse(any(v["status"] in ("numerical_match", "base_only") for v in result["routes"].values()))

    def test_release_after_cutoff_blocks_only_routes_that_use_it(self):
        self.issuer["sources"]["late"] = source("2025-03-31", "2025-07-01", "filing")
        self.routes["ncav"]["preferred"]["src"] = "late"
        r = self.row()["routes"]
        self.assertEqual(r["ncav"]["status"], "incomplete")
        self.assertEqual(r["holdco"]["status"], "numerical_match")

    def test_price_kind_currency_date_and_class_list(self):
        for mistake in ("adjusted_price", "wrong_currency", "prior_session", "class_list", "zero_shares"):
            with self.subTest(mistake=mistake):
                d = document()
                i = d["issuers"][0]
                if mistake == "adjusted_price":
                    i["sources"]["quote"]["kind"] = "adjusted_close"
                elif mistake == "wrong_currency":
                    i["equity"][0]["close"]["unit"] = "EUR/share"
                elif mistake == "prior_session":
                    i["sources"]["quote"]["observed"] = "2025-06-27"
                elif mistake == "class_list":
                    i["all_common_classes"] = False
                else:
                    i["equity"][0]["shares"]["v"] = "0"
                r = screen.run(json.dumps(d).encode())
                self.assertEqual(r["results"][0]["status"], "incomplete")
                self.assertEqual(r["incomplete_issuer_count"], 1)

    def test_vintage_can_be_tightened(self):
        self.doc["max_age_days"] = 10
        self.assertEqual(self.row()["status"], "incomplete")

    def test_non_conservative_stress_scenarios_are_flagged(self):
        self.routes["asset"]["assets"][0]["stress"]["v"] = "0.99"
        self.routes["holdco"]["deductions"]["liabilities"]["stress"]["v"] = "40"
        r = self.row()["routes"]
        self.assertEqual(r["asset"]["status"], "incomplete")
        self.assertEqual(r["holdco"]["status"], "gross_lead_only")

    def test_duplicate_json_keys_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            screen.run(b'{"version":1,"version":1}')


if __name__ == "__main__":
    unittest.main()
