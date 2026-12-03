"""Strict Layer 1 tests using dated directory, price/volume and SEC shapes."""
import json
import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_universe as bu


AS_OF = "2024-11-15"
CIK = "0000001000"
ACC = "0000001000-24-000001"


def stamp(day):
    return int(datetime.fromisoformat(day + "T09:30").replace(tzinfo=bu.NY).timestamp())


def chart(symbol="TINY", price=49.9900016784668, volume=100000, cutoff=AS_OF):
    days = list(bu.session_window(cutoff))
    return {"chart": {"result": [{"meta": {"currency": "USD", "symbol": symbol, "instrumentType": "EQUITY",
                "regularMarketTime": stamp(cutoff)}, "timestamp": list(map(stamp, days)),
                "indicators": {"quote": [{"close": [price] * 20, "volume": [volume] * 20}]}}]}}


def issuer_sources(sic="6512"):
    sub = {"cik": CIK, "sic": sic, "stateOfIncorporation": "DE", "filings": {"recent": {
        "form": ["10-Q"], "filingDate": ["2024-11-12"]}, "files": []}}
    facts = {"cik": CIK, "facts": {"us-gaap": {"AssetsCurrent": {}}, "dei": {
        "EntityCommonStockSharesOutstanding": {"units": {"shares": [{
            "end": "2024-11-04", "filed": "2024-11-12", "val": 1000000, "accn": ACC, "form": "10-Q"}]}}}}}
    return {"submissions": sub, "companyfacts": facts}


