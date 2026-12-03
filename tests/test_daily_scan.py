import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import screener_pipeline as auto_haircut
import screener_pipeline as daily_disclosures
import daily_scan


class DailyScanTests(unittest.TestCase):
    def test_exact_ratios_and_selection_limits(self):
        row = {"symbol": "S", "cik": "1", "tier_3_status": "pass", "market_cap_usd": "85",
               "ncav_usd": "100", "tbv_exact": True, "tangible_book_value_usd": "100",
               "book_value_usd": "100", "liabilities_to_assets": ".5999",
               "cash_runway": {"annualized_fcf_usd": "5"}}
        event = dict(direction="asset_sale_completed", filed="2026-10-15")
        self.assertEqual(daily_scan.tiers(row, [event]), ["A", "B", "D", "C"])
        for kind in ("acquisition", "mixed_mna_event_review", "unclassified_mna_event_review"):
            with self.subTest(kind=kind):
                self.assertEqual(daily_scan.tiers(row, [dict(event, direction=kind)]), ["A", "B", "C"])
        self.assertEqual(daily_scan.tiers(dict(row, liabilities_to_assets=".60", tbv_exact=False), []), ["A"])
        self.assertEqual(daily_scan.tiers(dict(row, market_cap_usd="85.00000000001"), []), [])
        a = [(dict(row, symbol=f"A{i:02d}", cik=str(i)), ["A"], []) for i in range(21)]
        b = (dict(row, symbol="B", cik="100"), ["B"], [])
        d = (dict(row, symbol="D", cik="101"), ["D"], [event])
        c = (dict(row, symbol="C", cik="102"), ["C"], [])
        chosen = daily_scan.select(a + [b, c, d, b], 20)
        self.assertEqual(len(chosen), 20)
        self.assertEqual([r["symbol"] for r, _, _ in chosen[-3:]], ["B", "D", "C"])

    def test_only_light_caution_and_recent_filed_period(self):
        row = dict(sector_bucket="operating_non_biotech", tier_3_status="caution",
                   accession="0000000001-26-000001", period_end="2026-09-30", filed="2026-11-05", form="10-Q",
                   filing_url="https://www.sec.gov", dilution_count=1,
                   flags=["review_MinorityInterest", "recent_dilution_filings(1)"],
                   cash_runway={"annualized_fcf_usd": "1"})
        self.assertTrue(daily_scan.eligible(row, "2026-12-01"))
        for key, value in (("dilution_count", 3), ("tier_3_status", "trap_flagged"), ("filed", "2026-12-02"),
                           ("sector_bucket", "biotech_pharma"), ("flags", ["review_PreferredStockValue"]),
                           ("cash_runway", {"annualized_fcf_usd": "-1"})):
            self.assertFalse(daily_scan.eligible(dict(row, **{key: value}), "2026-12-01"))

    def test_disclosure_cutoff_headings_and_acquisition_exclusion(self):
        buy = "0000000001-26-000001"
        sell = "0000000001-26-000002"
        future = "0000000001-26-000003"
        rows = dict(form=["8-K"]*3, accessionNumber=[buy, sell, future], filingDate=["2026-11-01", "2026-11-02", "2026-12-02"],
                    items=["2.01,5.02","2.01","2.01"], primaryDocument=["buy.htm","sale.htm","next.htm"])
        eligible = daily_disclosures.filings({"filings": {"recent": rows}}, "2026-12-01")
        self.assertEqual([r["accession"] for r in eligible], [sell, buy])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for row, passage in zip(eligible, ("The Company completed the sale of the property.",
                                                   "The Company completed its acquisition of Widgets LLC.")):
                folder = root / row["accession"]
                folder.mkdir()
                (folder / row["primary"]).write_text(
                    "<html><div>Item 2.01 Completion of Acquisition or Disposition</div>"
                    f"<p>{passage}</p><div>Item 5.02 Departure of Officers</div><p>The Company appointed a CFO.</p></html>")
            originals = daily_disclosures.Originals(root)
            sale, = originals.event("0000000001", eligible[0])
            purchase, directors = originals.event("0000000001", eligible[1])
            self.assertEqual(sale["direction"], "asset_sale_completed")
            self.assertEqual(purchase["direction"], "acquisition")
            self.assertIn("appointed a CFO", directors["text"])

    def test_mixed_pending_and_operating_yield(self):
        for text, expected in (
            ("We acquired NewCo. We sold our old division.", "mixed_mna_event_review"),
            ("The Company acquired NewCo from Seller. Seller sold its units to the Company.", "acquisition"),
            ("We signed an agreement to sell our plant.", "asset_sale_or_liquidation_pending"),
            ("The board approved a plan of liquidation.", "asset_sale_or_liquidation_pending"),
            ("Item heading only", "unclassified_mna_event_review"),
        ):
            self.assertEqual(daily_disclosures.event_direction(text)[0], expected)
        row = dict(market_cap_usd="100", cash_runway={"annualized_fcf_usd":"25", "cashflow_filed":"2026-11-12"},
                   value_inputs_usd={auto_haircut.CASH:"30", "ShortTermInvestments":"5", "Liabilities":"20"},
                   liabilities_basis="Liabilities")
        self.assertEqual(daily_scan.operating_metrics(row, "2026-12-01"), (Decimal(".25"), Decimal(".15"), False))
        row["value_inputs_usd"].pop("ShortTermInvestments")
        self.assertEqual(daily_scan.operating_metrics(row, "2026-12-01"), (Decimal(".25"), Decimal(".10"), True))
        self.assertIsNone(daily_scan.operating_metrics(row, "2026-11-11")[0])
        self.assertEqual(daily_scan.operating_metrics(dict(row, market_cap_usd="0"), "2026-12-01"), (None, None, False))

    def test_conflicting_components_fall_back_to_subtotals_without_overcount(self):
        values = {auto_haircut.CASH: Decimal(40), "ShortTermInvestments": Decimal(40),
                  "AccountsReceivableNetCurrent": Decimal(40), auto_haircut.PPE: Decimal(70)}
        lines, notes = auto_haircut.split_assets(values, Decimal(100), Decimal(150))
        self.assertEqual(lines[0][0:2], ("other_current_assets", 100))
        self.assertEqual(lines[1][0:2], ("other_noncurrent_assets", 50))
        self.assertEqual(len(notes), 2)


if __name__ == "__main__":
    unittest.main()
