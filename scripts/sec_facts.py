#!/usr/bin/env python3
"""Extract and archive point-in-time SEC filing facts."""
import argparse
import hashlib
import json
from html.parser import HTMLParser
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

API = "https://data.sec.gov"
FORMS = {base + suffix for base in ("10-K", "10-Q", "10-KT", "10-QT") for suffix in ("", "/A")}
ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
TAGS = (
    "Assets", "AssetsCurrent", "Liabilities", "LiabilitiesCurrent",
    "CashAndCashEquivalentsAtCarryingValue", "RestrictedCashAndCashEquivalentsCurrent",
    "ShortTermInvestments", "MarketableSecuritiesCurrent", "AccountsReceivableNetCurrent",
    "InventoryNet",
)
LIMIT = 128 * 1024 * 1024


def iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("expected a YYYY-MM-DD date")
    return date.fromisoformat(value).isoformat()


def cik_number(value):
    if not re.fullmatch(r"[0-9]{1,10}", str(value)) or int(value) == 0:
        raise ValueError("expected a nonzero 1-to-10 digit CIK")
    return str(value).zfill(10)


def is_shard(cik, name):
    return bool(re.fullmatch(rf"CIK{cik}-submissions-[0-9]+\.json", name))


def contact(value):
    if not value or not re.fullmatch(r"[^\r\n]+\s+[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise ValueError("SEC user agent requires a name and contact email")
    return value


def filing_base(cik, accession):
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"


def filing_index(cik, accession):
    return filing_base(cik, accession) + accession + "-index.htm"


def reject_nonfinite(value):
    raise ValueError("non-finite number in source JSON: " + value)


class Sources:
    # Also space requests between issuers when a batch runner invokes run() serially.
    last_request = 0.0

    def __init__(self, user_agent, archive_dir=None):
        self.user_agent = user_agent
        self.archive_dir = archive_dir
        self.records = []

    def read(self, url, path=None):
        if path is None:
            contact(self.user_agent)
            time.sleep(max(0, 1 - (time.monotonic() - Sources.last_request)))
            Sources.last_request = time.monotonic()
            stream = urlopen(Request(url, headers={"User-Agent": self.user_agent, "Accept": "application/json"}), timeout=45)
        else:
            stream = path.open("rb")
        with stream:
            raw = stream.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("input exceeds 128 MiB per source")
        data = json.loads(raw, parse_float=Decimal, parse_constant=reject_nonfinite)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        digest = hashlib.sha256(raw).hexdigest()
        record = {"sec_url": url, "sha256": digest, "mode": "local" if path else "download"}
        if path:
            record["input_file"] = path.name
            if "_source_excerpt" in data:
                excerpt = data["_source_excerpt"]
                if not isinstance(excerpt, dict):
                    raise ValueError("invalid local excerpt metadata")
                original = excerpt.get("url")
                locator = excerpt.get("locator")
                if not isinstance(original, str) or not isinstance(locator, str) or not locator.strip():
                    raise ValueError("local excerpts require a source URL and locator")
                link = urlsplit(original)
                if link.scheme != "https" or not link.netloc:
                    raise ValueError("local excerpt source requires an HTTPS URL")
                record.update(mode="local_excerpt", original_url=original, locator=locator)
        if self.archive_dir:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            filename = digest + ".json"
            (self.archive_dir / filename).write_bytes(raw)
            record["archive_file"] = filename
        self.records.append(record)
        return data


def filing_rows(columns, cutoff, accession, period_end):
    fields = ("accessionNumber", "form", "filingDate", "reportDate")
    arrays = [columns[field] for field in fields]
    if not all(isinstance(values, list) for values in arrays) or len({len(values) for values in arrays}) != 1:
        raise ValueError("inconsistent submissions metadata columns")
    rows = []
    for acc, form, filed, end in zip(*arrays):
        if form not in FORMS or (accession and accession != acc):
            continue
        if not ACCESSION.fullmatch(acc):
            raise ValueError("invalid accession in SEC filing metadata")
        if iso_date(filed) > cutoff:
            continue
        if not end:
            raise ValueError("eligible filing lacks a report date; select a filing explicitly")
        if iso_date(end) > filed:
            raise ValueError("period end after filing date")
        if not period_end or period_end == end:
            rows.append((end, filed, acc, form))
    return rows


def select_filing(sources, cik, cutoff, accession, period_end, path, *, submissions=None):
    main = submissions if submissions is not None else sources.read(f"{API}/submissions/CIK{cik}.json", path)
    if cik_number(main["cik"]) != cik:
        raise ValueError("submissions CIK does not match --cik")
    filings = main["filings"]
    rows = filing_rows(filings["recent"], cutoff, accession, period_end)
    archives = sorted(filings.get("files", []), key=lambda item: item["filingTo"], reverse=True)
    for item in archives:
        if accession and rows:
            break
        floor = max([period_end or "0001-01-01"] + [row[0] for row in rows])
        if iso_date(item["filingFrom"]) > cutoff or iso_date(item["filingTo"]) < floor:
            continue
        name = item["name"]
        if not is_shard(cik, name):
            raise ValueError("invalid historical submissions filename")
        archive = sources.read(f"{API}/submissions/{name}", path.with_name(name) if path else None)
        rows.extend(filing_rows(archive, cutoff, accession, period_end))
    if not rows:
        raise ValueError("no matching US periodic filing available by cutoff")
    latest = max(row[:2] for row in rows)
    matches = {row for row in rows if row[:2] == latest}
    if len(matches) != 1:
        raise ValueError("multiple filings for that period and filing date; specify --accession")
    return matches.pop()


def manual_filing(us_gaap, cutoff, accession, period_end):
    if not accession or not period_end:
        raise ValueError("offline use requires --submissions-input or both --accession and --period-end from the filing")
    contexts = set()
    for tag in us_gaap.values():
        for observations in tag["units"].values():
            for obs in observations:
                if obs.get("accn") == accession and obs.get("form") in FORMS:
                    contexts.add((iso_date(obs["filed"]), obs["form"]))
    if len(contexts) != 1:
        raise ValueError("explicit accession lacks a unique supported form and filing date")
    filed, form = contexts.pop()
    if filed > cutoff or period_end > filed:
        raise ValueError("filing or supplied period end outside cutoff")
    return period_end, filed, accession, form


def same_filing(obs, filing):
    return (obs.get("end"), obs.get("filed"), obs.get("accn"), obs.get("form")) == filing


def instant_values(rows, filing):
    """Preserve conflicting values so callers can quarantine the tag."""
    return {Decimal(str(row["val"])) for row in rows
            if row.get("start") is None and same_filing(row, filing) and row.get("val") is not None}


def extract(gaap, filing):
    result = []
    for tag in TAGS:
        for unit, rows in gaap.get(tag, {}).get("units", {}).items():
            if not re.fullmatch(r"[A-Z]{3}", unit):
                continue
            if any(same_filing(row, filing) and row.get("start") is None and
                   type(row.get("val")) not in (int, Decimal) for row in rows):
                raise ValueError("invalid monetary value for " + tag)
            values = instant_values(rows, filing)
            if any(not value.is_finite() for value in values):
                raise ValueError("invalid monetary value for " + tag)
            if values:
                result.append(dict(taxonomy="us-gaap", tag=tag, unit=unit,
                                   values=[format(v, "f") for v in sorted(values)], conflicting_values=len(values)>1))
    return result


def run(args, *, sources=None, submissions=None, facts=None):
    cik = cik_number(args.cik)
    cutoff = iso_date(args.as_of)
    end = iso_date(args.period_end) if args.period_end else None
    if args.accession and not ACCESSION.fullmatch(args.accession):
        raise ValueError("invalid --accession, expected ##########-##-######")
    if args.submissions_input and not args.input:
        raise ValueError("local submissions require local facts")
    if args.output and args.output.resolve() in {p.resolve() for p in (args.input, args.submissions_input) if p}:
        raise ValueError("output would replace an input")
    sources = sources or Sources(args.user_agent, args.archive_dir)
    if facts is None:
        facts = sources.read(f"{API}/api/xbrl/companyfacts/CIK{cik}.json", args.input)
    if cik_number(facts["cik"]) != cik:
        raise ValueError("Company Facts CIK does not match --cik")
    us_gaap = facts["facts"].get("us-gaap", {})
    manual = bool(args.input and not args.submissions_input)
    if manual:
        filing = manual_filing(us_gaap, cutoff, args.accession, end)
    else:
        filing = select_filing(sources, cik, cutoff, args.accession, end, args.submissions_input, submissions=submissions)
    end, filed, acc, form = filing
    index = filing_index(cik, acc)
    rows = extract(us_gaap, filing)
    present = {r["tag"] for r in rows}
    return {
        "schema": "sec_companyfacts_candidates_v1",
        "status": "unverified_candidates" if rows else "no_matching_facts",
        "cik": cik, "entity_label_from_snapshot": facts.get("entityName"),
        "as_of_filed_through_eod": cutoff,
        "processed_at_utc": datetime.now(timezone.utc).isoformat(),
        "filing": {"accession": acc, "period_end": end, "filed": filed, "form": form,
                   "index_url": index, "period_end_source": "user_supplied" if manual else "sec_submissions"},
        "facts": rows, "missing_tags": [tag for tag in TAGS if tag not in present],
        "sources": sources.records,
        "review": ["Verify scope, amounts, restrictions and overlap against the selected filing. Missing tags are unknown."],
    }


BLOCKS = {"p", "div", "tr", "h1", "h2", "h3", "h4", "li", "section", "br"}
HIDDEN = {"script", "style", "ix:hidden", "ix:header", "head"}


class FilingText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in HIDDEN:
            self.hidden += 1
        if not self.hidden and tag in BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        if not self.hidden and tag in BLOCKS:
            self.parts.append("\n")
        if not self.hidden and tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def filing_text(raw):
    text = raw.decode("utf-8-sig", errors="replace")
    if re.search(r"<(?:html|body|div|p|table)\b", text, re.I):
        parser = FilingText()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    return [re.sub(r"[\s\u200b]+", " ", part).strip() for part in text.splitlines() if part.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cik", required=True)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--accession")
    parser.add_argument("--period-end")
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    for option in ("input", "submissions-input", "archive-dir", "output"):
        parser.add_argument("--" + option, type=Path)
    args = parser.parse_args()
    try:
        payload = json.dumps(run(args), ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(payload, encoding="utf-8")
        else:
            sys.stdout.write(payload)
    except (ValueError, OSError, KeyError, TypeError, URLError) as exc:
        parser.exit(2, f"sec_facts: {exc}\n")


if __name__ == "__main__":
    main()
