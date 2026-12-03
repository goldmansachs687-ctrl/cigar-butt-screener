"""Industry source vintages, SIC exclusions and the FCF-dependent pharma split."""
import hashlib
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_universe
import screener_pipeline as sector
import smallcap
import sync_sec_bulk
import screener_pipeline as trap_filter


CIK = "0000000100"
ACC = "0000000100-26-000003"
CUTOFF = "2026-12-01"
DIGEST = "1" * 64
STAMP = "2026-12-02T04:50:00+00:00"  # 23:50 on cutoff in New York.


def metadata():
    return {"cik": CIK, "sic": "2834", "sicDescription": "Pharmaceutical Preparations",
            "stateOfIncorporation": "DE", "filings": {"files": [], "recent": {
                "accessionNumber": [ACC], "form": ["10-Q"], "filingDate": ["2026-11-13"]}}}


class OfficialArchive:
    def __init__(self, stamp=STAMP):
        self.stamp = stamp
        self.manifest = {"archives": {"submissions": {"url": sector.SEC_SUBMISSIONS_ZIP, "sha256": DIGEST,
                                                     "last_modified": "2026-12-02T05:30:00+00:00"}}}

    def member_modified_utc(self, cik):
        return self.stamp

    def get_submissions(self, cik):
        return metadata()


