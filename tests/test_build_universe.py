import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_universe
import smallcap


class BuildUniverseTests(unittest.TestCase):
    def test_nasdaq_directory_and_common_stock_filter(self):
        nasdaq_txt = (
            "Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares\n"
            "ACME|Acme Manufacturing Inc. - Common Stock|Q|N|N|100|N|N\n"
            "ACMEW|Acme Manufacturing Inc. - Warrant|Q|N|N|100|N|N\n"
            "SPACU|Alpha Acquisition Corp. - Units|S|N|N|100|N|N\n"
            "SPY|SPDR S&P 500 ETF|G|N|N|100|Y|N\n"
            "ZTST|Test Issue Corp|Q|Y|N|100|N|N\n"
        )
        parsed = build_universe.parse_nasdaq_directory(nasdaq_txt, is_nasdaq=True)
        kept = [
            sym for sym, info in parsed.items()
            if build_universe.is_candidate_common_stock(sym, info["name"], info["etf"], info["test_issue"])
        ]
        self.assertEqual(kept, ["ACME"])

    def test_extract_latest_shares_respects_cutoff(self):
        cf = {
            "cik": "0000123456",
            "facts": {
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {
                            "shares": [
                                {"end": "2024-09-30", "filed": "2024-11-10", "val": 10000000, "accn": "0000123456-24-000010"},
                                {"end": "2024-12-31", "filed": "2025-02-20", "val": 15000000, "accn": "0000123456-25-000001"},
                            ]
                        }
                    }
                }
            },
        }
        info = build_universe.extract_latest_shares(cf, "2024-11-15")
        self.assertIsNotNone(info)
        self.assertEqual(info["shares"], "10000000")
        self.assertEqual(info["shares_date"], "2024-09-30")

    def test_offline_build_rows_and_smallcap_compatibility(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            snap_dir = root / "snapshots"
            (snap_dir / "companyfacts").mkdir(parents=True)
            (snap_dir / "submissions").mkdir(parents=True)
            yahoo_dir = root / "yahoo"
            yahoo_dir.mkdir(parents=True)

            # Create offline SEC companyfacts & submissions for a tiny NCAV stock
            cf = {
                "cik": "0000999999",
                "entityName": "Tiny Value Corp",
                "facts": {
                    "dei": {
                        "EntityCommonStockSharesOutstanding": {
                            "units": {
                                "shares": [
                                    {"end": "2024-11-12", "filed": "2024-11-13", "val": 5000000, "form": "10-Q", "accn": "0000999999-24-000010"}
                                ]
                            }
                        }
                    },
                    "us-gaap": {
                        "AssetsCurrent": {
                            "units": {
                                "USD": [
                                    {"end": "2024-09-30", "filed": "2024-11-10", "val": 30000000, "accn": "0000999999-24-000010", "form": "10-Q"}
                                ]
                            }
                        },
                        "Liabilities": {
                            "units": {
                                "USD": [
                                    {"end": "2024-09-30", "filed": "2024-11-10", "val": 5000000, "accn": "0000999999-24-000010", "form": "10-Q"}
                                ]
                            }
                        },
                    },
                },
            }
            sub = {
                "cik": "0000999999", "stateOfIncorporation": "DE",
                "filings": {
                    "recent": {
                        "accessionNumber": ["0000999999-24-000010"],
                        "form": ["10-Q"],
                        "filingDate": ["2024-11-10"],
                        "reportDate": ["2024-09-30"],
                    },
                    "files": [],
                },
            }
            (snap_dir / "companyfacts" / "CIK0000999999.json").write_text(json.dumps(cf), encoding="utf-8")
            (snap_dir / "submissions" / "CIK0000999999.json").write_text(json.dumps(sub), encoding="utf-8")

            days = build_universe.session_window("2024-11-15")
            stamps = [int(datetime.fromisoformat(day + "T14:30:00+00:00").timestamp()) for day in days]
            yahoo = {"chart": {"result": [{"meta": {"currency": "USD", "symbol": "TINY"},
                                          "timestamp": stamps,
                                          "indicators": {"quote": [{"close": [2] * 20, "volume": [100000] * 20}]}}]}}
            (yahoo_dir / "TINY.json").write_text(json.dumps(yahoo), encoding="utf-8")

            candidates = [{"symbol": "TINY", "cik": "0000999999", "name": "Tiny Value Corp", "exchange": "NASDAQ"}]
            rows, stats = build_universe.build_rows(
                candidates,
                "2024-11-15",
                snapshots_dir=snap_dir,
                yahoo_dir=yahoo_dir,
                max_cap=Decimal("2000000000"),
                min_dollar_volume=Decimal("50000"),
                live=False,
            )
            self.assertEqual(stats["selected"], 1)
            self.assertEqual(Decimal(rows[0]["market_cap"]), 10000000)

            uni_csv = root / "universe.csv"
            build_universe.write_universe_csv(uni_csv, rows)

            # Verify smallcap.py accepts the generated universe.csv cleanly
            report = smallcap.run(
                type("Args", (), {
                    "universe": uni_csv,
                    "as_of": "2024-11-15",
                    "universe_date": "2024-11-15",
                    "nano_cap": "50000000",
                    "micro_cap": "300000000",
                    "max_cap": "2000000000",
                    "snapshots": snap_dir,
                    "live": False,
                    "user_agent": None,
                    "evidence": None,
                    "filings": None,
                    "max_ratio": "2/3",
                    "max_age_days": 180,
                    "archive_dir": None,
                })()
            )
            self.assertEqual(report["coverage"]["in_scope"], 1)
            self.assertEqual(report["route_summary"]["ncav"]["hits"], 1, report["results"][0]["routes"]["ncav"])


if __name__ == "__main__":
    unittest.main()
