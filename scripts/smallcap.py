#!/usr/bin/env python3
"""Screen a dated US common-stock universe for four independent small-cap research leads."""
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit

import discover
import sec_facts
import screen
import screener_pipeline as pipeline
import us_sessions


ROUTES = ("ncav", "net_cash", "listed_stakes", "corporate_events")
MARKET_EVIDENCE_FIELDS = ("shares", "shares_date", "shares_source", "as_traded_close", "estimate_note",
                          "cap_calculation_basis", "shares_filed", "avg_dollar_volume_20d", "volume_sessions",
                          "window_first_session", "window_last_session", "split_dates",
                          "split_factor_to_quote_units", "directory_created", "universe_provenance",
                          "as_traded_close_basis", "daily_bar_close", "regular_market_price", "regular_market_time_et")
EXCLUDED_SCOPES = {"excluded", "bank", "insurance", "fund", "investment_company", "spac",
                   "shell", "adr", "foreign_private_issuer", "preferred", "warrant", "test_issue"}


def eligibility(record, row, duplicates, cutoff, batch_date, limits):
    try:
        record["cik"] = sec_facts.cik_number(row.get("cik"))
    except ValueError:
        return "scope_unknown", "invalid_cik", "Provide a valid issuer CIK."
    code = None
    if not row.get("symbol") or None in row:
        code = "invalid_row"
    elif record["cik"] in duplicates:
        code = "duplicate_issuer"
    elif not record["universe_date"]:
        code = "missing_universe_date"
    elif record["universe_date"] != cutoff or batch_date not in (None, cutoff):
        code = "universe_date_mismatch"
    if code:
        return "scope_unknown", code, "Verify the dated issuer row."
    if record["scope"] in EXCLUDED_SCOPES:
        return "out_of_scope", "excluded_security_scope", "Excluded security type."
    if record["scope"] != discover.SCOPE:
        return "scope_unknown", "unconfirmed_security_scope", "Confirm domestic operating equity."
    try:
        market_gap = discover.market_check(record["market"], cutoff)
    except ValueError:
        market_gap = ("invalid_market_source_url", "Malformed cap source URL.")
    if market_gap:
        return "scope_unknown", *market_gap
    session = record["market_session"] = us_sessions.assess(cutoff)
    if session["status"] == "closed":
        return "scope_unknown", "non_session_date", "US cash-equity markets closed: " + session["reason"]
    if session["status"] == "outside_calendar_range":
        session["market_evidence"] = record["market"]["cap_source"]
    source = urlsplit(record["market"]["cap_source"])
    if source.scheme == "file" and not Path(unquote(source.path)).is_file():
        return "scope_unknown", "missing_market_source_file", "Local market-cap evidence file is unavailable."

    if row.get("shares_date"):
        try:
            shares_date = sec_facts.iso_date(row["shares_date"])
        except ValueError:
            return "scope_unknown", "invalid_share_date", "Invalid date for the share count supporting market cap."
        if shares_date > cutoff:
            return "scope_unknown", "future_share_count", "Shares postdate the cutoff."
    cap = Decimal(record["market"]["market_cap"])
    if row.get("cap_calculation_basis") == "single_common_class_shares_x_close":
        inputs = [row.get(key) or "" for key in ("shares", "as_traded_close")]
        if not all(re.fullmatch(r"[0-9]{1,30}(?:\.[0-9]{1,18})?", v) and Decimal(v) > 0 for v in inputs):
            return "scope_unknown", "incomplete_cap_calculation", "Single-class calculation requires positive shares and raw close."
        shares, close = map(Decimal, inputs)
        if Fraction(shares) * Fraction(close) != Fraction(cap):
            return "scope_unknown", "conflicting_market_cap", "Shares × raw close differs from market cap."
    nano, micro, maximum = limits
    if cap >= maximum:
        return "out_of_scope", "market_cap_at_or_above_limit", "Market cap meets or exceeds the ceiling."
    record["size_band"] = "nano" if cap < nano else "micro" if cap < micro else "small"
    return "in_scope", "eligible", "Dated operating issuer within cap limit."


