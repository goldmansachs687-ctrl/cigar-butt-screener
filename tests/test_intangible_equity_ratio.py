import unittest
from decimal import Decimal
from unittest.mock import patch

import test_book_value_screen as fixtures


class IntangibleEquityRatioTests(unittest.TestCase):
    def screen(self, **balances):
        filing = (fixtures.END, "2024-11-01", fixtures.ACC, "10-Q")
        facts = {"cik": fixtures.CIK, "facts": {"us-gaap": {
            tag: {"units": {"USD": [fixtures.point(value)]}} for tag, value in balances.items()}}}
        url = f"https://www.sec.gov/Archives/edgar/data/{int(fixtures.CIK)}/{fixtures.ACC.replace('-', '')}/{fixtures.ACC}"
        row = dict(cik=fixtures.CIK, market_cap="25", sic="2800", sic_description="Chemicals",
                   sector_source=url + ".hdr.sgml", sector_source_method="dated_sec_filing_header",
                   sector_source_accession=fixtures.ACC, sector_source_sha256="a" * 64,
                   sector_description_source=url + "-index.htm", sector_description_sha256="b" * 64,
                   sector_filing_date="2024-11-01", sector_source_timestamp="2024-11-01T09:00:00-04:00",
                   sector_source_date="2024-11-01")
        with patch.object(fixtures.books.sec_facts, "select_filing", return_value=filing), \
                patch.object(fixtures.books.sec_facts.Sources, "read", return_value=facts):
            return fixtures.books.evaluate(row, fixtures.ASOF, ".")

    def test_disclosed_intangibles_lower_bound_and_total_assets_ceiling_are_distinct(self):
        row = self.screen(StockholdersEquity=100, Assets=250, AssetsCurrent=240, Goodwill=40)
        self.assertEqual(row["intangibles_lower_to_equity"], "0.4")
        self.assertEqual(row["intangibles_upper_to_equity"], "2.5")
        self.assertEqual(row["intangibles_to_equity_status"], "assets_only")
        self.assertEqual(row["intangibles_upper_bound_basis"], "Assets")
        self.assertEqual(row["sector_source_accession"], fixtures.ACC)
        self.assertEqual(row["sic"], "2800")
        self.assertFalse(row["tbv_exact"])

    def test_disjoint_net_assets_bound_with_no_intangibles_tag_or_double_counting(self):
        # Current assets include 20 of unclassified balances which could include a disposal group.
        row = self.screen(StockholdersEquity=100, AssetsCurrent=120, AssetsNoncurrent=80,
                          CashAndCashEquivalentsAtCarryingValue=70, ShortTermInvestments=10,
                          CashCashEquivalentsAndShortTermInvestments=80, InventoryNet=5, AccountsReceivableNetCurrent=15,
                          PropertyPlantAndEquipmentNet=60, PropertyPlantAndEquipmentGross=175)
        self.assertEqual(Decimal(row["intangibles_upper_bound_usd"]), 56)
        self.assertEqual(Decimal(row["intangibles_upper_to_equity"]), Decimal("0.56"))
        self.assertEqual(Decimal(row["intangibles_residual_audit"]["rounding_allowance_usd"]), 16)
        self.assertEqual(row["intangibles_to_equity_status"], "asset_residual")
        self.assertIsNone(row["intangibles_lower_to_equity"])
        self.assertIn("PropertyPlantAndEquipmentNet", row["intangibles_upper_bound_basis"])
        self.assertFalse(row["tbv_exact"])

    def test_crws_rounded_note_receivables_cannot_understate_the_asset_residual_ceiling(self):
        # CRWS 10-Q 0001437749-26-036590: Sept. 27, 2026 balance-sheet receivables
        # are due from factor 12,754,000 plus other 2,703,000. The note's USD tag is rounded to 15.5m.
        row = self.screen(StockholdersEquity=41364000, Assets=65977000, AssetsCurrent=46409000,
                          CashAndCashEquivalentsAtCarryingValue=426000, AccountsReceivableNetCurrent=15500000,
                          InventoryNet=28387000, PropertyPlantAndEquipmentNet=1901000)
        audit = row["intangibles_residual_audit"]
        self.assertIn("half_coarsest_decimal_unit", audit["basis"])
        self.assertEqual(audit["components"]["AccountsReceivableNetCurrent"],
                         {"reported_usd": "15500000", "rounding_allowance_usd": "50000",
                          "effective_deduction_usd": "15450000"})
        self.assertEqual(Decimal(audit["rounding_allowance_usd"]), 51500)
        upper = Decimal(row["intangibles_upper_bound_usd"])
        self.assertEqual(upper, Decimal(audit["reported_assets_usd"]) - Decimal(audit["effective_deduction_usd"]))
        self.assertEqual(upper, 19814500)
        self.assertGreaterEqual(upper, 65977000 - (426000 + 15457000 + 28387000 + 1901000))
        self.assertGreaterEqual(upper, 5902000)  # net intangible assets on the face of the filing
        self.assertIsNone(row["p_to_tbv"])
        self.assertNotIn("tbv", row["hit_routes"])

    def test_zero_fractional_units_and_exact_tangible_book_do_not_gain_a_rounding_credit(self):
        row = self.screen(StockholdersEquity=3, Assets=5, CashAndCashEquivalentsAtCarryingValue="1.2000", InventoryNet=0)
        audit = row["intangibles_residual_audit"]
        self.assertEqual(Decimal(audit["components"]["CashAndCashEquivalentsAtCarryingValue"]["rounding_allowance_usd"]),
                         Decimal("0.05"))
        self.assertEqual(audit["components"]["InventoryNet"]["effective_deduction_usd"], "0")
        row = self.screen(StockholdersEquity=190, Assets=200, IntangibleAssetsNetIncludingGoodwill=125,
                          CashAndCashEquivalentsAtCarryingValue=100)
        self.assertEqual(row["intangibles_to_equity_status"], "conflicting_inputs")
        self.assertNotIn("tbv", row["hit_routes"])

    def test_only_explicit_components_make_the_amount_exact(self):
        summary = dict(StockholdersEquity=3, Assets=4, IntangibleAssetsNetExcludingGoodwill=1)
        exact = self.screen(**summary, Goodwill=0)
        self.assertEqual(exact["intangibles_to_equity_status"], "exact")
        self.assertEqual(exact["intangibles_upper_bound_usd"], exact["intangibles_lower_bound_usd"])
        self.assertLess(Decimal(exact["intangibles_lower_to_equity"]), Decimal(exact["intangibles_upper_to_equity"]))
        partial = self.screen(**summary)
        self.assertEqual(partial["intangibles_to_equity_status"], "assets_only")
        self.assertFalse(partial["tbv_exact"])

    def test_impossible_combinations_and_conflicting_concepts_are_quarantined(self):
        for inputs in (dict(Assets=100, CashAndCashEquivalentsAtCarryingValue=84, Goodwill=17),
                       dict(Assets=100, AssetsCurrent=40, InventoryNet=41),
                       dict(Assets=100, AssetsCurrent=75, PropertyPlantAndEquipmentNet=26),
                       dict(Assets=100, AssetsCurrent=45, AssetsNoncurrent=65),
                       dict(Assets=100, Goodwill=20, IntangibleAssetsNetIncludingGoodwill=10),
                       dict(Assets=100, InventoryNet=-3)):
            with self.subTest(inputs=inputs):
                row = self.screen(StockholdersEquity=40, **inputs)
                self.assertEqual(row["intangibles_to_equity_status"], "conflicting_inputs")
                self.assertIsNone(row["intangibles_upper_to_equity"])
                self.assertIsNone(row["intangibles_lower_to_equity"])
                self.assertTrue(row["flags"])

    def test_missing_lower_only_and_denominator_failures(self):
        for inputs, status in ((dict(StockholdersEquity=8), "unknown"),
                               (dict(StockholdersEquity=8, Goodwill=3), "lower_only"),
                               (dict(StockholdersEquity=0, Assets=10), "nonpositive_equity"),
                               (dict(StockholdersEquity=-5, Assets=10), "nonpositive_equity"),
                               (dict(Assets=10, Goodwill=2), "missing_equity"),
                               (dict(Assets=10, Liabilities=5, Goodwill=2), "unverified_equity")):
            with self.subTest(inputs=inputs):
                row = self.screen(**inputs)
                self.assertEqual(row["intangibles_to_equity_status"], status)
                self.assertIsNone(row["intangibles_upper_to_equity"])
                if status == "lower_only":
                    self.assertEqual(row["intangibles_lower_to_equity"], "0.375")
                else:
                    self.assertIsNone(row["intangibles_lower_to_equity"])
