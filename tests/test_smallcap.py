"""Exercise the small-cap CLI with a synthetic, point-in-time issuer universe."""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CLI = Path(__file__).resolve().parents[1] / "scripts" / "smallcap.py"
CUTOFF = "2025-06-30"
HEADERS = ("cik symbol scope universe_date market_cap currency price_date cap_basis cap_source "
           "shares shares_date shares_source as_traded_close estimate_note cap_calculation_basis").split()


def issuer(cik, cap, **changes):
    row = dict(cik=str(cik), symbol=f"TEST{cik}", scope="us_domestic_operating_common",
               universe_date=CUTOFF, market_cap=str(cap), currency="USD", price_date=CUTOFF,
               cap_basis="all_common_classes_raw_close", cap_source="https://issuer.invalid/cap")
    row.update(changes)
    return row


class SmallCapTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.universe = self.work / "universe.csv"
        self.snapshots = self.work / "snapshots"
        for subdir in ("submissions", "companyfacts"):
            (self.snapshots / subdir).mkdir(parents=True)

    def run_cli(self, rows, *args, cutoff=CUTOFF, valid=True):
        with self.universe.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=HEADERS)
            writer.writeheader()
            writer.writerows(rows)
        completed = subprocess.run(
            [sys.executable, "-B", str(CLI), "--universe", str(self.universe), "--as-of", cutoff,
             "--snapshots", str(self.snapshots), *args], capture_output=True, text=True)
        if valid:
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout) if completed.stdout else None
        self.assertNotEqual(completed.returncode, 0)
        return completed.stderr

    def save_snapshot(self, cik, current_assets, liabilities, cash):
        end = "2025-03-31"
        filed = "2025-05-01"
        acc = f"{cik:010d}-25-000001"
        name = f"CIK{cik:010d}.json"
        data = {"cik": str(cik), "filings": {"recent": {"accessionNumber": [acc], "form": ["10-Q"],
                "reportDate": [end], "filingDate": [filed]}, "files": []}}
        (self.snapshots / "submissions" / name).write_text(json.dumps(data), encoding="utf-8")
        tags = {}
        for tag, value in [("AssetsCurrent", current_assets), ("Liabilities", liabilities),
                           ("CashAndCashEquivalentsAtCarryingValue", cash)]:
            tags[tag] = {"units": {"USD": [{"end": end, "filed": filed, "accn": acc,
                                              "form": "10-Q", "val": value}]}}
        data = {"cik": str(cik), "facts": {"us-gaap": tags}}
        (self.snapshots / "companyfacts" / name).write_text(json.dumps(data), encoding="utf-8")

    def test_scope_dates_boundaries_and_denominators(self):
        rows = [
            issuer(1, "49999999.99"), issuer(2, 50000000), issuer(3, 300000000), issuer(4, 2000000000),
            issuer(5, ""), issuer(6, 100, currency="EUR"), issuer(7, 100, universe_date="2025-06-27"),
            issuer(8, 100, scope="excluded"), issuer(9, 100, scope=""), issuer(10, 100), issuer("0000000010", 100),
            issuer(11, 100, cap_basis="float_only"), issuer(12, 100, universe_date=""),
            issuer(13, 100, price_date="2025-06-27"),
            issuer(14, 100, cap_source=(self.work / "absent.csv").as_uri()),
        ]
        report = self.run_cli(rows)
        coverage = report["coverage"]
        self.assertEqual(coverage, {"input_rows": 15, "in_scope": 3, "out_of_scope": 2,
                                    "scope_unknown": 10, "size_bands": {"nano": 1, "micro": 1, "small": 1}})
        records = report["results"]
        self.assertEqual([r["size_band"] for r in records[:4]], ["nano", "micro", "small", None])
        self.assertEqual([r["eligibility_reason"] for r in records[3:]], [
            "market_cap_at_or_above_limit", "missing_market_data", "market_basis_mismatch", "universe_date_mismatch",
            "excluded_security_scope", "unconfirmed_security_scope", "duplicate_issuer", "duplicate_issuer",
            "market_basis_mismatch", "missing_universe_date", "market_basis_mismatch", "missing_market_source_file"])
        self.assertEqual(set(report["route_summary"]), {"ncav", "net_cash", "listed_stakes", "corporate_events"})
        for totals in report["route_summary"].values():
            self.assertEqual(totals["in_scope"], 3)
            self.assertEqual(totals["in_scope"], totals["evaluated"] + totals["insufficient"])
            self.assertEqual(totals["evaluated"], totals["hits"] + totals["not_matched"])

    def test_cli_date_reconciles_with_row_and_configurable_cap(self):
        report = self.run_cli([issuer(1, 10, universe_date=""), issuer(2, 200), issuer(3, 10, universe_date="2025-06-29")],
                              "--universe-date", CUTOFF, "--nano-cap", "10", "--micro-cap", "100", "--max-cap", "150")
        rows = report["results"]
        self.assertEqual(rows[0]["size_band"], "micro")
        self.assertEqual(rows[1]["eligibility"], "out_of_scope")
        self.assertEqual(rows[2]["eligibility_reason"], "universe_date_mismatch")
        disagreement = self.run_cli([issuer(1, 10)], "--universe-date", "2025-06-27")
        self.assertEqual(disagreement["coverage"]["scope_unknown"], 1)
        weekend = "2025-06-29"
        result = self.run_cli([issuer(1, 10, universe_date=weekend, price_date=weekend)], cutoff=weekend)
        self.assertEqual(result["results"][0]["eligibility_reason"], "non_session_date")

    def test_cap_decomposition_honors_declared_class_scope(self):
        details = dict(shares="100", shares_date="2025-06-27", shares_source="https://issuer.invalid/shares",
                       as_traded_close="1.05", estimate_note="prior disclosed share count")
        signed = dict(details, cap_calculation_basis="single_common_class_shares_x_close")
        report = self.run_cli([issuer(1, 105, **signed), issuer(2, 104, **signed), issuer(3, 800, **details),
                               issuer(4, 100, cap_calculation_basis="single_common_class_shares_x_close")])
        keep, conflict, multiclass, incomplete = report["results"]
        self.assertEqual(keep["eligibility"], "in_scope")
        self.assertEqual(conflict["eligibility_reason"], "conflicting_market_cap")
        self.assertEqual(multiclass["eligibility"], "in_scope")
        self.assertEqual(multiclass["market"]["estimate_note"], details["estimate_note"])
        self.assertEqual(incomplete["eligibility_reason"], "incomplete_cap_calculation")
        future = self.run_cli([issuer(1, 105, **dict(signed, shares_date="2025-07-01"))])
        self.assertEqual(future["results"][0]["eligibility_reason"], "future_share_count")

    def test_ncav_outcome_and_document_leads_stay_independent(self):
        self.save_snapshot(1, 100, 200, 10)
        self.save_snapshot(2, 1350, 200, 1200)
        evidence = {"version": 1, "as_of": CUTOFF, "issuers": [{
            "cik": "1", "currency": "USD", "sources": {"sale": {"kind": "issuer_disclosure",
                "url": "https://issuer.invalid/sale", "locator": "Sale agreement, section 2",
                "observed": CUTOFF, "available": CUTOFF}},
            "routes": {"corporate_events": {"coverage_src": "sale",
                        "events": [{"id": "sale-1", "type": "asset_sale", "stage": "signed", "src": "sale"}]}}}]}
        path = self.work / "evidence.json"
        path.write_text(json.dumps(evidence), encoding="utf-8")
        report = self.run_cli([issuer(1, 100), issuer(2, 100)], "--evidence", str(path))
        first, second = report["results"]
        self.assertEqual(first["routes"]["ncav"]["status"], "not_matched")
        self.assertEqual(first["routes"]["corporate_events"]["status"], "hit")
        self.assertEqual(second["routes"]["ncav"]["status"], "hit")
        self.assertTrue(second["disclosure_search"]["net_cash"]["leads"])
        self.assertEqual(report["route_summary"]["net_cash"]["disclosure_lead_issuers"], 1)
        self.assertEqual(report["route_summary"]["corporate_events"]["hits"], 1)
        candidates = {c["symbol"]: c for c in report["candidates"]}
        self.assertEqual(candidates["TEST1"]["hit_routes"], ["corporate_events"])
        self.assertEqual(candidates["TEST2"]["hit_routes"], ["ncav"])
        self.assertEqual(candidates["TEST2"]["leads_to_check"], ["net_cash"])

    def test_does_not_overwrite_existing_report(self):
        path = self.work / "report.json"
        self.run_cli([issuer(1, 5)], "--output", str(path))
        original = path.read_bytes()
        self.assertIn("already exists", self.run_cli([issuer(2, 10)], "--output", str(path), valid=False))
        self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