def ncav_route(snapshot, record, cutoff, max_age, threshold, source_issue):
    detail = {"market": record["market"]}
    if source_issue:
        code, reason = source_issue
    else:
        code, reason = discover.evaluate(detail, snapshot, max_age, threshold, cutoff)
    if code == "preliminary_hit":
        status = "hit"
    elif code in {"no_positive_surplus", "above_threshold"}:
        status = "not_matched"
    else:
        status = "insufficient"
    detail.pop("market")
    return dict(status=status, level="preliminary_ncav", detail=code, reason=reason, **detail)


def summarize(records):
    membership = Counter(record["eligibility"] for record in records)
    selected = [record for record in records if record["eligibility"] == "in_scope"]
    bands = Counter(record["size_band"] for record in selected)
    coverage = {key: membership[key] for key in ("in_scope", "out_of_scope", "scope_unknown")}
    coverage.update(input_rows=len(records), size_bands={band: bands[band] for band in ("nano", "micro", "small")})
    summary = {}
    for route in ROUTES:
        statuses = Counter(record["routes"][route]["status"] for record in selected)
        if statuses.keys() - {"hit", "not_matched", "insufficient"}:
            raise ValueError(f"unrecognized status for route {route}")
        lead_count = sum(bool(record["disclosure_search"].get(route, {}).get("leads")) for record in selected)
        summary[route] = {"in_scope": len(selected), "evaluated": statuses["hit"] + statuses["not_matched"],
                          "hits": statuses["hit"], "not_matched": statuses["not_matched"],
                          "insufficient": statuses["insufficient"], "disclosure_lead_issuers": lead_count}
    return coverage, summary


def research_candidates(records):
    candidates = []
    for row in records:
        if row["eligibility"] != "in_scope":
            continue
        hits = [key for key, route in row["routes"].items() if route["status"] == "hit"]
        pending = [key for key, hints in row["disclosure_search"].items()
                   if hints["leads"] and row["routes"][key]["status"] == "insufficient"]
        if hits or pending:
            candidates.append({"symbol": row["symbol"], "cik": row["cik"], "size_band": row["size_band"],
                               "market_cap_usd": row["market"]["market_cap"], "hit_routes": hits,
                               "leads_to_check": pending, **{key: row.get(key, "") for key in pipeline.SECTOR_FIELDS}})
    return sorted(candidates, key=lambda row: not row["hit_routes"])


def dated_universe(args, cutoff):
    batch_date = sec_facts.iso_date(args.universe_date) if args.universe_date else None
    limits = tuple(Decimal(value) for value in (args.nano_cap, args.micro_cap, args.max_cap))
    if not all(value.is_finite() and value > 0 for value in limits) or limits[0] >= limits[1]:
        raise ValueError("market-cap ceilings must be finite and positive; nano-cap must be less than micro-cap")
    raw, rows = discover.read_universe(args.universe)
    counts = Counter(row["cik"].zfill(10) for row in rows if row.get("cik"))
    duplicates = {cik for cik, count in counts.items() if count > 1}
    results = []
    for number, row in enumerate(rows, 2):
        record = {"csv_record": number, "cik": row.get("cik"), "symbol": row.get("symbol"),
                  "scope": row.get("scope"), "universe_date": row.get("universe_date") or batch_date,
                  "size_band": None, "market": {key: row.get(key) for key in discover.MARKET_FIELDS}}
        record["market"].update({key: row[key] for key in MARKET_EVIDENCE_FIELDS if row.get(key)})
        record.update(pipeline.as_of_fields(row, cutoff))
        state, code, reason = eligibility(record, row, duplicates, cutoff, batch_date, limits)
        if state == "in_scope" and pipeline.excluded_financial(
                record["sic"], record["sic_description"], row.get("issuer_name") or ""):
            state, code, reason = "out_of_scope", "financial_or_insurance", "Financial or insurance issuer."
        record.update(eligibility=state, eligibility_reason=code, reason=reason)
        results.append(record)
    return raw, batch_date, limits, results


