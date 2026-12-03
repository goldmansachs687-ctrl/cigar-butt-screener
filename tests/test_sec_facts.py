"""Synthetic SEC-shaped test records for temporal integrity and conflicts, never issuer data."""
import argparse
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sec_facts


CIK = "9999999999"
Q2 = "9999999999-25-000002"
AMEND = "9999999999-25-000003"
Q3 = "9999999999-25-000004"
HISTORY = "CIK9999999999-submissions-001.json"


def observation(acc, end, filed, val, form="10-Q", **extra):
    return dict(accn=acc, end=end, filed=filed, form=form, val=val, **extra)


def columns(rows):
    keys = ("accessionNumber", "form", "filingDate", "reportDate")
    return {key: [r[i] for r in rows] for i, key in enumerate(keys)}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.args = argparse.Namespace(
            cik=CIK, as_of="2025-11-04", accession=None, period_end=None, input=self.directory/"facts.json",
            submissions_input=self.directory/"submissions.json", user_agent=None, archive_dir=None, output=None)
        self.q2 = (Q2, "10-Q", "2025-08-01", "2025-06-30")
        self.amend = (AMEND, "10-Q/A", "2025-11-03", "2025-06-30")
        self.q3 = (Q3, "10-Q", "2025-11-01", "2025-09-30")
        self.assets = [
            observation(Q2, self.q2[3], self.q2[2], 10),
            observation(Q3, self.q3[3], self.q3[2], 20),
            observation(Q3, self.q2[3], self.q3[2], 3),
            observation(Q3, self.q3[3], self.q3[2], 4, start="2025-07-01"),
        ]
        self.liab = [observation(Q2, self.q2[3], self.q2[2], 5)]
        self.save_facts()
        self.save_submissions([self.q3, self.amend, self.q2])

    def save_facts(self):
        contents = {"cik": CIK, "entityName": "SYNTHETIC TEST", "facts": {"us-gaap": {
            "AssetsCurrent": {"units": {"USD": self.assets}},
            "Liabilities": {"units": {"USD": self.liab}},
        }}}
        self.args.input.write_text(json.dumps(contents))

    def save_submissions(self, rows, archives=None):
        contents = {"cik": CIK, "filings": {"recent": columns(rows), "files": archives or []}}
        self.args.submissions_input.write_text(json.dumps(contents))

    def test_latest_balance_date_keeps_comparatives_and_prior_accessions_out(self):
        out = sec_facts.run(self.args)
        self.assertEqual(out["filing"]["accession"], Q3)
        self.assertEqual(out["facts"][0]["values"], ["20"])
        self.assertIn("Liabilities", out["missing_tags"])

    def test_amendment_without_matching_facts_remains_empty(self):
        self.args.period_end = self.q2[3]
        out = sec_facts.run(self.args)
        self.assertEqual(out["filing"]["accession"], AMEND)
        self.assertEqual(out["status"], "no_matching_facts")

    def test_no_future_filing_and_original_only_when_asof_precedes_amendment(self):
        self.args.as_of = "2025-10-31"
        out = sec_facts.run(self.args)
        self.assertEqual(out["filing"]["accession"], Q2)
        self.args.as_of = "2025-07-31"
        with self.assertRaisesRegex(ValueError, "no matching"):
            sec_facts.run(self.args)

    def test_duplicate_conflict_visible(self):
        self.assets.append(observation(Q3, self.q3[3], self.q3[2], 30))
        self.save_facts()
        row = sec_facts.run(self.args)["facts"][0]
        self.assertEqual(row["values"], ["20", "30"])
        self.assertTrue(row["conflicting_values"])

    def test_offline_manual_pair_and_archive_hash(self):
        self.args.submissions_input = None
        with self.assertRaisesRegex(ValueError, "offline use requires"):
            sec_facts.run(self.args)
        self.args.accession, self.args.period_end = Q3, self.q3[3]
        self.args.archive_dir = self.directory / "raw"
        out = sec_facts.run(self.args)
        self.assertEqual(out["filing"]["period_end_source"], "user_supplied")
        record = out["sources"][0]
        actual = (self.args.archive_dir/record["archive_file"]).read_bytes()
        self.assertEqual(hashlib.sha256(actual).hexdigest(), record["sha256"])
        self.args.as_of = "2025-10-31"
        with self.assertRaisesRegex(ValueError, "outside cutoff"):
            sec_facts.run(self.args)

    def test_missing_older_submissions_fail_closed_then_load_sibling(self):
        self.args.as_of = "2025-08-02"
        self.save_submissions([self.q3, self.amend], [
            {"name": HISTORY, "filingFrom": "2024-01-01", "filingTo":"2025-08-01"}])
        with self.assertRaises(FileNotFoundError):
            sec_facts.run(self.args)
        (self.directory / HISTORY).write_text(json.dumps(columns([self.q2])))
        self.assertEqual(sec_facts.run(self.args)["filing"]["accession"], Q2)

    def test_same_date_tie_requires_explicit_accession(self):
        self.save_submissions([self.q2, (AMEND, "10-Q/A", self.q2[2], self.q2[3])])
        with self.assertRaisesRegex(ValueError, "multiple filings"):
            sec_facts.run(self.args)
        self.args.accession = Q2
        self.assertEqual(sec_facts.run(self.args)["filing"]["accession"], Q2)

    def test_currency_and_scope_are_not_inferred(self):
        doc = json.loads(self.args.input.read_text())
        units = doc["facts"]["us-gaap"]["AssetsCurrent"]["units"]
        units["EUR"] = [observation(Q3, self.q3[3], self.q3[2], 88)]
        units["USD-per-shares"] = [observation(Q3, self.q3[3], self.q3[2], 99)]
        self.args.input.write_text(json.dumps(doc))
        values = sec_facts.run(self.args)["facts"]
        self.assertEqual({v["unit"] for v in values}, {"USD", "EUR"})

    def test_cik_mismatch_rejected(self):
        self.args.cik = "1111111111"
        with self.assertRaisesRegex(ValueError, "CIK does not match"):
            sec_facts.run(self.args)

    def test_annotated_local_excerpt_preserves_its_distinct_provenance(self):
        data = json.loads(self.args.input.read_text())
        data["_source_excerpt"] = {"url": "https://example.invalid/test", "locator": "Synthetic test, page 1"}
        self.args.input.write_text(json.dumps(data))
        source = sec_facts.run(self.args)["sources"][0]
        self.assertEqual(source["mode"], "local_excerpt")
        self.assertEqual(source["original_url"], data["_source_excerpt"]["url"])
        self.assertEqual(source["locator"], data["_source_excerpt"]["locator"])


if __name__ == "__main__":
    unittest.main()
