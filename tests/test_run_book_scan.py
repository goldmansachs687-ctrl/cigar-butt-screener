"""Exercise the normal command with a complete offline, synthetic 20-session price window."""
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from build_universe import session_window


class BookScanIntegrationTests(unittest.TestCase):
    def test_pb_only_candidate_reaches_trap_filter_without_ncav_hit(self):
        cutoff = "2026-12-01"
        end, filed = "2026-09-30", "2026-11-12"
        cik, acc = "0000000091", "0000000091-26-000001"
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            for folder in ("submissions", "companyfacts", "quotes"):
                (root / folder).mkdir()
            def observation(val, at=end):
                return {"val": val, "end": at, "filed": filed, "accn": acc, "form": "10-Q"}
            tags = {k: {"units": {"USD": [observation(v)]}} for k, v in
                    {"Assets": 10000000, "Liabilities": 4000000, "StockholdersEquity": 6000000,
                     "AssetsCurrent": 2000000, "Goodwill": 1000000}.items()}
            facts = {"cik": 91, "facts": {"us-gaap": tags, "dei": {
                "EntityCommonStockSharesOutstanding": {"units": {"shares": [observation(1000000, "2026-11-11")]}}}}}
            (root / "companyfacts" / f"CIK{cik}.json").write_text(json.dumps(facts))
            sub = {"cik": 91, "sic": "3560", "stateOfIncorporation": "DE", "filings": {"files": [], "recent": {
                "form": ["10-Q"], "filingDate": [filed], "reportDate": [end], "accessionNumber": [acc], "items": [""]}}}
            (root / "submissions" / f"CIK{cik}.json").write_text(json.dumps(sub))
            timestamps = [int(datetime.fromisoformat(day + "T15:00:00+00:00").timestamp()) for day in session_window(cutoff)]
            chart = {"chart": {"result": [{"meta": {"currency":"USD", "symbol":"TINY", "instrumentType":"EQUITY"},
                                           "timestamp": timestamps, "indicators": {"quote": [
                                               {"close":[3] * 20, "volume":[20000] * 20}]}}]}}
            (root / "quotes" / "TINY.json").write_text(json.dumps(chart))
            names = root / "tickers.csv"
            names.write_text("symbol,cik,name,exchange\nTINY,91,Tiny Widgets,NYSE\n")
            out = root / "results"
            args = [sys.executable, "-B", str(ROOT / "scripts" / "daily_scan.py"), "--as-of", cutoff,
                    "--snapshots", str(root), "--yahoo-dir", str(root / "quotes"), "--tickers-csv",
                    str(names), "--scan-dir", str(out)]
            done = subprocess.run(args, text=True, capture_output=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            with (out / "universe.csv").open() as stream:
                self.assertEqual(list(csv.DictReader(stream))[0]["volume_sessions"], "20")
            layer2 = json.loads((out / "smallcap_report.json").read_bytes())
            self.assertEqual(layer2["candidates"], [])
            result = json.loads((out / "tier3_filtered.json").read_bytes())["candidates"][0]
            self.assertEqual(result["book_hit_routes"], ["book_value"])
            self.assertEqual(result["p_to_b"], "0.5")
            self.assertFalse(result["tbv_exact"])
            self.assertEqual(result["tier_3_status"], "caution")
            self.assertTrue((out / "daily_candidates.md").is_file())
            self.assertTrue((out / "worksheets_auto.json").is_file())