def run(args):
    cutoff = sec_facts.iso_date(args.as_of)
    threshold = Fraction(args.max_ratio)
    if not 0 < threshold <= 1 or args.max_age_days < 0:
        raise ValueError("max-ratio must be in (0,1]; max-age-days must be nonnegative")
    raw, batch_date, limits, results = dated_universe(args, cutoff)
    evidence = load_evidence(args.evidence, cutoff)
    filings = load_filings(args.filings, cutoff)
    denied = False
    for record in results:
        snapshot, issue = None, None
        cik = record["cik"]
        if record["eligibility"] == "in_scope":
            if denied:
                issue = "fetch_deferred", "Earlier SEC denial or rate limit."
            else:
                try:
                    snapshot = reconcile_issuer(record, args, cutoff)
                except HTTPError as exc:
                    denied = exc.code in {403, 429}
                    issue = "source_error", str(exc)
                except (ValueError, ArithmeticError, TypeError, OSError, KeyError) as exc:
                    issue = "incomplete_or_invalid_input", str(exc)
        if record["eligibility"] != "in_scope":
            status = "not_in_scope" if record["eligibility"] == "out_of_scope" else "scope_unknown"
            record["routes"] = {k: dict(status=status, reason=record["eligibility_reason"]) for k in ROUTES}
            continue
        cap = Decimal(record["market"]["market_cap"])
        record["routes"] = {"ncav": ncav_route(snapshot, record, cutoff, args.max_age_days, threshold, issue)}
        record["routes"].update(evaluate_routes(
            evidence, record["cik"], cutoff, cap, snapshot=snapshot, max_age_days=args.max_age_days, currency="USD"))
        record["disclosure_search"] = find_leads(
            filings, record["cik"], cutoff, args.snapshots, snapshot=snapshot, market_cap=cap,
            max_age_days=args.max_age_days)
    coverage, summary = summarize(results)
    return {"schema": "us_smallcap_discovery_v1", "as_of_eod": cutoff, "universe_date": batch_date,
            "universe_file": args.universe.name, "universe_sha256": hashlib.sha256(raw).hexdigest(),
            "currency": "USD", "cap_upper_bounds_exclusive": dict(zip(("nano", "micro", "universe"), map(str, limits))),
            "ncav_max_ratio": str(threshold), "max_age_days": args.max_age_days,
            "coverage": coverage, "route_summary": summary, "candidates": research_candidates(results),
            "results": results}


def reconcile_issuer(record, args, cutoff):
    cik = record["cik"]
    name = f"CIK{cik}.json"
    root = args.snapshots
    sources = sec_facts.Sources(args.user_agent, args.archive_dir)
    sub = sources.read(f"{sec_facts.API}/submissions/{name}", root / "submissions" / name if root else None)
    if sec_facts.cik_number(sub.get("cik")) != cik:
        raise ValueError("submissions CIK mismatch")
    if root and not record["sector_source"]:
        header = pipeline.header_evidence(sub, cik, cutoff, root)
        if header:
            record.update(pipeline.as_of_fields(dict(header, cik=cik), cutoff))
    scope = pipeline.regulated_fund_evidence(sub, cik, cutoff)
    if scope:
        record.update(eligibility="out_of_scope", eligibility_reason=scope["reason"],
                      reason="SEC investment company filing.", scope_evidence=scope)
        return None
    if pipeline.excluded_financial(record["sic"], record["sic_description"]):
        record.update(eligibility="out_of_scope", eligibility_reason="financial_or_insurance", reason="Excluded SIC.")
        return None
    facts = sources.read(f"{sec_facts.API}/api/xbrl/companyfacts/{name}", root / "companyfacts" / name if root else None)
    if sec_facts.cik_number(facts["cik"]) != cik:
        raise ValueError("Company Facts CIK mismatch")
    if pipeline.pharma_industry(record["sic"], record["sic_description"]):
        pipeline.apply_runway(record, pipeline.compute_cash_runway(facts, cutoff), cik)
    return discover.load_snapshot(args, cik, cutoff, sources=sources, submissions=sub, facts=facts)


DISCLOSURES = {"filing", "issuer_disclosure"}
CHECKS = DISCLOSURES | {"review"}
CASH_TAGS = {"reported_cash": "CashAndCashEquivalentsAtCarryingValue", "liabilities": "Liabilities"}
EVENT_TYPES = {"asset_sale", "liquidation", "liquidation_distribution"}
EVENT_STAGES = {"proposed", "approved", "signed", "completed", "withdrawn", "paid"}


