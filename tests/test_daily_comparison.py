"""CIK-based changes between dated, published daily watchlists."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import daily_scan


def row(cik, symbol, status="pass", name=None):
    return dict(cik=str(cik).zfill(10), symbol=symbol, tier_3_status=status, flags=[], issuer_name=name or symbol,
                filing_url=f"https://www.sec.gov/Archives/edgar/data/{cik}/000000000126000001/report.htm")


def watchlist(path, day, entries):
    lines = [f"# 每日候选 V4 · {day}", f"**{len(entries)} 家**（上限 20）。",
             "| 代码与原件 | 档 | 排雷 |", "|---|---|---|"]
    for issuer, grade in entries:
        lines.append(f"| [{issuer['symbol']}]({issuer['filing_url']}) | {grade} | {issuer['tier_3_status']} |")
    (path / "daily_candidates.md").write_text("\n".join(lines) + "\n")


class ComparisonTests(unittest.TestCase):
    def test_ticker_reuse_exited_issuer_status_and_amended_filings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "submissions").mkdir()
            old, left = row(1, "OLD", name="Old Co"), row(2, "REUSED")
            new_name, new = row(1, "NEW", "caution", "New Co"), row(3, "REUSED")
            watchlist(root, "2026-11-29", [(old, "B"), (left, "C")])
            (root / "tier3_filtered.json").write_text(json.dumps({"as_of_eod":"2026-11-29", "candidates":[old, left]}))
            dates = ["2026-11-29", "2026-11-30", "2026-12-01", "2026-12-02"]
            for number in range(1,4):
                events = (["2.01", "2.01, 5.02", "2.02", "3.01"] if number == 1 else
                          ["", "3.01", "5.02", ""] if number == 2 else ["", "", "", ""])
                recent = {"form":["8-K", "8-K", "8-K/A", "8-K"], "filingDate":dates, "items":events,
                          "accessionNumber":[f"000000000{number}-26-00000{i}" for i in range(1,5)],
                          "primaryDocument":["event.htm"] * 4}
                (root/"submissions"/f"CIK{number:010}.json").write_text(json.dumps(
                    {"cik":number,"filings":{"recent":recent, "files":[]}}))
            prior = daily_scan.previous_scan(root, "2026-12-01")
            report = daily_scan.change_summary(prior, [(new_name, ["A"], []), (new, ["D"], [])],
                    {"candidates":[new_name, new, row(2, "REUSED", "trap_flagged")]}, root, "2026-12-01")
            lines = report.splitlines()
            self.assertIn("/data/3/", next(l for l in lines if "new_entrants" in l))
            self.assertIn("/data/2/", next(l for l in lines if "exited" in l))
            self.assertIn("代码 OLD → NEW", report)
            self.assertIn("名称 Old Co → New Co", report)
            self.assertIn("档位 B → A", report)
            self.assertIn("排雷 pass → trap_flagged", report)
            self.assertIn("排雷 pass → caution", report)
            self.assertEqual(report.count("Item 5.02"), 2)
            self.assertEqual(report.count("Item 3.01"), 1)
            self.assertEqual(report.count("Item 2.01"), 1)
            self.assertNotIn("Item 2.02", report)
            self.assertNotIn("2026-12-02", report)
            self.assertIn("SEC 事项索引覆盖不足", report)

    def test_older_missing_daily_snapshot_is_not_an_empty_watchlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = row(1, "ONE", "caution")
            (root/"tier3_filtered.json").write_text(json.dumps({"as_of_eod":"2026-11-30", "candidates":[row(1,"ONE")]}))
            prior = daily_scan.previous_scan(root, "2026-12-01")
            report = daily_scan.change_summary(prior, [(current, ["C"], [])], {"candidates":[current]}, None, "2026-12-01")
            self.assertIn("new_entrants`　待核", report)
            self.assertIn("exited`　待核", report)
            self.assertIn("排雷 pass → caution", report)
            self.assertIn("SEC 事项索引覆盖不足", report)
            self.assertNotIn("无新增申报", report)

    def test_exited_issuer_can_be_read_from_pinned_bulk_including_dated_shards(self):
        cik, acc = "0000000007", "0000000007-26-000002"
        name = "CIK0000000007-submissions-001.json"
        recent = {"form":[], "accessionNumber":[], "filingDate":[], "items":[]}
        bulk = Mock()
        bulk.get_submissions.return_value = {"cik":7, "filings":{"recent":recent,
            "files":[{"name":name, "filingFrom":"2026-10-01", "filingTo":"2026-11-30"}]}}
        bulk.read_submission_archive.return_value = {"form":["8-K/A"], "accessionNumber":[acc],
            "filingDate":["2026-11-30"], "items":["3.01"], "primaryDocument":["notice.htm"]}
        events, gaps = daily_scan.comparison_events({cik}, [], None, "2026-11-29", "2026-12-01", bulk)
        self.assertEqual(gaps, [])
        self.assertEqual([(c, e["accession"], e["item"]) for c, e in events], [(cik, acc, "3.01")])
        bulk.read_submission_archive.assert_called_once_with(cik, name)

    def test_same_directory_replay_and_prior_date_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = row(1, "ONE")
            watchlist(root, "2026-12-01", [(one, "C")])
            prior = daily_scan.previous_scan(root, "2026-12-01")
            report = daily_scan.change_summary(prior, [(one, ["C"], [])], {"candidates":[one]}, None, "2026-12-01")
            for key in ("exited", "new_entrants", "status_changed"):
                self.assertIn(key + "`　无", report)
            # A comparison section can precede the main table in the next published report.
            doc = root / "daily_candidates.md"
            title, rest = doc.read_text().split("\n", 1)
            doc.write_text(title + "\n" + report + "\n" + rest)
            self.assertEqual(daily_scan.previous_scan(root, "2026-12-01"), prior)
            with self.assertRaisesRegex(ValueError, "after"):
                daily_scan.previous_scan(root, "2026-11-30")