class SectorEvidenceTests(unittest.TestCase):
    def test_cashflow_rule_uses_only_finite_positive_fcf(self):
        for sic, label in [("2834", ""), ("2835", "In vitro"), ("2836", ""), ("8731", "BIOLOGICAL research")]:
            for fcf in (None, "", "bad", "NaN", 0, "-0.1"):
                self.assertEqual(sector.sector_bucket(sic, label, fcf), "biotech_pharma")
            self.assertEqual(sector.sector_bucket(sic, label, "0.01"), "operating_non_biotech")
        self.assertEqual(sector.sector_bucket("", "PHARMACEUTICAL", -1), "unknown_sector")
        self.assertEqual(sector.sector_bucket("3560", "Industrial machinery", -1), "operating_non_biotech")

    def test_finance_fallback_keeps_verified_operating_companies(self):
        self.assertTrue(sector.excluded_financial("6021", "", "Generic Company"))
        self.assertTrue(sector.excluded_financial("", "FIRE, MARINE AND CASUALTY INSURANCE", "Generic Company"))
        self.assertTrue(sector.excluded_financial("", "FINANCE SERVICES", "Generic Company"))
        self.assertFalse(sector.excluded_financial("7370", "Services", "Insurance Software Company"))
        self.assertFalse(sector.excluded_financial("", "", "Mechanical Engineering"))
        sub = metadata()
        build_universe.domestic_scope(sub, CIK, CUTOFF, "Mechanical Engineering", sector=sector.unknown())

    def test_bdc_state_requires_dated_evidence_for_the_same_issuer(self):
        sub = metadata()
        sub.update(sic="0000", sicDescription="")
        recent = sub["filings"]["recent"]
        recent.update(form=["N-54C", "10-Q", "N-54A", "N-2"],
                      filingDate=["2026-12-02", "2026-11-13", "2025-12-31", "2025-08-01"],
                      accessionNumber=[f"0000000100-26-00000{i}" for i in (4, 3, 2, 1)],
                      fileNumber=["814-01950"] * 4)
        evidence = sector.regulated_fund_evidence(sub, CIK, CUTOFF)
        self.assertEqual(evidence["reason"], "business_development_company")
        self.assertEqual(evidence["periodic"]["accession"], ACC)
        self.assertEqual(evidence["election"]["form"], "N-54A")
        self.assertIn(f"/100/{ACC.replace('-', '')}/", evidence["periodic"]["source"])
        with self.assertRaises(build_universe.Exclusion) as caught:
            build_universe.domestic_scope(sub, CIK, CUTOFF, "Generic Capital Group")
        self.assertEqual(caught.exception.evidence, evidence)
        self.assertIsNone(sector.regulated_fund_evidence(sub, "0000000200", CUTOFF))
        self.assertIsNone(sector.regulated_fund_evidence(sub, CIK, "2026-12-02"))
        # A withdrawal can end a BDC election without erasing separate investment-fund reports.
        recent["form"][-1] = "N-CSR"
        self.assertEqual(sector.regulated_fund_evidence(sub, CIK, "2026-12-02")["reason"], "registered_investment_fund")

    def test_current_periodic_814_catches_bdc_without_locally_visible_election(self):
        sub = metadata()
        recent = sub["filings"]["recent"]
        recent["fileNumber"] = ["814-01950"]
        self.assertEqual(sector.regulated_fund_evidence(sub, CIK, CUTOFF)["periodic"]["file_number"], "814-01950")
        recent["acceptanceDateTime"] = ["2026-12-02T05:01:00Z"]
        self.assertIsNone(sector.regulated_fund_evidence(sub, CIK, CUTOFF))
        recent.pop("acceptanceDateTime")
        recent["fileNumber"][0] = "001-01950"
        archive = {"form": ["10-Q"], "filingDate":["2025-11-12"], "accessionNumber":[ACC], "fileNumber":["814-01950"]}
        self.assertIsNone(sector.regulated_fund_evidence(sub, CIK, CUTOFF, [archive]))

    def test_bulk_time_is_issuer_specific_and_requires_a_pinned_official_source(self):
        rec = sector.industry_evidence(metadata(), CIK, CUTOFF, OfficialArchive())
        self.assertEqual(rec["sector_source_date"], CUTOFF)
        self.assertEqual(rec["sector_source_member"], "CIK0000000100.json")
        self.assertEqual(rec["sector_source_timestamp"], STAMP)
        self.assertFalse(sector.industry_evidence(metadata(), CIK, CUTOFF, OfficialArchive("2026-12-02T05:01:00+00:00"))["sic"])
        unverified = OfficialArchive()
        unverified.manifest["archives"]["submissions"]["url"] = None
        self.assertFalse(sector.industry_evidence(metadata(), CIK, CUTOFF, unverified)["sic"])

    def test_member_timestamp_uses_unix_extra_and_never_local_or_dos_time(self):
        store = object.__new__(sync_sec_bulk.BulkStore)
        store.manifest = OfficialArchive().manifest
        info = zipfile.ZipInfo("CIK0000000100.json", (2026, 12, 2, 5, 30, 0))
        stamp = int(datetime.fromisoformat(STAMP).timestamp())
        info.extra = struct.pack("<HHB", 0x9999, 1, 0) + struct.pack("<HHBI", 0x5455, 5, 1, stamp)
        with patch.object(store, "_entry", return_value=(None, info)):
            self.assertEqual(store.member_modified_utc(CIK), STAMP)
            info.extra = b""
            self.assertIsNone(store.member_modified_utc(CIK))
            info.extra = struct.pack("<HHBI", 0x5455, 5, 0, stamp)
            self.assertIsNone(store.member_modified_utc(CIK))
            info.extra = struct.pack("<HHBI", 0x5455, 6, 1, stamp)
            self.assertIsNone(store.member_modified_utc(CIK))

    def test_header_reconstructs_changed_code_without_borrowing_later_description(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = sector.header_dir(temp, CIK, ACC)
            folder.mkdir(parents=True)
            raw = (f"<SEC-HEADER>\n<ACCEPTANCE-DATETIME>20261112174500\n<ACCESSION-NUMBER>{ACC}\n"
                   f"<FILING-DATE>20261113\n<FILER>\n<CIK>{CIK}\n<ASSIGNED-SIC>3560\n"
                   "<STATE-OF-INCORPORATION>DE\n</FILER>\n</SEC-HEADER>").encode()
            (folder / (ACC+".hdr.sgml")).write_bytes(raw)
            index = ('<span class="companyName"><a href="?CIK=0000000100&amp;action=foo">filer</a></span>'
                     '<p class="identInfo">SIC: <b><a href="?SIC=3560&amp;t=1">3560</a></b> Industrial Machinery<br /></p>')
            (folder / (ACC+"-index.htm")).write_text(index)
            result = sector.industry_evidence(metadata(), CIK, CUTOFF, OfficialArchive("2026-12-02T11:00:00+00:00"), Path(temp))
            self.assertEqual((result["sic"], result["sic_description"]), ("3560", "Industrial Machinery"))
            self.assertEqual(result["sector_source_date"], "2026-11-13")
            self.assertEqual(result["sector_source_sha256"], hashlib.sha256(raw).hexdigest())
            checked = sector.as_of_fields(dict(result, cik=CIK), CUTOFF)
            self.assertEqual(checked["sector_bucket"], "operating_non_biotech")
            (folder/(ACC+"-index.htm")).unlink()
            result = sector.header_evidence(metadata(), CIK, CUTOFF, Path(temp))
            self.assertEqual(result["sic_description"], "")
            self.assertIsNone(sector.header_evidence(metadata(), CIK, "2026-11-12", Path(temp)))

    def test_external_csv_provenance_cannot_import_later_sector_or_cashflow(self):
        row = dict(sector.industry_evidence(metadata(), CIK, CUTOFF, OfficialArchive()), cik=CIK)
        for change in [{"sector_source": "file:///tmp/frame"}, {"sector_source_sha256": "abc"},
                       {"sector_source_timestamp":"2026-12-02T05:01:00+00:00"},
                       {"sector_source_timestamp": "2026-12-01T12:00:00"},
                       {"sector_source_member": "CIK0000000111.json"},
                       {"sector_source_date": "2026-12-02"}, {"sector_source_method": "assumed"}]:
            self.assertEqual(sector.as_of_fields(dict(row, **change), CUTOFF)["sector_bucket"], "unknown_sector")
        sector.apply_runway(row, {"annualized_fcf_usd":"12", "period_end":"2026-09-30",
                                  "cashflow_filed":"2026-11-13", "accession":ACC}, CIK)
        self.assertEqual(sector.as_of_fields(row, CUTOFF)["sector_bucket"], "operating_non_biotech")
        late = sector.as_of_fields(dict(row, sector_fcf_filed="2026-12-02"), CUTOFF)
        self.assertEqual((late["sector_bucket"], late["sector_annualized_fcf_usd"]), ("biotech_pharma", ""))

    def test_research_and_trap_rows_propagate_identical_sector(self):
        fields = sector.industry_evidence(metadata(), CIK, CUTOFF, OfficialArchive())
        sector.apply_runway(fields, {}, CIK)
        row = dict(cik=CIK, symbol="T", size_band="micro", eligibility="in_scope", market={"market_cap":"55"},
                   routes={"ncav":{"status":"hit"}}, disclosure_search={}, **fields)
        candidate = smallcap.research_candidates([row])[0]
        out = trap_filter.evaluate_candidate(candidate, None, None, CUTOFF)
        for key in sector.SECTOR_FIELDS:
            self.assertEqual(candidate[key], out[key], key)

    def test_warmup_does_not_fetch_for_contemporaneous_issuer(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(sync_sec_bulk, "request") as request:
            result = sector.prepare_headers([{"cik":CIK}], CUTOFF, OfficialArchive(), Path(temp), None)
            self.assertEqual(result["dated_zip_member"], 1)
            request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