def load_evidence(path, as_of):
    """Read one dated issuer bundle. Relative archives resolve beside that bundle."""
    if path is None:
        return {}
    path = Path(path)
    with path.open(encoding="utf-8-sig") as stream:
        doc = json.load(stream, parse_float=Decimal, object_pairs_hook=screen.unique_object,
                        parse_constant=sec_facts.reject_nonfinite)
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] != 1:
        raise ValueError("supplemental evidence requires version 1")
    if sec_facts.iso_date(doc.get("as_of")) != as_of:
        raise ValueError("evidence bundle as_of differs from the run")
    if not isinstance(doc.get("issuers"), list):
        raise ValueError("supplemental evidence requires an issuers list")
    index = {}
    for row in doc["issuers"]:
        cik = sec_facts.cik_number(screen.required(row, "cik"))
        if cik in index:
            raise ValueError("duplicate supplemental evidence CIK: " + cik)
        index[cik] = dict(row, _base=path.resolve().parent)
    return index


class Evidence:
    def __init__(self, issuer, as_of, age, currency):
        self.issuer = issuer
        self.as_of = as_of
        self.age = age
        self.currency = currency
        self.used = {}

    def source(self, sid, kinds, *, on=None, recent=False):
        if screen.nonblank(sid, "source id") != sid or sid.startswith("sec:"):
            raise ValueError("source IDs must be trimmed; sec: is reserved for imported SEC facts")
        item = screen.required(screen.required(self.issuer, "sources"), sid)
        if not isinstance(item, dict) or item.get("kind") not in kinds:
            raise ValueError(f"{sid}: expected a source of kind {', '.join(sorted(kinds))}")
        screen.nonblank(item.get("locator"), sid + " locator")
        observed = sec_facts.iso_date(item.get("observed"))
        available = sec_facts.iso_date(item.get("available"))
        if not observed <= available <= self.as_of or (on and observed != on):
            raise ValueError(f"{sid}: source dates do not support the requested date")
        if recent and (date.fromisoformat(self.as_of) - date.fromisoformat(observed)).days > self.age:
            raise ValueError(f"{sid}: stale evidence")
        link = urlsplit(screen.nonblank(item.get("url"), sid + " URL"))
        if link.scheme == "https" and link.hostname:
            pass
        elif link.scheme in {"file", "archive"} and not link.netloc:
            path = Path(unquote(link.path))
            if link.scheme == "archive":
                if path.is_absolute() or ".." in path.parts or not link.path:
                    raise ValueError(f"{sid}: invalid relative archive path")
                path = screen.required(self.issuer, "_base") / path
            elif not path.is_absolute():
                raise ValueError(f"{sid}: local file URI requires an absolute path")
            if not path.is_file():
                raise ValueError(f"{sid}: local source file missing")
            if link.scheme == "archive" or "sha256" in item:
                if hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256"):
                    raise ValueError(f"{sid}: local evidence digest mismatch")
        else:
            raise ValueError(f"{sid}: expected HTTPS or local evidence")
        self.used[sid] = {key: item[key] for key in ("kind", "url", "locator", "observed", "available",
                                                     "sha256", "share_class") if key in item}
        return item

    def value(self, obj, key, unit, kinds, *, share_class=None, **dates):
        item = screen.required(obj, key)
        if screen.required(item, "unit") != unit:
            raise ValueError(f"{key}: expected {unit}")
        source = self.source(screen.required(item, "src"), kinds, **dates)
        if share_class:
            declared = [entry["share_class"] for entry in (item, source) if "share_class" in entry]
            if not declared or any(value != share_class for value in declared):
                raise ValueError(f"{key}: source/field must identify the same security and share class as the lot")
        return screen.number(screen.required(item, "v"))

    def coverage(self, route):
        self.source(screen.required(route, "coverage_src"), CHECKS, on=self.as_of)


def sec_balance(snapshot, cik, period, book, tag):
    filing = (snapshot or {}).get("filing", {})
    if filing.get("period_end") != period:
        return None
    if snapshot["cik"] != cik or not period <= sec_facts.iso_date(filing["filed"]) <= book.as_of:
        raise ValueError(f"{tag}: SEC issuer or filing date mismatch")
    matches = [f for f in snapshot["facts"] if (f["tag"], f["unit"], f["taxonomy"]) == (tag, book.currency, "us-gaap")]
    if not matches:
        return None
    if len(matches) != 1 or matches[0]["conflicting_values"] or len(matches[0]["values"]) != 1:
        raise ValueError(f"{tag}: conflicting SEC facts")
    url = urlsplit(filing["index_url"])
    if url.scheme != "https" or not url.hostname:
        raise ValueError("missing SEC filing URL")
    book.used["sec:" + tag] = dict(kind="filing", url=filing["index_url"], observed=period,
                                  available=filing["filed"], locator=filing["accession"] + " us-gaap:" + tag)
    return screen.number(matches[0]["values"][0])


