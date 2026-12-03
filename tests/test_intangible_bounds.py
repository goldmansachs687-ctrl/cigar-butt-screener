import unittest
from unittest.mock import patch

import test_book_value_screen as fixtures


class IntangibleBoundsTests(unittest.TestCase):
    def screen(self, equity, **balances):
        filing = (fixtures.END, "2024-11-01", fixtures.ACC, "10-Q")
        amounts = {"StockholdersEquity": equity, "Assets": 1500000000, "Liabilities": 730000000, **balances}
        facts = {"cik": fixtures.CIK, "facts": {"us-gaap": {
            tag: {"units": {"USD": [fixtures.point(amount)]}} for tag, amount in amounts.items()}}}
        with patch.object(fixtures.books.sec_facts, "select_filing", return_value=filing), \
                patch.object(fixtures.books.sec_facts.Sources, "read", return_value=facts):
            return fixtures.books.evaluate({"cik": fixtures.CIK, "market_cap": "141945581.70"},
                                           fixtures.ASOF, ".")

    def test_known_goodwill_and_finite_lived_deduction_exceeds_equity(self):
        row = self.screen(491667000, Goodwill=1183000, FiniteLivedIntangibleAssetsNet=663962000)
        self.assertEqual(row["tangible_book_value_upper_bound_usd"], "-173478000")
        self.assertEqual(row["intangibles_bound_basis"], "Goodwill_plus_FiniteLivedIntangibleAssetsNet")
        self.assertIsNone(row["tangible_book_value_usd"])
        self.assertIsNone(row["p_to_tbv"])
        self.assertFalse(row["route_matches"]["tbv"])
        self.assertEqual(row["hit_routes"], ["book_value"])
        self.assertIn("nonpositive_tangible_book_value_upper_bound", row["flags"])

    def test_explicit_complementary_components_can_prove_exact_tangible_book(self):
        amounts = {"Goodwill": 10000000, "FiniteLivedIntangibleAssetsNet": 30000000}
        partial = self.screen(300000000, **amounts)
        self.assertIsNone(partial["route_matches"]["tbv"])
        self.assertNotIn("tbv", partial["hit_routes"])
        self.assertEqual(partial["tangible_book_value_upper_bound_usd"], "260000000")
        for indefinite in (0, 5000000):
            with self.subTest(indefinite=indefinite):
                row = self.screen(300000000, IndefiniteLivedIntangibleAssetsExcludingGoodwill=indefinite, **amounts)
                self.assertTrue(row["tbv_exact"])
                self.assertIn("tbv", row["hit_routes"])
                self.assertEqual(row["tangible_book_value_usd"], str(260000000 - indefinite))
                self.assertEqual(row["tangible_book_value_upper_bound_usd"], row["tangible_book_value_usd"])

    def test_parent_deduction_replaces_children_and_inconsistent_sums_are_quarantined(self):
        parts = {"Goodwill": 4, "FiniteLivedIntangibleAssetsNet": 20, "IntangibleAssetsNetExcludingGoodwill": 30}
        row = self.screen(100, **parts)
        self.assertEqual(row["tangible_book_value_usd"], "66")
        for extras, contradictory in (({"IndefiniteLivedIntangibleAssetsExcludingGoodwill": 15},
                                      "IntangibleAssetsNetExcludingGoodwill"),
                                     ({"IntangibleAssetsNetIncludingGoodwill": 33},
                                      "IntangibleAssetsNetIncludingGoodwill")):
            with self.subTest(extras=extras):
                row = self.screen(100, **parts, **extras)
                self.assertIsNone(row["tangible_book_value_upper_bound_usd"])
                self.assertFalse(row["tbv_exact"])
                self.assertIn("inconsistent_components_" + contradictory, row["flags"])
        row = self.screen(100, Goodwill=20, FiniteLivedIntangibleAssetsNet=40, IntangibleAssetsNetIncludingGoodwill=50)
        self.assertIsNone(row["tangible_book_value_upper_bound_usd"])

    def test_missing_all_positive_equity_and_zero_upper_bound_are_distinct(self):
        row = self.screen(100)
        self.assertIsNone(row["tangible_book_value_upper_bound_usd"])
        row = self.screen(100, FiniteLivedIntangibleAssetsNet=100)
        self.assertEqual(row["tangible_book_value_upper_bound_usd"], "0")
        self.assertIn("nonpositive_tangible_book_value_upper_bound", row["flags"])
        self.assertFalse(row["tbv_exact"])
        row = self.screen(-10)
        self.assertEqual(row["tangible_book_value_upper_bound_usd"], "-10")
        self.assertIsNone(row["tangible_book_value_usd"])
