import io
import json
import sys
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_sec_bulk as bulk


def make_zip(path, members):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, json.dumps(data).encode())


class Response(io.BytesIO):
    def __init__(self, body, status, headers):
        super().__init__(body)
        self.status = status
        self.headers = headers

    def getcode(self):
        return self.status


class BulkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "cache"
        self.facts = self.root / "f.zip"
        self.subs = self.root / "s.zip"
        self.primary = "CIK0000000001.json"
        self.old = "CIK0000000001-submissions-001.json"
        self.future = "CIK0000000001-submissions-002.json"
        fragments = [{"name": self.old, "filingFrom": "2021-01-01"},
                     {"name": self.future, "filingFrom": "2026-01-01"}]
        make_zip(self.facts, {self.primary: {"cik": 1, "facts": {"v": 42}}})
        make_zip(self.subs, {self.primary: {"cik": "0000000001", "filings": {"files": fragments}},
                             self.old: {"form": ["10-K"]}, self.future: {"form": ["10-Q"]}})

    def test_lazy_reads_selective_materialization_and_repair(self):
        manifest = bulk.import_zips(self.cache, self.facts, self.subs)
        self.assertEqual(manifest, bulk.sync(self.cache, None, offline=True))
        with bulk.BulkStore(self.cache) as store:
            self.assertEqual(list(store.ciks("submissions")), ["0000000001"])
            self.assertEqual(store.read(1, "companyfacts")["facts"]["v"], 42)
            self.assertEqual(store.read_submission_archive(1, self.old)["form"], ["10-K"])
            with self.assertRaises(ValueError):
                store.read_submission_archive(2, self.old)
            self.assertFalse(store.snapshot_dir.exists())
            result = store.materialize([1, 2, "01"], as_of="2024-11-15")
            self.assertEqual(result["issuer_count"], 2)
            self.assertEqual(len(result["missing"]), 2)
            self.assertEqual(result["written"], {"submissions": 2, "companyfacts": 1})
            self.assertFalse((store.snapshot_dir / "submissions" / self.future).exists())
            repeated = store.materialize([1], as_of="2024-11-15")
            self.assertEqual(repeated["reused"], result["written"])
            file = store.snapshot_dir / "companyfacts" / self.primary
            file.write_bytes(b"x" * file.stat().st_size)
            self.assertEqual(store.extract([1], kinds=["companyfacts"])["written"]["companyfacts"], 1)
            self.assertEqual(json.loads(file.read_bytes())["cik"], 1)

    def test_generation_pins_present_and_rejects_mixing(self):
        original = bulk.import_zips(self.cache, self.facts, self.subs)
        target = self.root / "selected"
        with bulk.BulkStore(self.cache) as pinned:
            pinned.materialize([1], target)
            make_zip(self.facts, {self.primary: {"cik": 1, "facts": {"v": 101}}})
            updated = bulk.import_zips(self.cache, self.facts, self.subs)
            self.assertNotEqual(original["generation"], updated["generation"])
            self.assertEqual(pinned.get_facts(1)["facts"]["v"], 42)
            with bulk.BulkStore(self.cache) as current:
                with self.assertRaisesRegex(ValueError, "another SEC generation"):
                    current.materialize([1], target)
                self.assertEqual(current.get_facts(1)["facts"]["v"], 101)
        with self.assertRaisesRegex(ValueError, "invalid companyfacts"):
            bulk.import_zips(self.cache, self.subs, self.facts)
        self.assertEqual(bulk.read_manifest(self.cache)["generation"], updated["generation"])

    def test_range_resume_and_response_validation(self):
        part = self.root / "partial"
        part.write_bytes(b"ab")
        meta = {"size": 6, "etag": '"test"', "url": bulk.URLS["companyfacts"]}
        response = Response(b"cdef", 206, {"ETag": '"test"', "Content-Range": "bytes 2-5/6"})
        with patch.object(bulk, "request", return_value=response) as req:
            bulk.download_once(meta, "contact", part)
            self.assertEqual(req.call_args.kwargs["headers"]["Range"], "bytes=2-")
        self.assertEqual(part.read_bytes(), b"abcdef")
        part.write_bytes(b"ab")
        invalid = Response(b"wxyz", 206, {"ETag": '"other"', "Content-Range": "bytes 2-5/6"})
        with patch.object(bulk, "request", return_value=invalid), self.assertRaisesRegex(ValueError, "changed"):
            bulk.download_once(meta, "contact", part)
        self.assertEqual(part.read_bytes(), b"ab")
        full = Response(b"ABCDEF", 200, {"ETag": '"test"', "Content-Length": "6"})
        with patch.object(bulk, "request", return_value=full):
            bulk.download_once(meta, "contact", part)
        self.assertEqual(part.read_bytes(), b"ABCDEF")

    def test_archived_generation_reopens_offline_after_current_changes(self):
        first = bulk.import_zips(self.cache, self.facts, self.subs)["generation"]
        make_zip(self.facts, {self.primary: {"cik": 1, "facts": {"v": 87}}})
        second = bulk.import_zips(self.cache, self.facts, self.subs)["generation"]
        self.assertNotEqual(first, second)
        with patch.object(bulk, "request", side_effect=AssertionError("unexpected network access")):
            with bulk.BulkStore(self.cache, generation=first) as reopened:
                self.assertEqual(reopened.get_facts(1)["facts"]["v"], 42)
            output = io.StringIO()
            with patch.object(sys, "argv", ["sync_sec_bulk", "--cache", str(self.cache), "--bulk-generation",
                                            first, "--cik", "1"]), redirect_stdout(output):
                bulk.main()
            result = json.loads(output.getvalue())
            self.assertEqual(result["manifest"]["generation"], first)
            self.assertEqual(result["materialization"]["generation"], first)
            self.assertEqual(bulk.read_manifest(self.cache)["generation"], second)
            for invalid in ("../current.json", "/tmp/test", first + "/../" + second, ""):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "generation ID"):
                    bulk.BulkStore(self.cache, generation=invalid)
            (self.cache / "generations" / first / "manifest.json").write_bytes((self.cache / "current.json").read_bytes())
            with self.assertRaisesRegex(ValueError, "invalid SEC bulk cache manifest"):
                bulk.sync(self.cache, None, generation=first)

    def test_shared_store_constructs_each_index_only_once(self):
        bulk.import_zips(self.cache, self.facts, self.subs)
        original = zipfile.ZipFile
        with bulk.BulkStore(self.cache) as store, patch.object(bulk.zipfile, "ZipFile", wraps=original) as opened:
            with ThreadPoolExecutor(max_workers=6) as workers:
                values = list(workers.map(lambda i: store.read(1, bulk.KINDS[i % 2])["cik"], range(60)))
            self.assertTrue(all(int(value) == 1 for value in values))
            self.assertEqual(opened.call_count, 2)

    def test_official_style_empty_member_is_not_used_as_archive_probe(self):
        make_zip(self.facts, {"CIK0000000022.json": {}, self.primary: {"cik": 1, "facts": {}}})
        result = bulk.verify_zip(self.facts, "companyfacts")
        self.assertEqual(result["issuer_members"], 2)
        self.assertEqual(result["crc_sample"], self.primary)

    def test_online_refresh_uses_one_download_per_immutable_version(self):
        files = {"companyfacts": self.facts, "submissions": self.subs}
        def head(kind, agent):
            return {"url": bulk.URLS[kind], "size": files[kind].stat().st_size, "etag": '"abcdef"',
                    "last_modified": "2026-12-02T05:00:00+00:00", "path": "archives/" + kind + "-abcdef.zip"}
        def transfer(meta, agent, partial):
            kind = next(k for k in bulk.KINDS if bulk.URLS[k] == meta["url"])
            partial.write_bytes(files[kind].read_bytes())
        with patch.object(bulk, "metadata", side_effect=head), patch.object(bulk, "download_once", side_effect=transfer) as get:
            first = bulk.sync(self.cache, "Research test@example.org")
            second = bulk.sync(self.cache, "Research test@example.org")
            self.assertEqual(first["generation"], second["generation"])
            self.assertEqual(get.call_count, 2)
            (self.cache / second["archives"]["submissions"]["path"]).unlink()
            bulk.sync(self.cache, "Research test@example.org")
            self.assertEqual(get.call_count, 3)


if __name__ == "__main__":
    unittest.main()