def net_cash(route, book, cik, snapshot, cap):
    period = sec_facts.iso_date(screen.required(route, "period_end"))
    if route.get("basis") != "consolidated":
        raise ValueError("require consolidated cash and matching claims")
    reconciliation = screen.required(route, "reconciliation_src")
    book.source(reconciliation, CHECKS, on=period, recent=True)
    amounts, origin = {}, {}
    fields = ("reported_cash", "additional_near_cash", "unavailable_cash", "liabilities", "preferred", "outside_interests")
    for key in fields:
        tag = CASH_TAGS.get(key)
        value = sec_balance(snapshot, cik, period, book, tag) if tag else None
        if value is not None and key not in route:
            amounts[key], origin[key] = value, "sec:" + tag
        else:
            amounts[key] = book.value(route, key, book.currency, DISCLOSURES if tag else CHECKS, on=period)
            if value is not None and amounts[key] != value:
                raise ValueError(f"{key}: manual value conflicts with SEC")
            origin[key] = route[key]["src"]
    cash = amounts[fields[0]] + amounts[fields[1]] - amounts[fields[2]]
    if cash < 0:
        raise ValueError("unavailable cash exceeds cash and near-cash")
    value = cash - sum(amounts[k] for k in fields[3:])
    return dict(status="hit" if value > cap else "not_matched", level="common_net_cash",
                reason="Reconciled available cash less liabilities and senior claims.",
                period_end=period, reconciliation_src=reconciliation, amount_sources=origin,
                amounts={k:str(v) for k,v in amounts.items()}, net_cash=str(value))


def listed_stakes(route, book, cap):
    book.coverage(route)
    lots = screen.distinct_rows(route, "lots", allow_empty=True)
    values, classes = [], set()
    for row in lots:
        cls = screen.nonblank(row.get("share_class"), "unique security/share class")
        if cls.casefold() in classes:
            raise ValueError("duplicate security/share class")
        classes.add(cls.casefold())
        shares = book.value(row, "shares", "shares", DISCLOSURES | {"shares"}, share_class=cls, recent=True)
        close = book.value(row, "close", book.currency + "/share", {"raw_close"}, share_class=cls, on=book.as_of)
        if min(shares, close) <= 0:
            raise ValueError("holdings require positive shares and close")
        values.append(dict(id=row["id"], share_class=cls, shares=str(shares), shares_src=row["shares"]["src"],
                           close=str(close), close_src=row["close"]["src"], gross_value=str(shares * close)))
    gross = sum((Decimal(v["gross_value"]) for v in values), Decimal(0))
    return dict(status="hit" if gross > cap else "not_matched", level="gross_stake_lead_only",
                reason="Gross marked holdings before parent claims and costs.",
                coverage_src=route["coverage_src"], gross_listed_value=str(gross), lots=values)


def corporate_events(route, book):
    book.coverage(route)
    events, identities, disclosures = [], set(), set()
    for row in screen.distinct_rows(route, "events", allow_empty=True):
        event_id = row["id"].casefold()
        if event_id in identities:
            raise ValueError("duplicate sale or liquidation id")
        identities.add(event_id)
        kind, stage = row.get("type"), row.get("stage")
        if kind not in EVENT_TYPES or stage not in EVENT_STAGES or (kind == "asset_sale" and stage == "paid"):
            raise ValueError("invalid sale/liquidation type or stage")
        source = book.source(row.get("src"), DISCLOSURES)
        locator = (kind, source["url"], source["locator"])
        if locator in disclosures:
            raise ValueError("same announcement and locator for multiple events")
        disclosures.add(locator)
        detail = dict(id=row["id"], type=kind, stage=stage, status_source=row["src"], disclosure_date=source["available"])
        for key in ("gross_proceeds", "common_distribution"):
            detail[key] = None
            if row.get(key) is not None:
                detail[key] = str(book.value(row, key, book.currency, DISCLOSURES))
                detail[key + "_src"] = row[key]["src"]
        events.append(detail)
    active = any(e["stage"] not in {"withdrawn", "paid"} and
                 (e["stage"] != "completed" or e["type"] == "asset_sale") for e in events)
    return dict(status="hit" if active else "not_matched", level="announced_event_lead_only",
                reason="Gross proceeds and any common distribution are separately reported.",
                coverage_src=route["coverage_src"], events=events)


