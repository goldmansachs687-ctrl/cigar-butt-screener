import copy
import csv
import hashlib
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import screener_pipeline as exporter
import screen
import daily_scan


AS_OF = "2026-12-01"
END = "2026-09-30"


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.universe, self.books, self.records, self.tiers = [], [], [], []
        for i, symbol in enumerate(("OP", "POS", "BIO", "UKN", "RISK"), 1):
            cik = str(i).zfill(10)
            url = f"https://example.invalid/{cik}/10q"
            acc = f"{cik}-26-000001"
            u = dict(symbol=symbol, cik=cik, currency="USD", price_date=AS_OF, universe_date=AS_OF,
                     cap_calculation_basis="single_common_class_shares_x_close", cap_basis="all_common_classes_raw_close",
                     shares="5", as_traded_close="2", market_cap="10", cap_source="https://example.invalid/close",
                     shares_source=url, shares_date="2026-11-01", shares_filed="2026-11-07", shares_tag="dei:EntityCommonStockSharesOutstanding")
            b = dict(symbol=symbol, cik=cik, issuer_name=symbol, shares="5", as_traded_close="2", market_cap_usd="10",
                     shares_date=u["shares_date"], period_end=END, filed="2026-11-07", accession=acc,
                     form="10-Q", filing_url=url, value_inputs_usd={"Assets": "120", "AssetsCurrent": "100",
                     "LiabilitiesCurrent": "50", "LiabilitiesNoncurrent": "20"},
                     liabilities_basis="LiabilitiesCurrent_plus_LiabilitiesNoncurrent", assets_basis="Assets", ncav_usd="30")
            t = dict(b, tier_3_status="pass" if symbol != "RISK" else "caution", book_hit_routes=["ncav"],
                     p_to_ncav="0.333", sector_bucket={"BIO": "biotech_pharma", "UKN": "unknown_sector"}.get(symbol, "operating_non_biotech"),
                     flags=[], dilution={"checked": True, "item_3_02_checked": True},
                     cash_runway={"annualized_fcf_usd": "5" if symbol == "POS" else "-5"})
            self.universe.append(u)
            self.books.append(b)
            self.tiers.append(t)
            self.records.append(dict(symbol=symbol, cik=cik, eligibility="in_scope", market=dict(u),
                                     routes={"ncav": {"filing": {"accession": acc, "filed": b["filed"], "period_end": END}}}))

    def save(self):
        path = self.root / "universe.csv"
        with path.open("w", newline="") as h:
            out = csv.DictWriter(h, fieldnames=self.universe[0].keys())
            out.writeheader()
            out.writerows(self.universe)
        src = {"as_of_eod": AS_OF, "universe_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
               "results": self.records, "book_value_screen": {"as_of_eod": AS_OF, "results": self.books, "max_age_days": 180}}
        (self.root / "smallcap_report.json").write_text(json.dumps(src))
        (self.root / "tier3_filtered.json").write_text(json.dumps(
            {"as_of_eod": AS_OF, "source_report": "smallcap_report.json", "candidates": self.tiers}))

    def export(self, symbols, **kwargs):
        return exporter.export(self.root, exporter.load_scan(self.root), symbols, **kwargs)

    def test_explicit_symbols_in_order_and_share_coverage_gates(self):
        self.tiers[0]["post_period_share_events"] = [{"type": "reported_split", "date": "2026-10-01"}]
        self.tiers[1]["dilution"]["item_3_02_filed_after_share_count"] = [
            {"filed": "2026-11-15", "accession": "0000000002-26-000002"}]
        self.tiers[2]["dilution"]["item_3_02_checked"] = False
        self.tiers[3]["flags"] = ["recent_dilution_filings(1)"]
        self.save()
        symbols = ["UKN", "BIO", "POS", "OP", "RISK"]
        result = self.export(symbols)["issuers"]
        self.assertEqual([x["symbol"] for x in result], symbols)
        self.assertTrue(all(not x["all_common_classes"] for x in result[:4]))
        self.assertIn("0000000002-26-000002", str(result[2]["open_items"]))
        self.assertIn("2026-10-01", str(result[3]["routes"]["ncav"]["open_items"]))

    def test_auto_haircut_same_filing_fallback_aliases_and_scenario_totals(self):
        book = self.books[0]
        book["value_inputs_usd"].update(CashAndCashEquivalentsAtCarryingValue="20", ShortTermInvestments="5",
                                        PropertyPlantAndEquipmentNet="12", Goodwill="2",
                                        IntangibleAssetsNetExcludingGoodwill="3", IntangibleAssetsNetIncludingGoodwill="5")
        snapshot = self.root / "companyfacts" / f"CIK{book['cik']}.json"
        snapshot.parent.mkdir()
        obs = dict(end=END, filed=book["filed"], accn=book["accession"], form="10-Q")
        tags = {"MarketableSecuritiesCurrent": {"units": {"USD": [dict(obs, val=5)]}},
                "ReceivablesNetCurrent": {"units": {"USD": [dict(obs, val=15), dict(obs, filed="2026-12-02", val=45)]}}}
        snapshot.write_text(json.dumps({"cik": book["cik"], "facts": {"us-gaap": tags}}))
        self.save()
        payload = self.export(["OP"], snapshots=self.root)
        issuer = payload["issuers"][0]
        asset = issuer["routes"]["asset"]
        self.assertEqual({r["id"]: Decimal(r["amount"]["v"]) for r in asset["assets"]},
                         {"cash_and_short_term_investments": 25, "receivables": 15, "other_current_assets": 60,
                          "property_plant_equipment": 12, "intangibles": 5, "other_noncurrent_assets": 3})
        for row in asset["assets"]:
            self.assertLessEqual(Decimal(row["stress"]["v"]), Decimal(row["base"]["v"]))
            evidence = issuer["sources"][row["base"]["src"]]
            self.assertEqual(evidence["kind"], "assumption")
            self.assertTrue(evidence["rationale"])
        for row in asset["deductions"].values():
            self.assertGreaterEqual(Decimal(row["stress"]["v"]), Decimal(row["base"]["v"]))
        results = screen.run(json.dumps(payload).encode())["results"][0]
        self.assertEqual(results["review"], "not_human_verified")
        self.assertEqual(results["routes"]["asset"]["status"], "no_match")
        self.assertLess(results["routes"]["asset"]["stress_nav"], results["routes"]["asset"]["base_nav"])
        self.assertIsNone(issuer["routes"]["ncav"]["preferred"])

    def test_daily_runs_without_reading_manual_review(self):
        for row in self.tiers:
            row["dilution_count"] = 0
        self.save()
        manual = self.root / "final_review.json"
        self.assertFalse(manual.exists())
        for _ in range(2):
            self.assertEqual(daily_scan.run(self.root, AS_OF), 2)
            self.assertIn("模板估算，待人工复核原件", (self.root / "daily_candidates.md").read_text())
            self.assertEqual(screen.run((self.root / "worksheets_auto.json").read_bytes())["issuer_count"], 2)
            manual.write_text("not valid JSON")

    def test_post_period_index_holds_asset_and_c_only_reports_operating_metrics(self):
        for row in self.tiers:
            row["dilution_count"] = 0
        op, c = self.tiers[:2]
        self.books[1]["value_inputs_usd"]["AssetsCurrent"] = "75"
        self.books[1].update(ncav_usd="5", book_value_usd="50", liabilities_to_assets=".58")
        c.update(ncav_usd="5", book_value_usd="50", liabilities_to_assets=".58")
        acc = "0000000001-26-000002"
        event = dict(kind="acquisition_or_disposition_index_only", available="2026-11-25", accession=acc,
                     url="https://www.sec.gov/Archives/edgar/data/1/000000000126000002/" + acc + "-index.htm")
        future = dict(event, available="2026-12-02", accession="0000000001-26-000003")
        self.records[0]["disclosure_search"] = {"corporate_events": {"leads": [event, future]}}
        self.save()
        self.assertEqual(daily_scan.run(self.root, AS_OF), 2)
        parsed = screen.run((self.root / "worksheets_auto.json").read_bytes())["results"]
        self.assertEqual([r["issuer"].split()[0] for r in parsed], ["OP"])
        asset = parsed[0]["routes"]["asset"]
        self.assertEqual(asset["status"], "post_period_mna_pending")
        self.assertNotIn("base_nav", asset)
        self.assertEqual([entry["id"] for entry in asset["post_period_mna"]], [acc])
        md = (self.root / "daily_candidates.md").read_text()
        self.assertIn("FCF收益率", md)
        self.assertIn("50.0%", md)
        self.assertNotIn(future["accession"], md)

    def test_operating_risks_remain_open_without_suppressing_evidenced_market_cap(self):
        self.tiers[0].update(tier_3_status="caution", flags=["low_cash_runway(7m<12m)", "weak_f_score(2/9)"])
        self.save()
        draft = self.export(["OP"])
        issuer = draft["issuers"][0]
        self.assertTrue(issuer["all_common_classes"])
        self.assertIn("weak_f_score", str(issuer["open_items"]))
        self.assertEqual(screen.run(json.dumps(draft).encode())["results"][0]["market_cap"], 10)
        path = self.root / "tier3_filtered.json"
        tier = json.loads(path.read_text())
        tier["source_report_sha256"] = "0" * 64
        path.write_text(json.dumps(tier))
        with self.assertRaisesRegex(ValueError, "source_report_sha256"):
            self.export(["OP"])

    def test_duplicate_economic_issuer_never_claims_single_class(self):
        second = dict(self.universe[0], symbol="OP.B")
        self.universe.append(second)
        self.save()
        row = self.export(["OP"])["issuers"][0]
        self.assertFalse(row["all_common_classes"])
        self.assertIn("OP.B", str(row["open_items"]))

    def test_mismatched_snapshots_and_later_source_rejected(self):
        self.tiers[0]["value_inputs_usd"] = dict(self.tiers[0]["value_inputs_usd"], AssetsCurrent="90")
        self.save()
        with self.assertRaisesRegex(ValueError, "value_inputs_usd"):
            self.export(["OP"])
        self.tiers[0]["value_inputs_usd"] = copy.deepcopy(self.books[0]["value_inputs_usd"])
        self.universe[0]["shares_filed"] = "2026-12-02"
        self.save()
        with self.assertRaisesRegex(ValueError, "source dates"):
            self.export(["OP"])
        path = self.root / "universe.csv"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.export(["OP"])

    def test_local_market_evidence_is_addressable_without_copying(self):
        cache = self.root / "market cache.csv"
        cache.write_text("date,close\n2026-12-01,2\n")
        self.universe[0]["cap_source"] = self.records[0]["market"]["cap_source"] = cache.as_uri()
        self.save()
        source = self.export(["OP"])["issuers"][0]["sources"]["close"]
        self.assertTrue(source["url"].startswith("archive:"))
        self.assertEqual(source["url"], "archive:market cache.csv")
        self.assertEqual(source["sha256"], hashlib.sha256(cache.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
