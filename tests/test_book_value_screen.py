import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import screener_pipeline as books
import screener_pipeline as traps

ASOF = "2024-11-15"
END = "2024-09-30"
ACC = "0000000001-24-000119"
CIK = "0000000001"


def point(value, end=END, filed="2024-11-01", **other):
    return dict(val=value, end=end, filed=filed, form="10-Q", accn=ACC, **other)


class BookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        name = "CIK" + CIK + ".json"
        for sub in ("companyfacts", "submissions"):
            (self.root / sub).mkdir()
        self.sub = self.root / "submissions" / name
        self.sub.write_text(json.dumps({"cik": 1, "filings": {"files": [], "recent": {
            "form": ["10-Q"], "reportDate": [END], "filingDate": ["2024-11-01"], "accessionNumber": [ACC]}}}))
        self.fpath = self.root / "companyfacts" / name
        self.tags = {tag: {"units": {"USD": [point(val)]}} for tag, val in
                     {"Assets": 300, "Liabilities": 150, "AssetsCurrent": 240, "StockholdersEquity": 100,
                      "Goodwill": 0, "IntangibleAssetsNetExcludingGoodwill": 0}.items()}

    def screen(self, cap, **kw):
        self.fpath.write_text(json.dumps({"cik": 1, "entityName": "Synthetic", "facts": {"us-gaap": self.tags}}))
        return books.screen_universe([{"cik": 1, "symbol": "T", "market_cap": cap}], ASOF, self.root, **kw)["results"][0]

    def test_independent_thresholds(self):
        row = self.screen("85")
        self.assertEqual(row["hit_routes"], ["ncav"])
        self.assertTrue(row["below_book_value"])
        self.assertTrue(row["below_tangible_book_value"])
        self.assertFalse(row["ncav_at_two_thirds"])
        self.assertTrue(self.screen(60)["ncav_at_two_thirds"])
        self.assertFalse(self.screen("60.001")["ncav_at_two_thirds"])
        self.assertIn("ncav", self.screen(90)["hit_routes"])
        self.assertNotIn("ncav", self.screen("90.01")["hit_routes"])
        self.assertEqual(self.screen("84.999")["hit_routes"], ["ncav", "tbv", "book_value"])
        self.tags["Liabilities"]["units"]["USD"][0]["val"] = 180
        self.assertNotIn("book_value", self.screen(84)["hit_routes"])

    def test_wrong_date_accession_currency_cannot_supply_tangible_book(self):
        for changes, unit in [({"end": "2024-06-30"}, "USD"), ({"accn": "different"}, "USD"),
                              ({"filed": "2024-12-01"}, "USD"), ({}, "EUR")]:
            orig = point(0)
            orig.update(changes)
            self.tags["Goodwill"] = {"units": {unit: [orig]}}
            r = self.screen(70)
            self.assertFalse(r["tbv_exact"])
            self.assertIsNone(r["p_to_tbv"])
            self.assertNotIn("tbv", r["hit_routes"])
        self.assertEqual(self.screen(20, max_age_days=10)["status"], "insufficient")

    def test_equity_fallback_and_senior_claims_flagged(self):
        del self.tags["StockholdersEquity"]
        self.tags["PreferredStockLiquidationPreference"] = {"units": {"USD": [point(25)]}}
        r = self.screen(50)
        self.assertEqual(r["book_value_usd"], "150")
        self.assertIn("review_PreferredStockLiquidationPreference", r["flags"])
        self.assertIn("residual_equity_may_include_noncontrolling_interests", r["flags"])

    def test_consolidated_intangibles_and_complete_liability_parts_equal_filed_totals(self):
        for tag in ("Goodwill", "IntangibleAssetsNetExcludingGoodwill", "Liabilities"):
            del self.tags[tag]
        for tag, value in (("IntangibleAssetsNetIncludingGoodwill", 20), ("LiabilitiesCurrent", 80),
                           ("LiabilitiesNoncurrent", 70)):
            self.tags[tag] = {"units": {"USD": [point(value)]}}
        row = self.screen(60)
        self.assertTrue(row["tbv_exact"])
        self.assertEqual((row["tangible_book_value_usd"], row["ncav_usd"]), ("80", "90"))
        self.assertEqual(row["liabilities_basis"], "LiabilitiesCurrent_plus_LiabilitiesNoncurrent")
        self.assertEqual(row["intangibles_basis"], "IntangibleAssetsNetIncludingGoodwill")
        self.tags["LiabilitiesNoncurrent"]["units"]["USD"][0]["accn"] = "wrong accession"
        self.assertIsNone(self.screen(60)["ncav_usd"])

    def test_inconsistent_totals_do_not_produce_a_false_match(self):
        for tag, value in (("IntangibleAssetsNetIncludingGoodwill", 20), ("LiabilitiesCurrent", 80),
                           ("LiabilitiesNoncurrent", 40)):
            self.tags[tag] = {"units": {"USD": [point(value)]}}
        row = self.screen(60)
        self.assertEqual(row["status"], "insufficient")
        self.assertIsNone(row["ncav_usd"])
        self.assertFalse(row["tbv_exact"])
        self.assertIn("inconsistent_components_IntangibleAssetsNetIncludingGoodwill", row["flags"])
        self.assertIn("inconsistent_components_Liabilities", row["flags"])
        del self.tags["Goodwill"]
        self.tags["IntangibleAssetsNetExcludingGoodwill"]["units"]["USD"][0]["val"] = 500
        self.assertFalse(self.screen(60)["tbv_exact"])

    def test_material_share_changes_and_splits_are_dated_and_independent(self):
        shares = {"units": {"shares": [point(500, END), point(1250, "2024-10-01"),
                                      point(500, "2024-10-15"), point(300, "2025-06-01", filed="2025-06-15")]}}
        facts = {"cik": CIK, "facts": {"us-gaap": {"CommonStockSharesOutstanding": shares}}}
        candidate = {"cik": CIK, "symbol": "T", "period_end": END,
                     "split_dates": "2024-09-30,2024-10-10,2026-01-01"}
        result = traps.evaluate_candidate(candidate, facts, None, ASOF)
        self.assertEqual(result["tier_3_status"], "caution")
        events = result["post_period_share_events"]
        self.assertEqual([e["date"] for e in events if e["type"] == "reported_split"], ["2024-10-10"])
        self.assertEqual({e["later"] for e in events if e["type"] == "outstanding_share_change"},
                         {"2024-10-01", "2024-10-15"})

    def test_latest_quarter_wins_and_missing_capex_is_not_zero(self):
        gaap = {k: {"units": {"USD": v}} for k, v in {
            "CashAndCashEquivalentsAtCarryingValue": [point(50)],
            "NetCashProvidedByUsedInOperatingActivities": [point(40, end="2023-12-31", filed="2024-03-01", start="2023-01-01"),
                                                            point(-30, start="2024-01-01")],
            "PaymentsToAcquirePropertyPlantAndEquipment": [point(0, start="2023-01-01", end="2023-12-31", filed="2024-03-01")],
            "ShortTermInvestments": [point(2000, end="2026-01-01")],
        }.items()}
        r = traps.compute_cash_runway({"facts": {"us-gaap": gaap}}, ASOF)
        self.assertEqual(r["period_end"], END)
        self.assertEqual(r["status"], "operating_burn_proxy")
        self.assertIsNone(r["annualized_fcf_usd"])
        self.assertIsNone(r["liquid_cash_usd"])
        self.assertIn("reported_cash_only", r["runway_basis"])

    def test_no_facts_or_incomplete_dilution_index_cannot_pass(self):
        res = traps.evaluate_candidate({"symbol": "T", "cik": CIK}, None, None, ASOF)
        self.assertEqual(res["tier_3_status"], "caution")
        self.assertIsNone(res["f_score"])
        self.assertIsNone(res["dilution_count"])
        sub = json.loads(self.sub.read_bytes())
        archive = "CIK" + CIK + "-submissions-001.json"
        sub["filings"]["files"] = [{"name": archive, "filingFrom": "2024-07-01", "filingTo": "2024-10-31"}]
        self.sub.write_text(json.dumps(sub))
        _, partial = traps._load_sec_pair(CIK, self.root, as_of=ASOF)
        self.assertIsNone(traps.scan_dilution_filings(partial, ASOF)["count"])
        (self.sub.parent / archive).write_text(json.dumps({"form": ["S-3"], "filingDate": ["2024-07-15"],
                                                          "accessionNumber": ["0000000001-24-000003"]}))
        _, full = traps._load_sec_pair(CIK, self.root, as_of=ASOF)
        self.assertEqual(traps.scan_dilution_filings(full, ASOF)["count"], 1)

    def test_form_8k_requires_dated_item_302_and_separates_post_share_observation(self):
        accs = [f"0000000001-24-{n:06d}" for n in range(6)]
        rows = {"form": ["8-K", "8-K/A", "8-K", "8-K", "10-Q", "S-3"],
                "filingDate": ["2024-10-28", "2024-11-06", "2024-11-08", "2024-11-20", END, "2024-11-12"],
                "accessionNumber": accs, "items": ["1.01,3.02", "3.02,9.01", "3.020,13.02", "3.02", "3.02", ""]}
        sub = {"cik": CIK, "filings": {"recent": rows, "files": [
            {"name": "archive", "filingFrom": END, "filingTo": "2024-11-11"}]}, "_archives": {"archive": rows}}
        res = traps.evaluate_candidate({"symbol": "T", "cik": CIK, "shares_date": "2024-11-01"}, None, sub, ASOF)
        dilution = res["dilution"]
        self.assertEqual((dilution["count"], dilution["registration_prospectus_count"], dilution["item_3_02_count"]), (3, 1, 2))
        self.assertEqual([d["accession"] for d in dilution["item_3_02_filed_after_share_count"]], [accs[1]])
        self.assertIn("item_3_02_filed_after_market_cap_share_observation", res["flags"])
        del rows["items"]
        partial = traps.scan_dilution_filings(sub, ASOF)
        self.assertEqual(partial["registration_prospectus_count"], 1)
        self.assertIsNone(partial["item_3_02_count"])
        self.assertIsNone(partial["count"])
        self.assertEqual(partial["unknown_8k_item_rows"], 3)

    def test_score_and_shares_use_no_future_observations_or_eps_weighted_shares(self):
        gaap = {"NetIncomeLoss": {"units": {"USD": [point(100, end="2026-09-30", start="2025-10-01")]}},
                "WeightedAverageNumberOfSharesOutstandingBasic": {"units": {"shares": [point(200)]}}}
        facts = {"facts": {"us-gaap": gaap}}
        self.assertIsNone(traps.compute_piotroski_f_score(facts, ASOF)["f_score"])
        self.assertEqual(traps.share_points(facts["facts"], ASOF), {})

    def test_listing_notices_stay_separate_from_equity_sales_and_require_exact_item(self):
        ids = [f"0000000001-24-{n:06d}" for n in range(5)]
        recent = {"form": ["8-K", "8-K/A", "8-K", "8-K", "10-Q"], "accessionNumber": ids,
                  "filingDate": ["2024-11-01", "2024-11-04", "2024-11-08", "2024-11-16", "2024-11-14"],
                  "items": ["3.01,9.01", "3.01,3.02", "13.01,3.010", "3.01", "3.01"]}
        r = traps.evaluate_candidate({"symbol": "T", "cik": CIK}, None, {"filings": {"recent": recent}}, ASOF)
        self.assertEqual(r["dilution_count"], 1)
        self.assertEqual([x["accession"] for x in r["dilution"]["item_3_01_listing_notices"]], [ids[1], ids[0]])
        self.assertIn("listing_compliance_or_transfer_item_3_01_verify_current_status", r["flags"])

    def test_separately_disclosed_intangibles_and_combined_capex_are_never_double_counted(self):
        def annual_cash(value):
            return {"units": {"USD": [point(value, start="2024-01-01")]}}
        gaap = {"CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [point(100)]}},
                "NetCashProvidedByUsedInOperatingActivities": annual_cash(8),
                "PaymentsToAcquirePropertyPlantAndEquipment": annual_cash(5),
                "PaymentsToAcquireIntangibleAssets": annual_cash(7)}
        def run():
            return traps.compute_cash_runway({"facts": {"us-gaap": gaap}}, ASOF)
        result = run()
        self.assertEqual((result["capex_period_usd"], result["status"]), ("12", "burning_cash"))
        gaap["PaymentsToAcquireProductiveAssets"] = annual_cash(12)
        self.assertEqual(run()["capex_period_usd"], "12")
        gaap["PaymentsToAcquireProductiveAssets"] = annual_cash(7)
        self.assertIsNone(run()["annualized_fcf_usd"])
        del gaap["PaymentsToAcquireProductiveAssets"], gaap["PaymentsToAcquirePropertyPlantAndEquipment"]
        self.assertIsNone(run()["annualized_fcf_usd"])


if __name__ == "__main__":
    unittest.main()