def evaluate_routes(index, cik, as_of, market_cap, *, snapshot=None, max_age_days=180, currency="USD"):
    cik, as_of = sec_facts.cik_number(cik), sec_facts.iso_date(as_of)
    issuer = index.get(cik, {})
    results = {}
    for name in ROUTES[1:]:
        book = Evidence(issuer, as_of, max_age_days, currency)
        try:
            route = screen.required(issuer.get("routes", {}), name)
            if not isinstance(route, dict) or issuer.get("currency") != currency:
                raise ValueError(f"expected a {currency} route object")
            with localcontext() as ctx:
                ctx.prec = 80
                if name == "corporate_events":
                    result = corporate_events(route, book)
                else:
                    cap = screen.number(market_cap)
                    if cap <= 0:
                        raise ValueError("require a positive issuer-wide common market cap")
                    result = (net_cash(route, book, cik, snapshot, cap) if name == "net_cash"
                              else listed_stakes(route, book, cap))
        except (ValueError, KeyError, TypeError, OSError, ArithmeticError) as exc:
            result = dict(status="insufficient", level="evidence_gap", reason=str(exc))
        results[name] = dict(result, sources=book.used)
    return results


PATTERNS = {
    "corporate_event": (r"plan of (?:complete )?(?:liquidation|dissolution)|liquidating distribution|"
                        r"liquidation distribution|asset (?:purchase|sale) agreement|"
                        r"(?:agreement|agreed|proposal) to sell|(?:sale|disposition) of (?:substantially all|our|its|the company's) "
                        r"(?:assets|business|division|subsidiary|property|[\w-]+ business)|"
                        r"(?:completed|closed|terminated|withdrew) the (?:asset sale|sale of|liquidation)"),
    "listed_stake": r"equity (?:method|securities|investments)|marketable equity|shares? (?:held|owned)|(?:owned|held|holds?) (?:approximately )?[\d,.]+\s*(?:%|million (?:ordinary |common )?shares)|publicly (?:traded|listed)|quoted market (?:price|value)|depositary shares?",

}

def search(path, limit):
    raw = path.read_bytes()
    if not raw.strip() or raw.lstrip().startswith(b"%PDF-") or b"\x00" in raw[:4096]:
        raise ValueError(f"{path.name}: expected HTML or text")
    lines = sec_facts.filing_text(raw)
    topics = {}
    for topic, expression in PATTERNS.items():
        hits = []
        for i, text in enumerate(lines, 1):
            match = re.search(expression, text, re.I)
            if match:
                start, end = match.span()
                hits.append(dict(paragraph=i, find_in_original=match.group(), excerpt=text[max(0,start-130):end+240]))
        topics[topic] = dict(matched_paragraphs=len(hits), excerpts=hits[:limit])
    return dict(file=path.name, sha256=hashlib.sha256(raw).hexdigest(), topics=topics)


def load_filings(path, as_of):
    """Read the issuer/date manifest once. Relative document paths resolve beside the CSV."""
    index = defaultdict(list)
    if path is None:
        return index
    path = Path(path)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        required = {"cik", "available", "path", "url"}
        if not required.issubset(reader.fieldnames or []) or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("filings CSV needs unique headers including cik, available, path, url")
        for number, row in enumerate(reader, 2):
            try:
                available = sec_facts.iso_date(row["available"])
                if available > as_of:
                    continue
                cik = sec_facts.cik_number(row["cik"])
                url = urlsplit(row["url"] or "")
                if None in row or not row["path"] or url.scheme != "https" or not url.netloc:
                    raise ValueError("expected a local document path and an HTTPS source URL")
                digest = row.get("sha256") or ""
                if digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("invalid document SHA-256")
                index[cik].append((available, row["url"], path.parent / row["path"], digest))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"filings CSV record {number}: {exc}") from exc
    return index


