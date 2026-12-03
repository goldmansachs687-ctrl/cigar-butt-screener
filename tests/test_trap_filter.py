import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import screener_pipeline as trap_filter


class TrapFilterTests(unittest.TestCase):
    def test_cash_burn_and_dilution_flags_trap(self):
        facts = {
            "cik": "0000111111",
            "facts": {
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {
                            "shares": [
                                {"end": "2023-12-31", "filed": "2024-03-01", "val": 1000000},
                                {"end": "2024-09-30", "filed": "2024-11-01", "val": 2000000},
                            ]
                        }
                    }
                },
                "us-gaap": {
                    "CashAndCashEquivalentsAtCarryingValue": {
                        "units": {"USD": [{"end": "2024-09-30", "filed": "2024-11-01", "val": 2000000}]}
                    },
                    "NetCashProvidedByUsedInOperatingActivities": {
                        "units": {
                            "USD": [
                                {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-03-01", "val": -5000000},
                                {"start": "2024-01-01", "end": "2024-09-30", "filed": "2024-11-01", "val": -4500000},
                            ]
                        }
                    },
                    "NetIncomeLoss": {
                        "units": {
                            "USD": [
                                {"start": "2022-01-01", "end": "2022-12-31", "filed": "2023-03-01", "val": -4000000},
                                {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-03-01", "val": -6000000},
                            ]
                        }
                    },
                    "Assets": {
                        "units": {
                            "USD": [
                                {"end": "2022-12-31", "filed": "2023-03-01", "val": 20000000},
                                {"end": "2023-12-31", "filed": "2024-03-01", "val": 15000000},
                            ]
                        }
                    },
                },
            },
        }
        submissions = {
            "cik": "0000111111",
            "filings": {
                "recent": {
                    "form": ["S-3", "424B5", "10-Q"],
                    "filingDate": ["2024-09-01", "2024-10-15", "2024-11-01"],
                    "accessionNumber": ["0000111111-24-000001", "0000111111-24-000002", "0000111111-24-000003"],
                }
            },
        }
        cand = {
            "symbol": "BURN",
            "cik": "0000111111",
            "size_band": "nano",
            "market_cap_usd": "3000000",
            "hit_routes": ["ncav"],
            "leads_to_check": [],
        }
        res = trap_filter.evaluate_candidate(cand, facts, submissions, "2024-11-15")
        self.assertEqual(res["tier_3_status"], "trap_flagged")
        self.assertLess(res["cash_runway"]["runway_months"], 6.0)
        self.assertEqual(res["dilution"]["count"], 2)

    def test_healthy_cash_generative_candidate_passes(self):
        facts = {
            "cik": "0000222222",
            "facts": {
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {
                            "shares": [
                                {"end": "2022-12-31", "filed": "2023-03-01", "val": 10000000},
                                {"end": "2023-12-31", "filed": "2024-03-01", "val": 9500000},
                            ]
                        }
                    }
                },
                "us-gaap": {
                    "CashAndCashEquivalentsAtCarryingValue": {
                        "units": {"USD": [{"end": "2023-12-31", "filed": "2024-03-01", "val": 12000000}]}
                    },
                    "NetCashProvidedByUsedInOperatingActivities": {
                        "units": {"USD": [{"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-03-01", "val": 4000000}]}
                    },
                    "PaymentsToAcquirePropertyPlantAndEquipment": {
                        "units": {"USD": [{"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-03-01", "val": 500000}]}
                    },
                    "NetIncomeLoss": {
                        "units": {
                            "USD": [
                                {"start": "2022-01-01", "end": "2022-12-31", "filed": "2023-03-01", "val": 1000000},
                                {"start": "2023-01-01", "end": "2023-12-31", "filed": "2024-03-01", "val": 2500000},
                            ]
                        }
                    },
                    "Assets": {
                        "units": {
                            "USD": [
                                {"end": "2022-12-31", "filed": "2023-03-01", "val": 30000000},
                                {"end": "2023-12-31", "filed": "2024-03-01", "val": 32000000},
                            ]
                        }
                    },
                    "AssetsCurrent": {
                        "units": {
                            "USD": [
                                {"end": "2022-12-31", "filed": "2023-03-01", "val": 20000000},
                                {"end": "2023-12-31", "filed": "2024-03-01", "val": 24000000},
                            ]
                        }
                    },
                    "LiabilitiesCurrent": {
                        "units": {
                            "USD": [
                                {"end": "2022-12-31", "filed": "2023-03-01", "val": 8000000},
                                {"end": "2023-12-31", "filed": "2024-03-01", "val": 7000000},
                            ]
                        }
                    },
                },
            },
        }
        submissions = {
            "cik": "0000222222",
            "filings": {"recent": {"form": ["10-K"], "filingDate": ["2024-03-01"], "accessionNumber": ["0000222222-24-000001"]}},
        }
        cand = {
            "symbol": "CASH",
            "cik": "0000222222",
            "size_band": "nano",
            "market_cap_usd": "10000000",
            "hit_routes": ["ncav"],
            "leads_to_check": [],
        }
        res = trap_filter.evaluate_candidate(cand, facts, submissions, "2024-05-01")
        self.assertEqual(res["tier_3_status"], "pass")
        self.assertEqual(res["cash_runway"]["status"], "cash_generative")
        self.assertGreaterEqual(res["piotroski"]["f_score"], 5)


if __name__ == "__main__":
    unittest.main()
