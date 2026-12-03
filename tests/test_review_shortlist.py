import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review_shortlist as review


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.source = dict(url="https://www.sec.gov/Archives/edgar/data/123/000000012326000001/q.htm",
                           filed="2026-11-01", locator="10-Q Note 2")
        self.row = dict(cik="123", symbol="EX", name="Example", decision="观察", business="业务",
                        reason="依据", risk="风险", trigger="条件", sources=[self.source])
        self.roster = dict(as_of="2026-12-01", complete=True, members={"0000000123": dict(symbol="EX", tier="C")})

    def render(self, rows):
        data = dict(as_of="2026-12-01", conclusion="结论", criteria="标准", evidence_note="依据", issuers=rows)
        (self.path / "review_decisions.json").write_text(json.dumps(data))
        with patch.object(review.daily_scan, "previous_scan", return_value=self.roster):
            return review.render(self.path)

    def test_observation_is_not_an_admission(self):
        self.assertIn("正式入选 0 家", self.render([self.row]))
        self.assertIn("观察理由", self.render([self.row]))

    def test_missing_duplicate_and_changed_ticker(self):
        for rows in ([], [self.row, self.row], [dict(self.row, symbol="WRONG")]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.render(rows)

    def test_other_issuer_and_future_evidence(self):
        for source in (dict(self.source, filed="2026-12-02"),
                       dict(self.source, url=self.source["url"].replace("data/123", "data/456"))):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.render([dict(self.row, sources=[source])])

    def test_layer_three_includes_an_unranked_pass_and_only_light_cautions(self):
        candidate = dict(cik="123", symbol="EX", issuer_name="Example", tier_3_status="pass",
                         sector_bucket="operating_non_biotech", dilution_count=0,
                         accession="0000000123-26-000001", period_end="2026-09-30", filed="2026-11-01",
                         form="10-Q", flags=[], filing_url=self.source["url"],
                         cash_runway={"annualized_fcf_usd": "20"})
        light = dict(candidate, cik="124", symbol="EXT", tier_3_status="caution",
                     flags=["review_MinorityInterest"])
        source = dict(as_of_eod="2026-12-01", candidate_count=4, candidates=[
            candidate, light, dict(light, cik="125", symbol="HEAVY", flags=["low_cash_runway"]),
            dict(light, cik="126", symbol="NEG", cash_runway={"annualized_fcf_usd": "-5"})])
        original = self.path / "tier3_filtered.json"
        original.write_text(json.dumps(source))
        raw = json.dumps(review.risk_projection(original.read_bytes())).encode()
        (self.path / review.POOL_FILE).write_bytes(raw)
        data = dict(scope="eligible_layer_three", population_sha256=hashlib.sha256(raw).hexdigest())
        with patch.object(review.daily_scan, "previous_scan", return_value=self.roster):
            selected = review.review_members(self.path, data, self.roster["as_of"])
            self.assertEqual(set(selected), {"0000000123", "0000000124"})
            self.assertIsNone(selected["0000000124"]["tier"])
            original.write_text(json.dumps(dict(source, as_of_eod="2026-11-30")))
            with self.assertRaisesRegex(ValueError, "original"):
                review.review_members(self.path, data, self.roster["as_of"])
            original.unlink()
            self.assertEqual(review.review_members(self.path, data, self.roster["as_of"]), selected)
            with self.assertRaisesRegex(ValueError, "digest"):
                review.review_members(self.path, dict(data, population_sha256="wrong"), self.roster["as_of"])

    def test_projection_rejects_duplicate_cik_before_filtering(self):
        c = dict.fromkeys(review.POOL_FIELDS, "1")
        c["cash_runway"] = {}
        raw = json.dumps(dict(as_of_eod="2026-12-01", candidate_count=2, candidates=[c, c])).encode()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            review.risk_projection(raw)

    def test_related_filing_needs_its_own_identity_and_description(self):
        ref = dict(self.source, cik="456", url=self.source["url"].replace("data/123", "data/456"))
        with self.assertRaises(ValueError):
            self.render([dict(self.row, related_sources=[ref])])
        report = self.render([dict(self.row, related_sources=[dict(ref, relationship="被投资公司")])])
        self.assertIn("被投资公司", report)
