"""Offline batch CLI with deliberately synthetic boundary cases, never issuer data."""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CLI = Path(__file__).resolve().parents[1] / "scripts" / "discover.py"


class DiscoveryTest(unittest.TestCase):
    def test_offline_batch_keeps_all_statuses_and_source_context(self):
        cutoff = "2020-01-31"
        headers = "cik symbol scope market_cap currency price_date cap_basis cap_source".split()
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "companyfacts").mkdir()
            (root / "submissions").mkdir()
            cases = [
                (1, "2", "preliminary_hit"), (2, "2.001", "above_threshold"),
                (3, "", "missing_market_data"), (4, "2", "incomplete_facts"),
                (5, "2", "ambiguous_facts"), (6, "", "no_positive_surplus"),
                (7, "2", "market_basis_mismatch"), (8, "2", "scope_unconfirmed_or_excluded"),
                (9, "2", "duplicate_issuer"), (9, "2", "duplicate_issuer"),
                (10, "2", "incomplete_or_invalid_input"), (11, "2", "stale_statement"),
            ]
            with (root / "universe.csv").open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                for identifier, cap, _ in cases:
                    scope = "excluded" if identifier == 8 else "us_domestic_operating_common"
                    session = "2020-01-30" if identifier == 7 else cutoff
                    writer.writerow([identifier, f"TEST-{identifier}", scope, cap, "USD", session,
                                     "all_common_classes_raw_close", "https://synthetic.invalid/row"])
                    if identifier not in (1, 2, 3, 4, 5, 6, 7, 11):
                        continue
                    cik = f"{identifier:010d}"
                    acc = f"{cik}-20-000001"
                    future_acc = f"{cik}-20-000002"
                    end = "2019-06-30" if identifier == 11 else "2019-12-31"
                    meta = {"form": ["10-Q", "10-Q/A"], "reportDate": [end, end],
                            "accessionNumber": [acc, future_acc], "filingDate": ["2020-01-24", "2020-02-04"]}
                    def obs(value):
                        return {"end": end, "form": "10-Q", "filed": "2020-01-24", "accn": acc, "val": value}
                    current = [obs(6), dict(obs(1000), accn=future_acc, form="10-Q/A", filed="2020-02-04")]
                    if identifier == 5:
                        current.append(obs(7))
                    tags = {"AssetsCurrent": {"units": {"USD": current}}}
                    currency = "EUR" if identifier == 4 else "USD"
                    tags["Liabilities"] = {"units": {currency: [obs(6 if identifier == 6 else 3)]}}
                    (root / "companyfacts" / f"CIK{cik}.json").write_text(
                        json.dumps({"cik": identifier, "facts": {"us-gaap": tags}}), encoding="utf-8")
                    (root / "submissions" / f"CIK{cik}.json").write_text(
                        json.dumps({"cik": identifier, "filings": {"recent": meta, "files": []}}), encoding="utf-8")
            completed = subprocess.run([sys.executable, str(CLI), "--universe", str(root / "universe.csv"),
                                        "--snapshots", str(root), "--as-of", cutoff], capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads(completed.stdout)
            self.assertEqual([r["status"] for r in report["results"]], [c[2] for c in cases])
            self.assertEqual(sum(report["counts"].values()), len(cases))
            first = report["results"][0]
            self.assertEqual(first["surplus_before_prior_claims_usd"], "3")
            self.assertEqual(first["filing"]["filed"], "2020-01-24")
            self.assertEqual(len(first["sec_sources"]), 2)
            self.assertEqual(len(first["sec_sources"][0]["sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
