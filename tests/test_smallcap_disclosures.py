import csv
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from smallcap import find_leads, load_filings


class DisclosureSearchTests(unittest.TestCase):
    def test_search_uses_issuer_and_publication_date_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.htm").write_text("<p>The board approved a plan of liquidation.</p>"
                                        "<p>We held 9 million common shares of XYZ.</p>", encoding="utf-8")
            manifest = root / "filings.csv"
            with manifest.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(("cik", "available", "path", "url"))
                past = ("91", "2024-05-01", "a.htm", "https://example.org/a")
                writer.writerows([past, past, ("91", "2024-06-03", "future.htm", "https://example.org/future"),
                                  ("35", "2024-05-01", "missing.htm", "https://example.org/b")])
            index = load_filings(manifest, "2024-05-31")
            out = find_leads(index, "91", "2024-05-31")
            for key in ("listed_stakes", "corporate_events"):
                self.assertEqual(out[key]["documents_scanned"], 1)
                self.assertEqual(out[key]["errors"], [])
                self.assertEqual(out[key]["leads"][0]["kind"], "filing_passages_to_review")
            self.assertTrue(find_leads(index, "35", "2024-05-31")["listed_stakes"]["errors"])

    def test_sec_items_are_index_only_and_cash_is_a_preliminary_lead(self):
        cik = "0000000091"
        cutoff = "2024-05-31"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "submissions").mkdir()
            columns = {"form": ["8-K", "8-K/A", "8-K"], "items": ["2.01,9.01", "2.01", "1.01"],
                       "filingDate": ["2024-04-29", "2024-06-01", "2024-05-30"],
                       "accessionNumber": [cik + "-24-000001", cik + "-24-000002", cik + "-24-000003"]}
            (root / "submissions" / f"CIK{cik}.json").write_text(
                json.dumps({"cik": 91, "filings": {"recent": columns, "files": []}}))
            def fact(tag, amount):
                return {"tag":tag, "taxonomy":"us-gaap", "unit":"USD",
                        "values":[str(amount)], "conflicting_values":False}
            snapshot = {"cik":cik, "sources":[], "filing":{"period_end":"2024-03-31", "filed":"2024-05-15"},
                        "facts":[fact("CashAndCashEquivalentsAtCarryingValue",100), fact("Liabilities",30)]}
            out = find_leads(None, cik, cutoff, root, snapshot=snapshot, market_cap=Decimal("60"))
            self.assertEqual(out["corporate_events"]["sec_8k_index_rows"], 2)
            self.assertEqual([r["kind"] for r in out["corporate_events"]["leads"]],
                             ["acquisition_or_disposition_index_only"])
            self.assertEqual(out["net_cash"]["leads"][0]["amount_usd"], "70")
            for cap, age in [(70, 180), (60, 5)]:
                out = find_leads(None, cik, cutoff, snapshot=snapshot, market_cap=cap, max_age_days=age)
                self.assertFalse(out["net_cash"]["leads"])
            snapshot["facts"].append(fact("ShortTermInvestments", 15))
            out = find_leads(None, cik, cutoff, snapshot=snapshot, market_cap=Decimal(80))
            self.assertEqual(out["net_cash"]["leads"][0]["kind"], "review_short_term_investment_composition")
            self.assertEqual(out["net_cash"]["leads"][0]["amount_usd"], "85")
            snapshot["facts"][-1]["conflicting_values"] = True
            self.assertFalse(find_leads(None, cik, cutoff, snapshot=snapshot, market_cap=80)["net_cash"]["leads"])
