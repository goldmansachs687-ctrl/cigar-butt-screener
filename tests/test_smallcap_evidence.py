"""Boundary tests. All prices, cash, events and sources here are synthetic."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import smallcap as evidence


AS_OF = "2025-06-30"
PERIOD = "2025-03-31"
CIK = "0000000001"


def source(kind, day):
    return {"kind": kind, "url": "https://example.invalid/research", "locator": "synthetic case",
            "observed": day, "available": day}


def fact(value, src="balance", unit="USD"):
    return {"v": str(value), "unit": unit, "src": src}


def issuer():
    return {"cik": CIK, "currency": "USD",
            "sources": {"balance": source("filing", PERIOD), "review": source("review", AS_OF),
                        "quote": source("raw_close", AS_OF), "notice": source("issuer_disclosure", AS_OF)},
            "routes": {"net_cash": {"basis": "consolidated", "period_end": PERIOD, "reconciliation_src": "balance",
                                    "reported_cash": fact(150), "additional_near_cash": fact(20),
                                    "unavailable_cash": fact(5), "liabilities": fact(50),
                                    "preferred": fact(3), "outside_interests": fact(2)},
                       "listed_stakes": {"coverage_src": "review", "lots": [
                           {"id": "subsidiary", "share_class": "SUB-common",
                            "shares": dict(fact(11, "balance", "shares"), share_class="SUB-common"),
                            "close": dict(fact(10, "quote", "USD/share"), share_class="SUB-common")}]},
                       "corporate_events": {"coverage_src": "review", "events": [
                           {"id": "sale", "type": "asset_sale", "stage": "signed", "src": "notice",
                            "gross_proceeds": fact(300, "notice")}]}}}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.issuer = issuer()

    def run_routes(self, cap=100, **opts):
        return evidence.evaluate_routes({CIK: self.issuer}, CIK, AS_OF, cap, **opts)

    def test_cash_deducts_all_claims_and_uses_strict_comparison(self):
        cash = self.run_routes()["net_cash"]
        self.assertEqual((cash["net_cash"], cash["status"]), ("110", "hit"))
        self.assertEqual(self.run_routes(110)["net_cash"]["status"], "not_matched")
        route = self.issuer["routes"]["net_cash"]
        del route["preferred"]
        self.assertEqual(self.run_routes()["net_cash"]["status"], "insufficient")

    def test_holdings_are_gross_and_events_do_not_imply_cash_received(self):
        rows = self.run_routes()
        holding = rows["listed_stakes"]
        self.assertEqual((holding["gross_listed_value"], holding["status"], holding["level"]),
                         ("110", "hit", "gross_stake_lead_only"))
        self.assertEqual(self.run_routes(110)["listed_stakes"]["status"], "not_matched")
        event = rows["corporate_events"]
        self.assertEqual(event["status"], "hit")
        self.assertIsNone(event["events"][0]["common_distribution"])
        self.assertEqual(event["events"][0]["gross_proceeds"], "300")

    def test_duplicate_interest_and_missing_class_are_incomplete(self):
        lots = self.issuer["routes"]["listed_stakes"]["lots"]
        lots.append(dict(lots[0], id="alternate"))
        self.assertEqual(self.run_routes()["listed_stakes"]["status"], "insufficient")
        lots.pop()
        del lots[0]["share_class"]
        self.assertEqual(self.run_routes()["listed_stakes"]["status"], "insufficient")

    def test_quote_currency_date_and_kind_checked(self):
        issuer_source = self.issuer["sources"]["quote"]
        for change in ({"observed": PERIOD}, {"available": "2025-07-01"}, {"kind": "adjusted_close"}):
            self.issuer["sources"]["quote"] = dict(issuer_source, **change)
            self.assertEqual(self.run_routes()["listed_stakes"]["status"], "insufficient")
        self.issuer["sources"]["quote"] = issuer_source
        self.issuer["routes"]["listed_stakes"]["lots"][0]["close"]["unit"] = "EUR/share"
        self.assertEqual(self.run_routes()["listed_stakes"]["status"], "insufficient")

    def test_inconsistent_class_cannot_price_a_different_security(self):
        lot = self.issuer["routes"]["listed_stakes"]["lots"][0]
        lot["close"]["share_class"] = "SUB-preferred"
        self.assertEqual(self.run_routes()["listed_stakes"]["status"], "insufficient")
        del lot["close"]["share_class"]
        self.assertEqual(self.run_routes()["listed_stakes"]["status"], "insufficient")
        self.issuer["sources"]["quote"]["share_class"] = "SUB-common"
        self.assertEqual(self.run_routes()["listed_stakes"]["status"], "hit")

    def test_announced_without_amount_or_market_cap_but_withdrawn_or_paid_is_closed(self):
        event = self.issuer["routes"]["corporate_events"]["events"][0]
        del event["gross_proceeds"]
        for stage in ("proposed", "signed", "approved", "completed"):
            event["stage"] = stage
            self.assertEqual(self.run_routes(cap=None)["corporate_events"]["status"], "hit")
        event.update(type="liquidation_distribution")
        for stage in ("withdrawn", "paid", "completed"):
            event["stage"] = stage
            self.assertEqual(self.run_routes()["corporate_events"]["status"], "not_matched")

    def test_conflicting_or_duplicate_withdrawn_transaction_cannot_be_a_hit(self):
        rows = self.issuer["routes"]["corporate_events"]["events"]
        rows[0]["stage"] = "withdrawn"
        for other_id in ("sale", "SALE", "second-name-same-notice-and-locator"):
            rows.append(dict(rows[0], stage="signed", id=other_id))
            self.assertEqual(self.run_routes()["corporate_events"]["status"], "insufficient")
            rows.pop()
        self.assertEqual(self.run_routes()["corporate_events"]["status"], "not_matched")

    def test_mixed_periods_and_undetermined_minority_claims_are_incomplete(self):
        cash = self.issuer["routes"]["net_cash"]
        self.issuer["sources"]["prior"] = source("filing", "2024-12-31")
        cash["liabilities"]["src"] = "prior"
        self.assertEqual(self.run_routes()["net_cash"]["status"], "insufficient")
        cash["liabilities"]["src"] = "balance"
        cash["outside_interests"] = None
        self.assertEqual(self.run_routes()["net_cash"]["status"], "insufficient")

    def test_only_dated_review_yields_a_negative_empty_result(self):
        routes = self.issuer["routes"]
        for name, key in (("listed_stakes", "lots"), ("corporate_events", "events")):
            routes[name][key] = []
            self.assertEqual(self.run_routes()[name]["status"], "not_matched")
            del routes[name]["coverage_src"]
            self.assertEqual(self.run_routes()[name]["status"], "insufficient")
        self.issuer["sources"]["balance"]["available"] = "2025-07-01"
        self.assertEqual(self.run_routes()["net_cash"]["status"], "insufficient")
        self.assertTrue(all(r["status"] == "insufficient" for r in
                            evidence.evaluate_routes({}, CIK, AS_OF, 50).values()))

    def test_auto_sec_cash_and_liabilities_need_matching_date_currency_and_adjustments(self):
        route = self.issuer["routes"]["net_cash"]
        del route["reported_cash"], route["liabilities"]
        snapshot = {"cik": CIK, "filing": {"period_end": PERIOD, "filed": "2025-05-01",
                    "index_url": "https://example.invalid/filing", "accession": "synthetic"},
                    "facts": [{"tag": tag, "unit": "USD", "taxonomy": "us-gaap",
                               "values": [value], "conflicting_values": False}
                              for tag, value in (("CashAndCashEquivalentsAtCarryingValue", "150"),
                                                 ("Liabilities", "50"), ("ShortTermInvestments", "1000"),
                                                 ("MarketableSecuritiesCurrent", "1000"))]}
        cash = self.run_routes(snapshot=snapshot)["net_cash"]
        self.assertEqual((cash["net_cash"], cash["status"]), ("110", "hit"))
        self.assertEqual(len([s for s in cash["sources"] if s.startswith("sec:")]), 2)
        route["reported_cash"] = fact(151)
        self.assertEqual(self.run_routes(snapshot=snapshot)["net_cash"]["status"], "insufficient")
        del route["reported_cash"]
        snapshot["facts"][0]["unit"] = "EUR"
        self.assertEqual(self.run_routes(snapshot=snapshot)["net_cash"]["status"], "insufficient")
        snapshot["facts"][0]["unit"] = "USD"
        del route["unavailable_cash"]
        self.assertEqual(self.run_routes(snapshot=snapshot)["net_cash"]["status"], "insufficient")

    def test_local_archive_checked_and_bundle_is_point_in_time(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            data = b"Review record"
            (base / "memo.txt").write_bytes(data)
            review = self.issuer["sources"]["review"]
            review.update(url="archive:memo.txt", sha256=hashlib.sha256(data).hexdigest())
            payload = {"version": 1, "as_of": AS_OF, "issuers": [self.issuer]}
            path = base / "evidence.json"
            path.write_text(json.dumps(payload))
            index = evidence.load_evidence(path, AS_OF)
            self.assertEqual(evidence.evaluate_routes(index, 1, AS_OF, 20)["corporate_events"]["status"], "hit")
            (base / "memo.txt").write_bytes(b"modified")
            self.assertEqual(evidence.evaluate_routes(index, 1, AS_OF, 20)["corporate_events"]["status"], "insufficient")
            with self.assertRaisesRegex(ValueError, "as_of"):
                evidence.load_evidence(path, "2025-07-01")
            payload["issuers"].append(dict(self.issuer, cik="1"))
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(ValueError, "duplicate"):
                evidence.load_evidence(path, AS_OF)


if __name__ == "__main__":
    unittest.main()
