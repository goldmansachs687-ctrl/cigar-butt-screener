"""Calendar and small-cap universe gating for full-day closures and real session days."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import smallcap
import us_sessions


class SessionTests(unittest.TestCase):
    def test_all_full_day_holidays_and_open_neighbors(self):
        pairs = [
            ("2024-01-01", "2024-01-02"), ("2025-01-20", "2025-01-21"),
            ("2025-02-17", "2025-02-18"), ("2024-03-29", "2024-03-28"),
            ("2025-05-26", "2025-05-27"), ("2025-06-19", "2025-06-18"),
            ("2025-07-04", "2025-07-03"), ("2025-09-01", "2025-09-02"),
            ("2025-11-27", "2025-11-28"), ("2025-12-25", "2025-12-24"),
            ("2026-07-03", "2026-07-02"), ("2027-07-05", "2027-07-02"),
            ("2028-04-14", "2028-04-13"), ("2021-12-24", "2021-12-23"),
        ]
        for closed, opened in pairs:
            with self.subTest(closed=closed):
                self.assertEqual(us_sessions.assess(closed)["status"], "closed")
                self.assertEqual(us_sessions.assess(opened)["status"], "scheduled_session")

    def test_regime_changes_and_saturday_new_years(self):
        self.assertEqual(us_sessions.assess("2021-06-18")["status"], "scheduled_session")
        self.assertEqual(us_sessions.assess("2022-06-20")["reason"], "Juneteenth")
        for new_years_eve in ("2004-12-31", "2010-12-31", "2021-12-31", "2027-12-31"):
            self.assertEqual(us_sessions.assess(new_years_eve)["status"], "scheduled_session")
        self.assertEqual(us_sessions.assess("2023-01-02")["reason"], "New Year's Day")

    def test_emergency_closures_and_reopenings(self):
        for closed in ("2001-09-11", "2001-09-12", "2001-09-13", "2001-09-14", "2004-06-11",
                       "2007-01-02", "2012-10-29", "2012-10-30", "2018-12-05", "2025-01-09"):
            result = us_sessions.assess(closed)
            self.assertEqual(result["status"], "closed", closed)
            self.assertTrue(result["source"].startswith("https://"))
        for opened in ("2000-03-02", "2001-09-17", "2007-01-03", "2012-10-31", "2018-12-06", "2025-01-10"):
            self.assertEqual(us_sessions.assess(opened)["status"], "scheduled_session", opened)

    def test_market_gate_uses_calendar_outside_years_depends_on_dated_source(self):
        def gate(cutoff):
            market = dict(price_date=cutoff, currency="USD", market_cap="1000",
                          cap_basis="all_common_classes_raw_close", cap_source="https://example.invalid/quote")
            record = dict(market=market, scope="us_domestic_operating_common", universe_date=cutoff)
            outcome = smallcap.eligibility(record, {"cik": "1", "symbol": "ABC"}, {}, cutoff, None, (1e6, 1e7, 1e9))
            return outcome, record

        for closed in ("2025-07-04", "2025-01-09"):
            outcome, record = gate(closed)
            self.assertEqual(outcome[:2], ("scope_unknown", "non_session_date"))
            self.assertEqual(record["market_session"]["status"], "closed")
        self.assertEqual(gate("2025-07-03")[0][0], "in_scope")
        for outside in ("1999-10-07", "2029-06-05"):
            outcome, record = gate(outside)
            self.assertEqual(outcome[0], "in_scope")
            self.assertEqual(record["market_session"]["status"], "outside_calendar_range")
            self.assertEqual(record["market_session"]["market_evidence"], "https://example.invalid/quote")


if __name__ == "__main__":
    unittest.main()
