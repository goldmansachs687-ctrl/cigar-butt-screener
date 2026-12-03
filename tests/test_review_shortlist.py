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
