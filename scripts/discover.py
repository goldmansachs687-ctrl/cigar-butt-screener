#!/usr/bin/env python3
"""Batch discovery of US common issuers with a preliminary NCAV surplus."""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
from collections import Counter
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse

import sec_facts


SCOPE = "us_domestic_operating_common"
CAP_BASIS = "all_common_classes_raw_close"
MARKET_FIELDS = ("market_cap", "currency", "price_date", "cap_basis", "cap_source")


def market_check(row, cutoff):
    if not all(row.get(k) for k in MARKET_FIELDS):
        return "missing_market_data", "Need the issuer-wide common market cap, currency, date, basis and source."
    if row["currency"] != "USD" or row["cap_basis"] != CAP_BASIS or row["price_date"] != cutoff:
        return "market_basis_mismatch", "Require USD as-traded close, all common classes and the same session date."
    if not re.fullmatch(r"[0-9]{1,30}(?:\.[0-9]{1,12})?", row["market_cap"]) or Decimal(row["market_cap"]) <= 0:
        return "invalid_market_cap", "Expected a positive unscaled USD amount, without thousands separators."
    link = urlparse(row["cap_source"])
    if not ((link.scheme == "https" and link.netloc) or
            (link.scheme == "file" and link.path.startswith("/") and not link.netloc)):
        return "missing_market_data", "Provide an exact HTTPS record or local file URI for the market-cap evidence."
    return None


def evaluate(record, snapshot, max_age, threshold, cutoff):
    filing = snapshot["filing"]
    record.update(filing=filing, sec_sources=snapshot["sources"])
    facts = [f for f in snapshot["facts"] if f["taxonomy"] == "us-gaap" and f["unit"] == "USD"
             and f["tag"] in ("AssetsCurrent", "Liabilities")]
    record["facts"] = facts
    if (date.fromisoformat(cutoff) - date.fromisoformat(filing["period_end"])).days > max_age:
        return "stale_statement", "Selected period end exceeds configured age limit."
    values = {}
    for fact in facts:
        if fact["tag"] in values or fact["conflicting_values"] or len(fact["values"]) != 1:
            return "ambiguous_facts", "Reconcile conflicting values to the filed balance sheet."
        values[fact["tag"]] = Decimal(fact["values"][0])
    if len(values) != 2 or min(values.values()) < 0:
        return "incomplete_facts", "Need unique nonnegative USD current assets and total liabilities."
    surplus = values["AssetsCurrent"] - values["Liabilities"]
    record["surplus_before_prior_claims_usd"] = format(surplus, "f")
    if surplus <= 0:
        return "no_positive_surplus", "Current assets less total liabilities is zero or negative."
    market_error = market_check(record["market"], cutoff)
    if market_error:
        return market_error
    cap = Decimal(record["market"]["market_cap"])
    ratio = Fraction(cap) / Fraction(surplus)
    record["market_cap_to_surplus"] = format(cap / surplus, ".8f")
    if ratio <= threshold:
        return "preliminary_hit", "Compare consolidated scope, preferred and minority claims, and subsequent events."
    return "above_threshold", "Issuer market cap exceeds the configured share of the preliminary surplus."


def read_universe(path):
    raw = path.read_bytes()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    if not reader.fieldnames or not {"cik", "symbol"}.issubset(reader.fieldnames) or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("CSV requires unique headers including cik and symbol")
    rows = [{k: (v or "").strip() if isinstance(v, str) else v for k, v in row.items()} for row in reader]
    if not rows:
        raise ValueError("CSV contains no issuers")
    return raw, rows


def load_snapshot(args, cik, cutoff, **loaded):
    name = f"CIK{cik}.json"
    cache = args.snapshots
    return sec_facts.run(argparse.Namespace(
        cik=cik, as_of=cutoff, accession=None, period_end=None,
        input=cache / "companyfacts" / name if cache else None,
        submissions_input=cache / "submissions" / name if cache else None,
        user_agent=args.user_agent, archive_dir=args.archive_dir, output=None), **loaded)


def run(args):
    cutoff = sec_facts.iso_date(args.as_of)
    threshold = Fraction(args.max_ratio)
    if threshold <= 0 or threshold > 1 or args.max_age_days < 0:
        raise ValueError("max-ratio must be in (0,1]; max-age-days must be nonnegative")
    raw, rows = read_universe(args.universe)
    counts = Counter(row["cik"].zfill(10) for row in rows if row.get("cik"))
    results = []
    defer_fetch = False
    for number, row in enumerate(rows, 2):
        record = {"csv_record": number, "symbol": row.get("symbol"), "cik": row.get("cik"),
                  "scope": row.get("scope"), "market": {k: row.get(k) for k in MARKET_FIELDS}}
        try:
            cik = sec_facts.cik_number(row["cik"])
            record["cik"] = cik
            if not row["symbol"] or None in row:
                raise ValueError("missing symbol or too many CSV fields")
            if counts[cik] > 1:
                outcome = "duplicate_issuer", "One row per issuer, including all economic common classes."
            elif row.get("scope") != SCOPE:
                outcome = "scope_unconfirmed_or_excluded", "Confirm domestic operating common equity and class aggregation."
            else:
                if defer_fetch:
                    outcome = "fetch_deferred", "SEC rate limit or access denial earlier in this run."
                else:
                    snapshot = load_snapshot(args, cik, cutoff)
                    outcome = evaluate(record, snapshot, args.max_age_days, threshold, cutoff)
        except HTTPError as exc:
            defer_fetch = exc.code in {403, 429}
            outcome = "source_error", str(exc)
        except (ValueError, ArithmeticError, TypeError, OSError, KeyError) as exc:
            outcome = "incomplete_or_invalid_input", str(exc)
        record["status"], record["reason"] = outcome
        results.append(record)
    return {"schema": "us_ncav_discovery_v1", "as_of_eod": cutoff, "currency": "USD",
            "max_ratio": str(threshold), "max_age_days": args.max_age_days, "issuer_rows": len(rows),
            "universe_file": args.universe.name, "universe_sha256": hashlib.sha256(raw).hexdigest(),
            "counts": dict(Counter(r["status"] for r in results)), "results": results}


def parser_for(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--universe", type=Path, required=True)
    parser.add_argument("--as-of", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--snapshots", type=Path)
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    parser.add_argument("--max-ratio", default="2/3")
    parser.add_argument("--max-age-days", type=int, default=180)
    parser.add_argument("--archive-dir", type=Path)
    parser.add_argument("--output", type=Path)
    return parser


def run_cli(parser, analysis):
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("output already exists; choose a new filename")
    try:
        if args.live:
            sec_facts.contact(args.user_agent)
        payload = json.dumps(analysis(args), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(payload)
        else:
            sys.stdout.write(payload)
    except (ValueError, OSError, csv.Error, ArithmeticError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    run_cli(parser_for(__doc__), run)
