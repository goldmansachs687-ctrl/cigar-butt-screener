#!/usr/bin/env python3
"""Cache a pair of SEC nightly ZIPs, read one CIK, or materialize selected issuers."""
import argparse
import csv
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import sec_facts


ROOT = "https://www.sec.gov/Archives/edgar/daily-index/"
URLS = {"companyfacts": ROOT + "xbrl/companyfacts.zip",
        "submissions": ROOT + "bulkdata/submissions.zip"}
KINDS = tuple(URLS)
BLOCK = 1024 * 1024
PRIMARY = re.compile(r"CIK[0-9]{10}\.json")
GENERATION = re.compile(r"[0-9a-f]{32}")


class SECOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in {"www.sec.gov", "data.sec.gov"}:
            raise ValueError("SEC bulk download redirected outside the SEC hosts")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url, agent, *, method="GET", headers=None):
    values = {"User-Agent": agent, "Accept-Encoding": "identity", **(headers or {})}
    return build_opener(SECOnly()).open(Request(url, headers=values, method=method), timeout=75)


def utcnow():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def cache_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def atomic_output(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="." + path.name + ".", delete=False) as f:
        tmp = Path(f.name)
        try:
            yield f
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def atomic_json(path, obj):
    with atomic_output(path) as f:
        f.write((json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(BLOCK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def metadata(kind, user_agent):
    with request(URLS[kind], user_agent, method="HEAD") as response:
        headers = response.headers
        size = int(headers.get("Content-Length", 0))
        etag = headers.get("ETag", "")
        modified = headers.get("Last-Modified", "")
    if size <= 0 or not etag or not modified:
        raise ValueError(f"{kind}: stable ETag, Last-Modified and Content-Length required")
    stamp = parsedate_to_datetime(modified).astimezone(timezone.utc).isoformat()
    token = etag.strip('"')
    if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", token):
        token = hashlib.sha256(etag.encode()).hexdigest()
    return {"url": URLS[kind], "size": size, "etag": etag, "last_modified": stamp,
            "path": "archives/" + kind + "-" + token + ".zip"}


def download_once(meta, agent, partial):
    size = meta["size"]
    offset = partial.stat().st_size if partial.exists() else 0
    if offset > size:
        raise ValueError("partial ZIP exceeds declared source size")
    if offset == size:
        return
    headers = {"If-Match": meta["etag"]}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    with request(meta["url"], agent, headers=headers) as response:
        if response.headers.get("ETag") != meta["etag"]:
            raise ValueError("SEC ZIP changed during download; rerun for the new pair")
        status = response.getcode()
        if status == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
            if (not match or int(match[1]) != offset or int(match[3]) != size
                    or not offset <= int(match[2]) < size):
                raise ValueError("SEC returned an inconsistent byte range")
            end = int(match[2]) + 1
        elif status == 200:
            # Some servers ignore Range. Restart from byte zero instead of appending duplicates.
            if int(response.headers.get("Content-Length", size)) != size:
                raise ValueError("SEC full response size differs from HEAD")
            offset, end = 0, size
        else:
            raise ValueError(f"unexpected download status {status}")
        remaining = end - offset
        with partial.open("ab" if offset else "wb") as f:
            while remaining:
                chunk = response.read(min(BLOCK, remaining))
                if not chunk:
                    raise EOFError("incomplete SEC ZIP response")
                f.write(chunk)
                remaining -= len(chunk)


def verify_zip(path, kind):
    with zipfile.ZipFile(path) as archive:
        members = [name for name in archive.namelist() if PRIMARY.fullmatch(name)]
        payload = "facts" if kind == "companyfacts" else "filings"
        for name in dict.fromkeys(["CIK0000320193.json", *members[:12]]):
            if name in archive.NameToInfo:
                with archive.open(name) as stream:
                    data = json.load(stream)
                if isinstance(data, dict) and isinstance(data.get(payload), dict) and str(data.get("cik","")).zfill(10)==name[3:-5]:
                    return dict(sha256=file_hash(path), issuer_members=len(members), crc_sample=name)
    raise ValueError(f"invalid {kind} ZIP: no consistent SEC issuer in sample")


def ensure_archive(cache, meta, agent, previous, *, retry_corrupt=True):
    path = cache / meta["path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size == meta["size"]:
        same = previous and previous.get("etag") == meta["etag"] and previous.get("path") == meta["path"]
        if same and path.stat().st_mtime_ns == previous.get("mtime_ns"):
            return dict(previous)
        try:
            integrity = verify_zip(path, path.name.split("-", 1)[0])
            if not same or integrity["sha256"] == previous["sha256"]:
                return dict(meta, mtime_ns=path.stat().st_mtime_ns, **integrity)
        except (ValueError, KeyError, zipfile.BadZipFile):
            pass

    partial = Path(str(path) + ".part")
    if partial.exists() and partial.stat().st_size > meta["size"]:
        partial.unlink()
    failures = 0
    while not partial.exists() or partial.stat().st_size < meta["size"]:
        before = partial.stat().st_size if partial.exists() else 0
        try:
            download_once(meta, agent, partial)
        except (URLError, TimeoutError, ConnectionError, EOFError, http.client.IncompleteRead) as exc:
            if isinstance(exc, HTTPError) and exc.code not in {500, 502, 503, 504}:
                raise
            progressed = partial.exists() and partial.stat().st_size > before
            failures = 1 if progressed else failures + 1
            if failures >= 4:
                raise
            time.sleep(2 ** failures)
    if partial.stat().st_size != meta["size"]:
        raise ValueError(f"incomplete SEC ZIP: {partial}")
    try:
        integrity = verify_zip(partial, path.name.split("-", 1)[0])
    except zipfile.BadZipFile:
        # Preserve a complete but corrupt transport for diagnosis; retry from the origin once.
        damaged = partial.with_name(partial.name + ".rejected-" + str(time.time_ns()))
        os.replace(partial, damaged)
        if retry_corrupt:
            return ensure_archive(cache, meta, agent, previous, retry_corrupt=False)
        raise
    os.replace(partial, path)
    return dict(meta, mtime_ns=path.stat().st_mtime_ns, **integrity)


def generation_id(archives):
    identity = json.dumps([(archives[k]["path"], archives[k]["sha256"], archives[k]["last_modified"])
                           for k in KINDS]).encode()
    return hashlib.sha256(identity).hexdigest()[:32]


def read_manifest(cache, verify_files=True, *, generation=None):
    path = cache / "current.json"
    if generation is not None:
        if not isinstance(generation, str) or not GENERATION.fullmatch(generation):
            raise ValueError("invalid SEC bulk generation ID: expected 32 lowercase hexadecimal characters")
        path = cache / "generations" / generation / "manifest.json"
    if not path.resolve().is_relative_to(cache.resolve()):
        raise ValueError("SEC bulk manifest path escapes cache")
    item = json.loads(path.read_bytes())
    if (item.get("version") != 1 or item.get("generation") != generation_id(item["archives"])
            or (generation is not None and item["generation"] != generation)):
        raise ValueError("invalid SEC bulk cache manifest")
    for kind in KINDS:
        meta = item["archives"][kind]
        expected = re.fullmatch(rf"archives/{kind}-[A-Za-z0-9-]+\.zip", meta["path"])
        archive = cache / meta["path"]
        if not expected or not archive.resolve().is_relative_to(cache.resolve()):
            raise ValueError(f"invalid cached {kind} archive path")
        if verify_files:
            stat = archive.stat()
            if stat.st_size != meta["size"] or (stat.st_mtime_ns != meta.get("mtime_ns")
                                                 and file_hash(archive) != meta["sha256"]):
                raise ValueError(f"invalid cached {kind} archive size or checksum")
    return item


def publish(cache, archives):
    key = generation_id(archives)
    manifest = {"version": 1, "generation": key, "verified_at": utcnow(), "archives": archives}
    archive_manifest = cache / "generations" / key / "manifest.json"
    if not archive_manifest.exists():
        atomic_json(archive_manifest, manifest)
    atomic_json(cache / "current.json", manifest)
    return manifest


def sync(cache_dir, user_agent, *, offline=False, generation=None):
    """Pin two complete official archives atomically. Existing versions need only two HEADs."""
    cache = Path(cache_dir)
    if offline or generation is not None:
        return read_manifest(cache, generation=generation)
    sec_facts.contact(user_agent)
    with cache_lock(cache / ".sync.lock"):
        previous = read_manifest(cache, verify_files=False)["archives"] if (cache / "current.json").is_file() else {}
        heads = {k: metadata(k, user_agent) for k in KINDS}
        archives = {k: ensure_archive(cache, heads[k], user_agent, previous.get(k)) for k in KINDS}
        return publish(cache, archives)


def import_zips(cache_dir, companyfacts, submissions):
    cache = Path(cache_dir)
    archives = {}
    with cache_lock(cache / ".sync.lock"):
        for kind, source in zip(KINDS, (companyfacts, submissions)):
            source = Path(source)
            integrity = verify_zip(source, kind)
            relative = "archives/" + kind + "-" + integrity["sha256"] + ".zip"
            target = cache / relative
            if not target.exists():
                with source.open("rb") as src, atomic_output(target) as dst:
                    shutil.copyfileobj(src, dst, BLOCK)
            if source.stat().st_size != target.stat().st_size or file_hash(target) != integrity["sha256"]:
                raise ValueError("local archive changed during import")
            archives[kind] = dict(integrity, path=relative, size=target.stat().st_size, mtime_ns=target.stat().st_mtime_ns,
                                  url=None, last_modified=None, etag=None, source="local_file")
        return publish(cache, archives)


class BulkStore:
    """A pinned generation. Reads one issuer at a time and keeps the ZIP directories open."""

    def __init__(self, cache_dir, generation=None):
        self.cache = Path(cache_dir).resolve()
        self.manifest = read_manifest(self.cache, generation=generation)
        self.generation = self.manifest["generation"]
        self.snapshot_dir = self.cache / "generations" / self.generation / "snapshots"
        self._archives = {}
        self._index_lock = threading.Lock()
        self._read_locks = {kind: threading.Lock() for kind in KINDS}

    def __enter__(self):
        return self

    def close(self):
        for archive in self._archives.values():
            archive.close()
        self._archives.clear()

    def __exit__(self, *exc):
        self.close()

    def _zip(self, kind):
        if kind not in KINDS:
            raise ValueError("kind must be companyfacts or submissions")
        with self._index_lock:
            if kind not in self._archives:
                self._archives[kind] = zipfile.ZipFile(self.cache / self.manifest["archives"][kind]["path"])
            return self._archives[kind]

    def ciks(self, kind="companyfacts"):
        return (entry.filename[3:-5] for entry in self._zip(kind).infolist() if PRIMARY.fullmatch(entry.filename))

    def _entry(self, kind, name):
        archive = self._zip(kind)
        info = archive.getinfo(name)
        if info.file_size > sec_facts.LIMIT:
            raise ValueError(f"SEC member exceeds per-file size limit: {name}")
        return archive, info

    def _read_json(self, kind, name):
        archive, info = self._entry(kind, name)
        # Python 3.9 needs a lock for concurrent reads of one ZIP.
        with self._read_locks[kind]:
            raw = archive.read(info)
        return json.loads(raw, parse_float=Decimal, parse_constant=sec_facts.reject_nonfinite)

    def read(self, cik, kind):
        cik = sec_facts.cik_number(cik)
        item = self._read_json(kind, f"CIK{cik}.json")
        if sec_facts.cik_number(item["cik"]) != cik:
            raise ValueError("SEC member CIK does not match requested CIK")
        return item

    def get_facts(self, cik):
        return self.read(cik, "companyfacts")

    def get_submissions(self, cik):
        return self.read(cik, "submissions")

    def member_modified_utc(self, cik, kind="submissions"):
        """Verified SEC ZIP member's Unix modification timestamp, independent of extraction time."""
        archive = self.manifest["archives"][kind]
        if archive.get("url") != URLS[kind] or not re.fullmatch(r"[0-9a-f]{64}", archive.get("sha256") or ""):
            return None
        _, info = self._entry(kind, f"CIK{sec_facts.cik_number(cik)}.json")
        extra = info.extra
        while len(extra) >= 4:
            field, length = struct.unpack_from("<HH", extra)
            if len(extra) < length + 4:
                return None
            data, extra = extra[4:4+length], extra[4+length:]
            if field == 0x5455 and len(data) >= 5 and data[0] & 1:
                seconds = struct.unpack_from("<I", data, 1)[0]
                if seconds > 0:
                    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
        return None

    def read_submission_archive(self, cik, name):
        cik = sec_facts.cik_number(cik)
        if not sec_facts.is_shard(cik, name):
            raise ValueError("submission shard does not belong to requested CIK")
        return self._read_json("submissions", name)

    def _write_member(self, kind, name, root):
        archive, info = self._entry(kind, name)
        path = root / kind / name
        if path.is_file() and path.stat().st_size == info.file_size:
            checksum = 0
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(BLOCK), b""):
                    checksum = zlib.crc32(chunk, checksum)
            if checksum == info.CRC:
                return "reused"
        with atomic_output(path) as dst:
            with self._read_locks[kind], archive.open(info) as src:
                shutil.copyfileobj(src, dst, BLOCK)
        return "written"

    def materialize(self, ciks, snapshots_dir=None, as_of=None, *, kinds=KINDS):
        root = Path(snapshots_dir or self.snapshot_dir).resolve()
        cutoff = sec_facts.iso_date(as_of) if as_of else None
        if isinstance(kinds, str):
            kinds = (kinds,)
        if set(kinds) - set(KINDS):
            raise ValueError("invalid SEC archive kind")
        ciks = list(dict.fromkeys(sec_facts.cik_number(cik) for cik in ciks))
        result = {"generation": self.generation, "snapshots_dir": str(root), "issuer_count": len(ciks),
                  "written": dict.fromkeys(kinds, 0), "reused": dict.fromkeys(kinds, 0),
                  "missing": [], "errors": []}
        with cache_lock(root / ".materialize.lock"):
            marker = root / ".sec-bulk-generation.json"
            if marker.exists():
                if json.loads(marker.read_bytes()).get("generation") != self.generation:
                    raise ValueError("snapshot directory belongs to another SEC generation; choose a new directory")
            else:
                if any((root / k).exists() and any((root / k).iterdir()) for k in KINDS):
                    raise ValueError("cannot mix managed SEC data with an unversioned snapshot directory")
                atomic_json(marker, {"generation": self.generation})
            for cik in ciks:
                for kind in kinds:
                    name = f"CIK{cik}.json"
                    try:
                        result[self._write_member(kind, name, root)][kind] += 1
                        if kind != "submissions":
                            continue
                        for shard in self.get_submissions(cik)["filings"].get("files", []):
                            name = shard["name"]
                            if not sec_facts.is_shard(cik, name):
                                raise ValueError("malformed submissions shard")
                            if not cutoff or sec_facts.iso_date(shard["filingFrom"]) <= cutoff:
                                result[self._write_member(kind, name, root)][kind] += 1
                    except (KeyError, zipfile.BadZipFile, ValueError) as exc:
                        label = "missing" if isinstance(exc, KeyError) else "errors"
                        result[label].append(dict(cik=cik, kind=kind, member=name, reason=str(exc)))
        return result

    def extract(self, ciks, kinds=KINDS):
        return self.materialize(ciks, kinds=kinds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path("scans/_sec_bulk"))
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--bulk-generation")
    parser.add_argument("--sync-only", action="store_true")
    parser.add_argument("--cik", nargs="+", action="extend", default=[])
    for name in ("companyfacts-zip", "submissions-zip", "universe", "snapshots"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--as-of")
    args = parser.parse_args()
    if bool(args.companyfacts_zip) != bool(args.submissions_zip):
        parser.error("provide both local ZIPs together")
    if args.bulk_generation is not None and args.companyfacts_zip:
        parser.error("--bulk-generation cannot be used with a ZIP import")
    if args.sync_only and (args.cik or args.universe or args.snapshots):
        parser.error("--sync-only cannot also select issuers or a target snapshot directory")
    try:
        if args.companyfacts_zip:
            manifest = import_zips(args.cache, args.companyfacts_zip, args.submissions_zip)
        else:
            manifest = sync(args.cache, args.user_agent, offline=args.offline, generation=args.bulk_generation)
        result = {"manifest": manifest}
        ciks = list(args.cik)
        if args.universe:
            with args.universe.open(encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f, strict=True)
                if "cik" not in (reader.fieldnames or []):
                    raise ValueError("universe CSV requires a cik column")
                ciks.extend(row["cik"].strip() for row in reader if (row.get("cik") or "").strip())
        if ciks:
            with BulkStore(args.cache, generation=manifest["generation"]) as store:
                result["materialization"] = store.materialize(ciks, args.snapshots, args.as_of)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, OSError, EOFError, csv.Error, zipfile.BadZipFile) as exc:
        parser.exit(2, f"sec-bulk: {exc}\n")


if __name__ == "__main__":
    main()