class StrictUniverse(unittest.TestCase):
    def test_quote_uses_twenty_sessions_and_recovers_split_basis(self):
        data = chart()
        res = data["chart"]["result"][0]
        future = stamp("2024-11-18")
        res["timestamp"].append(future)
        res["meta"]["regularMarketTime"] = future
        res["meta"]["regularMarketPrice"] = 1e8
        bar = res["indicators"]["quote"][0]
        bar["close"].append(1e8)
        bar["volume"].append(1e9)
        res["events"] = {"splits": {"1": {"date": future, "numerator": 1, "denominator": 10}}}
        result = bu.confirmed_quote(data, AS_OF, "TINY")
        self.assertEqual(result["close"], "4.999")
        self.assertEqual(result["volume_sessions"], 20)
        self.assertEqual(result["regular_market_price"], "")
        self.assertEqual(result["window_first_session"], bu.session_window(AS_OF)[0])
        self.assertAlmostEqual(float(result["unrounded_adv"]), 4999000, delta=1)
        for key in ("close", "volume"):
            del bar[key][1]
        del res["timestamp"][1]
        with self.assertRaisesRegex(bu.Exclusion, "incomplete_price_volume_window"):
            bu.confirmed_quote(data, AS_OF, "TINY")

    def test_zero_volume_cutoff_and_subpenny_prices(self):
        data = chart(price=.00234567)
        self.assertEqual(bu.confirmed_quote(data, AS_OF, "TINY")["close"], "0.00234567")
        data["chart"]["result"][0]["indicators"]["quote"][0]["volume"][-1] = 0
        with self.assertRaisesRegex(bu.Exclusion, "no_asof_trade"):
            bu.confirmed_quote(data, AS_OF, "TINY")

    def test_same_session_precision_requires_regular_close_and_preserves_older_bars(self):
        data = chart(price=.2, volume=100000)
        meta = data["chart"]["result"][0]["meta"]
        end = bu.session_close(AS_OF)
        meta.update(regularMarketPrice=.2048, regularMarketTime=int(end.timestamp()) + 3)
        result = bu.confirmed_quote(data, AS_OF, "TINY")
        self.assertEqual((result["close"], result["daily_bar_close"]), ("0.2048", "0.2"))
        self.assertEqual(result["avg_dollar_volume_20d"], "20024.00")
        for offset in (-1, -3600, 60, 3600):
            meta["regularMarketTime"] = int(end.timestamp()) + offset
            self.assertEqual(bu.confirmed_quote(data, AS_OF, "TINY")["close"], "0.2")
        meta.update(regularMarketPrice=.21, regularMarketTime=int(end.timestamp()))
        with self.assertRaisesRegex(bu.Exclusion, "regular_close_conflict"):
            bu.confirmed_quote(data, AS_OF, "TINY")
        self.assertEqual(bu.session_close("2026-11-27").hour, 13)
        self.assertEqual(bu.session_close("2026-12-24").hour, 13)
        self.assertEqual(bu.session_close("2025-07-03").hour, 13)
        self.assertEqual(bu.session_close("2026-07-02").hour, 16)
        short_date = "2024-11-29"
        shortened = chart(price=.2, cutoff=short_date)
        meta = shortened["chart"]["result"][0]["meta"]
        end = bu.session_close(short_date)
        meta.update(regularMarketPrice=.2048, regularMarketTime=int(end.timestamp()) + 1)
        self.assertEqual(bu.confirmed_quote(shortened, short_date, "TINY")["close"], "0.2048")
        meta["regularMarketTime"] = int(end.timestamp()) + 3 * 3600
        self.assertEqual(bu.confirmed_quote(shortened, short_date, "TINY")["close"], "0.2")

    def test_share_fact_conflicts_and_future_dates(self):
        facts = issuer_sources()["companyfacts"]
        values = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        values.extend([dict(values[0], end="2024-12-01"), dict(values[0], filed="2024-12-01", val=3000000)])
        self.assertEqual(bu.extract_latest_shares(facts, AS_OF, strict=True)["shares"], "1000000")
        values.append(dict(values[0], val=2000000))
        with self.assertRaisesRegex(bu.Exclusion, "conflicting_latest_shares"):
            bu.extract_latest_shares(facts, AS_OF, strict=True)

    def test_recent_8k_actual_counts_and_unverified_offering_take_precedence_over_old_quarter(self):
        facts = issuer_sources()["companyfacts"]
        values = facts["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        actual = dict(values[0], form="8-K/A", val=1200000, end="2024-11-13", filed="2024-11-14")
        values.append(actual)
        result = bu.extract_latest_shares(facts, AS_OF, strict=True)
        self.assertEqual((result["shares"], result["shares_form"]), ("1200000", "8-K/A"))
        values.append(dict(actual, form="S-3", val=2400000, end=AS_OF, filed=AS_OF))
        with self.assertRaisesRegex(bu.Exclusion, "newer_share_disclosure_needs_reconciliation"):
            bu.extract_latest_shares(facts, AS_OF, strict=True)

    def test_bulk_construction_reconciles_exclusions_and_includes_operating_real_estate(self):
        class Store:
            def read(self, cik, kind):
                src = issuer_sources("6021" if cik.endswith("1") else "6512")[kind]
                src["cik"] = cik
                return src
        with tempfile.TemporaryDirectory() as temp:
            quotes = Path(temp)
            (quotes / "TINY.json").write_text(json.dumps(chart()))
            candidates = [{"cik": CIK, "symbol": "TINY", "name": "Real Estate Operating Corp"},
                          {"cik": "0000001001", "symbol": "BANK", "name": "Financial Holding"},
                          {"cik": "0000001002", "symbol": "NODT", "name": "No Data"}]
            rows, stats = bu.build_rows(candidates, AS_OF, strict=True, bulk=Store(), yahoo_dir=quotes)
            self.assertEqual([row["symbol"] for row in rows], ["TINY"])
            self.assertEqual(rows[0]["market_cap"], "49990000.00")
            self.assertEqual(rows[0]["shares_filed"], "2024-11-12")
            self.assertEqual(stats["rejection_counts"], {"financial_spac_or_nonoperating_sic": 1, "missing_quote": 1})
            self.assertEqual(stats["input_candidates"], stats["selected"] + sum(stats["rejection_counts"].values()))

    def test_directory_coverage_multiclass_and_vintage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sec = {"fields": ["cik", "name", "ticker", "exchange"],
                   "data": [[1,"Issuer 1","TINY","Nasdaq"],[2,"Issuer 2","DUAL","NYSE"],
                            [2,"Issuer 2","DUAX","NYSE"]]}
            (root/"company_tickers_exchange.json").write_text(json.dumps(sec))
            tail = "File Creation Time: 1118202407:00||||\n"
            (root/"nasdaqlisted.txt").write_text(
                "Symbol|Security Name|ETF|Test Issue\nTINY|Tiny Operating Company|N|N\n" + tail)
            (root/"otherlisted.txt").write_text(
                "ACT Symbol|Security Name|ETF|Test Issue|Exchange\nDUAL|First Class|N|N|N\nDUAX|Second Class|N|N|N\n" + tail)
            rows = bu.directory_candidates(root, AS_OF)
            self.assertEqual([r["symbol"] for r in rows], ["TINY"])
            self.assertEqual(rows.coverage["exclusions"]["multiple_or_class_specific"], 2)
            self.assertEqual(rows.coverage["universe_provenance"], "next_session_premarket_directory_proxy")
            with self.assertRaisesRegex(ValueError, "dated archive"):
                bu.directory_candidates(root, "2024-11-01")

    def test_newer_issuer_classifications_cannot_reconstruct_an_older_universe(self):
        class NewArchive:
            manifest = {"archives": {"submissions": {
                "url": "https://www.sec.gov/Archives/example.zip", "last_modified": "2025-12-01T05:00:00+00:00"}}}
        with self.assertRaisesRegex(ValueError, "contemporaneous"):
            bu.build_rows([], AS_OF, strict=True, bulk=NewArchive())

    def test_transient_chart_failure_retries_and_cached_input_is_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = bu.ChartCache(Path(temp))
            with patch.object(bu, "_http_get_bytes", side_effect=[TimeoutError(), json.dumps(chart()).encode()]) as getter:
                with patch.object(bu.time, "sleep"):
                    data, source = cache.get("TINY", AS_OF)
                    second, same = cache.get("TINY", AS_OF, allow_fetch=False)
                self.assertEqual((data, source), (second, same))
                self.assertEqual(getter.call_count, 2)

    def test_sparse_extended_quote_replays_the_same_exclusion(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = bu.ChartCache(Path(temp))
            sparse = chart()
            record = sparse["chart"]["result"][0]
            record["timestamp"].pop(0)
            for column in record["indicators"]["quote"][0].values():
                column.pop(0)
            with patch.object(bu, "_http_get_bytes", return_value=json.dumps(sparse).encode()) as getter:
                for live in (True, False):
                    payload, _ = cache.get("TINY", AS_OF, since="2024-09-30", allow_fetch=live)
                    with self.assertRaisesRegex(bu.Exclusion, "incomplete_price_volume_window"):
                        bu.confirmed_quote(payload, AS_OF, "TINY")
            getter.assert_called_once()


if __name__ == "__main__":
    unittest.main()