def indexed_events(root, cik, as_of, bucket):
    start = (date.fromisoformat(as_of) - timedelta(days=364)).isoformat()
    bucket.update(sec_index_from=start, sec_index_through=as_of)
    try:
        submissions = pipeline.read_submissions(cik, root, as_of, 365)
        if not submissions or sec_facts.cik_number(submissions["cik"]) != cik:
            raise ValueError("missing or mismatched SEC submissions")
        rows = pipeline.filings(submissions, as_of, 365)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        bucket["errors"].append(str(exc))
        return
    if any(shard is None for shard in submissions["_archives"].values()):
        bucket["errors"].append("missing historical submissions")
    bucket["sec_8k_index_rows"] = len(rows)
    bucket["leads"].extend(dict(kind="acquisition_or_disposition_index_only", available=r["filed"], form=r["form"],
                                accession=r["accession"], items=r["item_text"], url=sec_facts.filing_index(cik, r["accession"]))
                         for r in rows if "2.01" in r["items"])


def cash_lead(snapshot, cik, as_of, market_cap, max_age_days):
    if snapshot is None or not market_cap or snapshot["cik"] != cik:
        return None
    filing = snapshot["filing"]
    end, filed = filing["period_end"], filing["filed"]
    if not end <= filed <= as_of or pipeline.date_span(end, as_of) > max_age_days + 1:
        return None
    cash_tag = pipeline.CASH
    tags = (cash_tag, "Liabilities", "ShortTermInvestments")
    amounts = {}
    for fact in snapshot["facts"]:
        tag = fact["tag"]
        if (fact["taxonomy"], fact["unit"]) == ("us-gaap", "USD") and tag in tags:
            valid = tag not in amounts and not fact["conflicting_values"] and len(fact["values"]) == 1
            amounts[tag] = Decimal(fact["values"][0]) if valid else None
    if any(amounts.get(k) is None or amounts[k] < 0 for k in (cash_tag, "Liabilities")):
        return None
    difference = amounts[cash_tag] - amounts["Liabilities"]
    lead = {"kind": "reported_cash_less_liabilities_above_cap", "cash_usd": str(amounts[cash_tag]),
            "liabilities_usd": str(amounts["Liabilities"]), "market_cap_usd": str(market_cap),
            "filing": filing, "sources": snapshot["sources"]}
    if difference <= market_cap:
        investments = amounts.get("ShortTermInvestments")
        if investments is None or investments <= 0 or difference + investments <= market_cap:
            return None
        difference += investments
        lead.update(kind="review_short_term_investment_composition", short_term_investments_usd=str(investments))
    return dict(lead, amount_usd=str(difference))


def find_leads(index, cik, cutoff, snapshots=None, *, snapshot=None, market_cap=None, max_age_days=180):
    cik = sec_facts.cik_number(cik)
    buckets = {route: {"leads": [], "documents_scanned": 0, "errors": []}
               for route in ("net_cash", "listed_stakes", "corporate_events")}
    candidate = cash_lead(snapshot, cik, cutoff, market_cap, max_age_days)
    if candidate:
        buckets["net_cash"]["leads"].append(candidate)
    events = buckets["corporate_events"]
    events["sec_8k_index_rows"] = 0
    if snapshots is not None:
        indexed_events(snapshots, cik, cutoff, events)

    topics = {"listed_stakes": "listed_stake", "corporate_events": "corporate_event"}
    documents = (index or {}).get(cik, [])
    for available, url, path, digest in sorted(set(documents)):
        if available > cutoff:
            continue
        try:
            report = search(path, 3)
            if digest and report["sha256"] != digest:
                raise ValueError(f"filing digest differs from manifest: {path.name}")
        except (OSError, ValueError) as exc:
            for route in topics:
                buckets[route]["errors"].append(str(exc))
            continue
        for route, topic in topics.items():
            bucket = buckets[route]
            bucket["documents_scanned"] += 1
            match = report["topics"][topic]
            if match["matched_paragraphs"]:
                bucket["leads"].append({"kind": "filing_passages_to_review", "available": available,
                                        "url": url, "file": report["file"], "sha256": report["sha256"],
                                        **match})
    return buckets


def main():
    parser = discover.parser_for(__doc__)
    parser.add_argument("--universe-date")
    parser.add_argument("--nano-cap", default="50000000")
    parser.add_argument("--micro-cap", default="300000000")
    parser.add_argument("--max-cap", default="2000000000")
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--filings", type=Path)
    discover.run_cli(parser, run)


if __name__ == "__main__":
    main()
