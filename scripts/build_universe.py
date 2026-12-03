#!/usr/bin/env python3
"""Build a dated US common-stock universe from SEC and raw regular-session quotes."""
import argparse
import csv
import hashlib
import json
import os
import re
import struct
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from fractions import Fraction
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen

from discover import CAP_BASIS, SCOPE
import sec_facts
import us_sessions
import screener_pipeline as pipeline

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    "?period1={p1}&period2={p2}&interval=1d&events=div%2Csplits&includePrePost=false"
)

NON_COMMON_NAME_PATTERNS = re.compile(
    r"\b(warrant|warrants|right|rights|unit|units|preferred|pfd|depositary|"
    r"notes due|debenture|subordinated|acquisition corp|spac|etf|etn|closed.end fund|mutual fund|"
    r"bank|bancorp|bancshares|banking|insurance|reinsurance|assurance)\b",
    re.IGNORECASE,
)
NON_COMMON_SYMBOL_SUFFIX = re.compile(r"[.^$]|-(?:WT|WS|RT|UN|P[A-Z]?)$|[A-Z]{4}[WRUPZ]$")

CSV_HEADERS = [
    "cik",
    "symbol",
    "scope",
    "universe_date",
    "market_cap",
    "currency",
    "price_date",
    "cap_basis",
    "cap_source",
    "shares",
    "shares_date",
    "shares_source",
    "as_traded_close",
    "estimate_note",
    "cap_calculation_basis",
    "avg_dollar_volume_20d",
    "exchange",
    "issuer_name", "shares_filed", "shares_form", "shares_tag", "window_first_session", "window_last_session", "volume_sessions", "adv_basis",
    "split_factor_to_quote_units", "split_dates", "directory_created", "universe_provenance", *pipeline.SECTOR_FIELDS,
    "as_traded_close_basis", "daily_bar_close", "regular_market_price", "regular_market_time_et",
]

NY = ZoneInfo("America/New_York")


@lru_cache(maxsize=256)
def session_window(as_of):
    day = date.fromisoformat(as_of)
    sessions = []
    while len(sessions) < 20:
        status = us_sessions.assess(day.isoformat())["status"]
        if status == "outside_calendar_range":
            raise ValueError("20-session window outside supported US calendar")
        if status == "scheduled_session":
            sessions.append(day.isoformat())
        day -= timedelta(days=1)
    if sessions[0] != as_of:
        raise ValueError("cutoff must be a scheduled US session")
    return tuple(reversed(sessions))


def save_bytes(path, data):
    from sync_sec_bulk import atomic_output
    with atomic_output(path) as stream:
        stream.write(data)


def directory_stamp(body):
    found = re.search(r"File Creation Time:\s*(\d{8})(\d{2}):(\d{2})", body)
    if not found:
        raise ValueError("directory is missing its File Creation Time")
    return datetime.strptime("".join(found.groups()), "%m%d%Y%H%M").replace(tzinfo=NY)


class CandidateList(list):

    def __init__(self, items, coverage):
        super().__init__(items)
        self.coverage = coverage


def following_open(cutoff):
    next_day = date.fromisoformat(cutoff) + timedelta(days=1)
    while us_sessions.assess(next_day.isoformat())["status"] == "closed":
        next_day += timedelta(days=1)
    return datetime.combine(next_day, datetime.min.time(), NY).replace(hour=9, minute=30)


def directory_candidates(root, as_of, limit=None):
    files = [root / "nasdaqlisted.txt", root / "otherlisted.txt"]
    texts = [path.read_text(encoding="utf-8-sig") for path in files]
    stamps = [directory_stamp(body) for body in texts]
    if len({s.date() for s in stamps}) != 1:
        raise ValueError("the two Nasdaq Trader directories must describe the same date")
    reference = date.fromisoformat(as_of)
    next_open = following_open(as_of)
    latest = max(stamps)
    if latest.date() == reference:
        provenance = "same_date_directory"
    elif latest.date() == next_open.date() and latest < next_open:
        provenance = "next_session_premarket_directory_proxy"
    else:
        raise ValueError(f"directory dated {latest.date()} cannot establish the requested {as_of} universe; supply a dated archive")
    mapping = parse_sec_tickers_exchange(json.loads((root / "company_tickers_exchange.json").read_bytes()))
    directory = {**parse_nasdaq_directory(texts[0]), **parse_nasdaq_directory(texts[1], False)}
    exchange_codes = {"NASDAQ", "N", "A"}  # Nasdaq, NYSE and NYSE American
    eligible = []
    counts = Counter()
    mapped_classes = Counter(info["cik"] for sym, info in mapping.items() if info["exchange"].upper() in
                             {"NASDAQ", "NYSE", "NYSE AMERICAN", "NYSEAMER"} and
                             is_candidate_common_stock(sym, info["name"]))
    for symbol, item in sorted(directory.items()):
        info = mapping.get(symbol.replace(".", "-"))
        if item["exchange"] not in exchange_codes:
            counts["other_exchange"] += 1
        elif not is_candidate_common_stock(symbol, item["name"], item["etf"], item["test_issue"]):
            counts["non_common_or_flagged"] += 1
        elif not info:
            counts["unmapped_symbol"] += 1
        elif (mapped_classes[info["cik"]] > 1 or re.search(r"\b(?:class|series)\s+[A-Z0-9]\b", item["name"], re.I)):
            counts["multiple_or_class_specific"] += 1
        else:
            eligible.append({"symbol": symbol, "cik": info["cik"], "name": info["name"] or item["name"],
                             "exchange": info["exchange"] or item["exchange"], "directory_created": latest.isoformat(),
                             "universe_provenance": provenance})
    result = eligible[:limit] if limit is not None else eligible
    return CandidateList(result, {"directory_symbols": len(directory), "sec_ticker_rows": len(mapping),
                         "directory_created": latest.isoformat(), "universe_provenance": provenance,
                         "sources_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                            for path in [*files, root / "company_tickers_exchange.json"]},
                         "exclusions": dict(counts), "eligible_before_limit": len(eligible), "attempted": len(result)})


def _http_get_bytes(url, headers=None, timeout=30):
    req = Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_nasdaq_directory(text, is_nasdaq=True):
    records = {}
    column = "Symbol" if is_nasdaq else "ACT Symbol"
    for row in csv.DictReader(text.splitlines(), delimiter="|"):
        symbol = (row.get(column) or "").strip()
        if not symbol or None in row or symbol.startswith("File Creation Time:"):
            continue
        if any(value is None for value in row.values()):
            continue
        records[symbol] = dict(symbol=symbol, name=row.get("Security Name", "").strip(),
                               etf=row.get("ETF", "").upper() == "Y", test_issue=row.get("Test Issue", "").upper() == "Y",
                               exchange="NASDAQ" if is_nasdaq else row.get("Exchange", "").strip())
    return records


def is_candidate_common_stock(symbol, security_name, etf=False, test_issue=False):
    """Heuristic filter to keep US operating common stocks and drop warrants/SPACs/ETFs."""
    return bool(not (etf or test_issue) and re.fullmatch(r"[A-Z]{1,5}(?:-[A-Z])?", symbol or "")
                and not NON_COMMON_SYMBOL_SUFFIX.search(symbol)
                and not NON_COMMON_NAME_PATTERNS.search(security_name or ""))


def parse_sec_tickers_exchange(payload):
    fields = payload.get("fields", [])
    if not {"cik", "ticker", "name", "exchange"} <= set(fields):
        raise ValueError("invalid SEC tickers mapping")
    mapping = {}
    for values in payload.get("data", []):
        row = dict(zip(fields, values))
        symbol = (row.get("ticker") or "").strip().upper()
        try:
            cik = sec_facts.cik_number(row.get("cik"))
        except ValueError:
            continue
        if symbol:
            mapping[symbol] = dict(cik=cik, name=(row.get("name") or "").strip(),
                                   exchange=(row.get("exchange") or "").strip())
    return mapping


class Exclusion(ValueError):
    """A terminal reason for one issuer in the Layer 1 reconciliation."""
    def __init__(self, reason, evidence=None):
        super().__init__(reason)
        self.evidence = evidence


def extract_latest_shares(companyfacts_json, as_of, *, strict=False):
    """Extract latest disclosed common shares (filed <= as_of) from SEC companyfacts."""
    facts = companyfacts_json.get("facts", {})
    candidates = []
    unconfirmed = []
    actual_share_forms = sec_facts.FORMS | {"8-K", "8-K/A", "DEF 14A", "DEFA14A", "DEFM14A", "DEF 14C"}
    for taxonomy, tag in (
        ("dei", "EntityCommonStockSharesOutstanding"),
        ("us-gaap", "CommonStockSharesOutstanding"),
    ):
        units = facts.get(taxonomy, {}).get(tag, {}).get("units", {})
        for obs in units.get("shares", []):
            filed = obs.get("filed")
            end = obs.get("end")
            val = obs.get("val")
            accn = obs.get("accn")
            if not (filed and end and accn and val is not None):
                continue
            try:
                if sec_facts.iso_date(filed) > as_of:
                    continue
                end_iso = sec_facts.iso_date(end)
                shares = Decimal(str(val))
            except (ValueError, InvalidOperation):
                continue
            if not shares.is_finite() or shares <= 0 or end_iso > filed:
                continue
            if strict and (not sec_facts.ACCESSION.fullmatch(accn) or obs.get("start")):
                continue
            entry = (end_iso, filed, accn, shares, obs.get("form"), taxonomy + ":" + tag)
            if strict and obs.get("form") not in actual_share_forms:
                unconfirmed.append(entry)
            else:
                candidates.append(entry)
    if not candidates:
        if unconfirmed:
            raise Exclusion("newer_share_disclosure_needs_reconciliation")
        return None
    end_iso, filed, accn, shares, form, tag = max(candidates, key=lambda item: (item[0], item[1]))
    if any(row[0] > end_iso or (row[:2] >= (end_iso, filed) and row[3] != shares) for row in unconfirmed):
        raise Exclusion("newer_share_disclosure_needs_reconciliation")
    if strict and len({r[3] for r in candidates if r[:2] == (end_iso, filed)}) != 1:
        raise Exclusion("conflicting_latest_shares")
    if strict and (date.fromisoformat(as_of) - date.fromisoformat(end_iso)).days > 180:
        raise Exclusion("stale_shares")
    cik = sec_facts.cik_number(companyfacts_json["cik"])
    return {
        "shares": format(shares.normalize(), "f"),
        "shares_date": end_iso,
        "filed": filed,
        "shares_form": form, "shares_tag": tag,
        "shares_source": sec_facts.filing_index(cik, accn),
    }


def _ny_day(timestamp):
    return datetime.fromtimestamp(timestamp, NY).date().isoformat()


def quoted_decimal(value):
    quoted = Decimal(str(value))
    if not quoted.is_finite() or quoted <= 0:
        raise Exclusion("invalid_daily_quote")
    binary = struct.pack("!f", float(quoted))
    if Decimal(str(struct.unpack("!f", binary)[0])) == quoted:
        # Shortest decimal reproducing the binary32 quote. Keep genuine sub-penny precision.
        for digits in range(1, 10):
            candidate = format(float(quoted), f".{digits}g")
            if struct.pack("!f", float(candidate)) == binary:
                return Decimal(candidate)
    return quoted


def session_close(cutoff, meta=None):
    """New York close, preferring a same-date provider session (including special closures)."""
    day = date.fromisoformat(cutoff)
    regular = ((meta or {}).get("currentTradingPeriod") or {}).get("regular") or {}
    if regular.get("start") and regular.get("end"):
        start, end = (datetime.fromtimestamp(regular[key], NY) for key in ("start", "end"))
        if start.date() == day == end.date() and (start.hour, start.minute) == (9, 30) and start < end:
            return end
    # Recurring NYSE/Nasdaq early closes on scheduled sessions. A July 3/Dec 24 holiday is
    # already removed by session_window. These rules apply within the supported US calendar.
    post_thanksgiving = day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29
    shortened = post_thanksgiving or (day.month, day.day) in {(7, 3), (12, 24)}
    return datetime.combine(day, datetime.min.time(), NY).replace(hour=13 if shortened else 16)


def confirmed_quote(chart, cutoff, symbol):
    results = chart.get("chart", {}).get("result") or []
    if len(results) != 1:
        raise Exclusion("missing_quote")
    result = results[0]
    meta = result.get("meta", {})
    if meta.get("currency") != "USD" or (symbol and meta.get("symbol") != symbol):
        raise Exclusion("quote_identity_or_currency")
    if meta.get("instrumentType", "EQUITY") != "EQUITY":
        raise Exclusion("non_equity_quote")
    timestamps = result.get("timestamp") or []
    quotes = (result.get("indicators", {}).get("quote") or [{}])[0]
    closes, volumes = quotes.get("close") or [], quotes.get("volume") or []
    if not timestamps or len(timestamps) != len(closes) or len(closes) != len(volumes):
        raise Exclusion("incomplete_price_volume_window")
    days = [_ny_day(t) for t in timestamps]
    if meta.get("regularMarketTime") and _ny_day(meta["regularMarketTime"]) > max(days):
        # A truncated response may have been split-adjusted for a later event not returned in this query.
        raise Exclusion("split_history_incomplete")
    window = session_window(cutoff)
    needed = set(window)
    observed = {}
    for day, close, volume in zip(days, closes, volumes):
        if day not in needed:
            continue
        if day in observed:
            raise Exclusion("duplicate_quote_session")
        if close is None or volume is None:
            raise Exclusion("incomplete_price_volume_window")
        price, shares = quoted_decimal(close), Decimal(str(volume))
        if not price.is_finite() or not shares.is_finite() or price <= 0 or shares < 0 or shares != shares.to_integral_value():
            raise Exclusion("invalid_daily_quote")
        observed[day] = (price, shares)
    if cutoff not in observed or observed[cutoff][1] <= 0:
        raise Exclusion("no_asof_trade")
    if set(observed) != needed:
        raise Exclusion("incomplete_price_volume_window")
    factor = Fraction(1)
    split_days = []
    for event in (result.get("events", {}).get("splits") or {}).values():
        day = _ny_day(event["date"])
        numerator, denominator = (Decimal(str(event[k])) for k in ("numerator", "denominator"))
        if min(numerator, denominator) <= 0 or not numerator.is_finite() or not denominator.is_finite():
            raise Exclusion("invalid_split")
        split_days.append(day)
        if day > cutoff:
            factor *= Fraction(numerator) / Fraction(denominator)
    restored = Fraction(observed[cutoff][0]) * factor
    raw_close = Decimal(restored.numerator) / Decimal(restored.denominator)
    if raw_close.as_tuple().exponent < -12:
        # After undoing a split such as 1-for-3, binary32 source precision may leave
        # a repeating fraction. Retain up to 12 decimals for the worksheet contract.
        raw_close = raw_close.quantize(Decimal("0.000000000001")).normalize()
    if raw_close <= 0:
        raise Exclusion("invalid_daily_quote")
    daily_price = raw_close
    basis = "regular_daily_bar"
    market_time = datetime.fromtimestamp(meta["regularMarketTime"], NY) if meta.get("regularMarketTime") else None
    same_day = market_time is not None and market_time.date().isoformat() == cutoff
    regular_price = Decimal(str(meta["regularMarketPrice"])) if same_day and meta.get("regularMarketPrice") is not None else None
    end = session_close(cutoff, meta)
    if (market_time is not None and regular_price is not None and factor == 1 and
            end <= market_time < end + timedelta(minutes=1) and datetime.now(NY) >= market_time):
        if not regular_price.is_finite() or regular_price <= 0:
            raise Exclusion("invalid_regular_close")
        if abs(regular_price - daily_price) > Decimal(".005"):
            raise Exclusion("regular_close_conflict")
        raw_close = regular_price
        observed[cutoff] = (raw_close, observed[cutoff][1])
        basis = "timestamped_regular_close_confirmed_by_daily_bar"
    dollars = sum((p * v for p, v in observed.values()), Decimal(0)) / Decimal(20)
    return {"close": format(raw_close, "f"), "avg_dollar_volume_20d": format(dollars.quantize(Decimal(".01")), "f"),
            "unrounded_adv": dollars, "volume_sessions": 20, "window_first_session": window[0],
            "window_last_session": cutoff, "split_factor_to_quote_units": str(factor),
            "split_days": split_days, "first_bar": min(days), "as_traded_close_basis": basis,
            "daily_bar_close": format(daily_price, "f"),
            "regular_market_price": str(regular_price) if regular_price is not None else "",
            "regular_market_time_et": market_time.isoformat() if same_day else ""}


def chart_url(symbol, as_of):
    first = date.fromisoformat(as_of) - timedelta(days=190)
    through = max(date.fromisoformat(as_of), datetime.now(NY).date()) + timedelta(days=1)
    epoch = lambda day: int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp())
    return YAHOO_CHART_URL.format(symbol=symbol, p1=epoch(first), p2=epoch(through))


class ChartCache:
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.resume_at = 0.0
        self.denied = False

    def get(self, symbol, cutoff, *, since=None, allow_fetch=True):
        path = self.root / "yahoo" / cutoff / (symbol + ".json")
        extended = path.parent / "extended" / path.name
        for existing in (extended, path):
            if not existing.is_file():
                continue
            data = json.loads(existing.read_bytes())
            result = data.get("chart", {}).get("result") or []
            stamps = result[0].get("timestamp") if result else None
            # An extended response already covers the requested query interval. An IPO or
            # suspended issuer can have fewer bars; apply the same checks as on first fetch.
            if result and (existing == extended or not since or (stamps and _ny_day(min(stamps)) <= since)):
                return data, existing.resolve().as_uri()
        if not allow_fetch:
            if path.is_file() or extended.is_file():
                raise Exclusion("share_action_window_unverified")
            raise Exclusion("missing_quote")
        if since:
            path = extended
        url = chart_url(symbol, cutoff)
        for attempt in range(3):
            with self.lock:
                if self.denied:
                    raise ValueError("provider_denied: Yahoo HTTP 403")
                delay = max(0, self.resume_at - time.monotonic())
            if delay:
                time.sleep(delay)
            try:
                raw = _http_get_bytes(url, {"User-Agent": "Mozilla/5.0"}, timeout=15)
                data = json.loads(raw)
                if not data.get("chart", {}).get("result"):
                    raise ValueError("empty_chart")
                save_bytes(path, raw)
                return data, path.resolve().as_uri()
            except (HTTPError, URLError, TimeoutError, ConnectionError) as exc:
                status = getattr(exc, "code", None)
                if status == 403:
                    with self.lock:
                        self.denied = True
                if status == 429:
                    try:
                        wait = int(exc.headers.get("Retry-After", 2 ** (attempt + 1)))
                    except (TypeError, ValueError):
                        wait = 5
                    with self.lock:
                        self.resume_at = max(self.resume_at, time.monotonic() + max(wait, 1))
                if attempt == 2 or status in (400, 401, 403, 404, 410, 422):
                    raise
                time.sleep(0.5 * 2 ** attempt)


US_INCORPORATION = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR VI GU MP AS".split())
FOREIGN_PERIODIC = {"20-F", "20-F/A", "40-F", "40-F/A"}


def domestic_scope(sub, cik, cutoff, name, read_archive=None, sector=None):
    if sec_facts.cik_number(sub.get("cik")) != cik:
        raise Exclusion("source_cik_mismatch")
    fund = pipeline.regulated_fund_evidence(sub, cik, cutoff)
    if fund:
        raise Exclusion(fund["reason"], fund)
    sector = sector or pipeline.unknown()
    sic = sector["sic"]
    if pipeline.excluded_financial(sic, sector["sic_description"], name):
        raise Exclusion("financial_spac_or_nonoperating_sic")
    if not sub.get("stateOfIncorporation"):
        raise Exclusion("unknown_issuer_classification")
    if sub["stateOfIncorporation"] not in US_INCORPORATION:
        raise Exclusion("non_us_incorporation")
    if re.search(r"\bblank[ -]check|\bSPAC\b|\bacquisition\s+(?:[ivxlcdm0-9]+\s+)?(?:corp|co\.|ltd)", name, re.I):
        raise Exclusion("blank_check_or_spac_name")
    def matches(columns):
        forms, dates = columns.get("form") or [], columns.get("filingDate") or []
        if len(forms) != len(dates):
            raise Exclusion("unknown_periodic_form")
        return [(fdate, form) for fdate, form in zip(dates, forms)
                if form in sec_facts.FORMS | FOREIGN_PERIODIC and sec_facts.iso_date(fdate) <= cutoff]

    filings = sub.get("filings", {})
    periodic = matches(filings.get("recent", {}))
    archives = []
    for archive in filings.get("files", ()):
        if archive["filingFrom"] > cutoff or (periodic and archive["filingTo"] < max(periodic)[0]):
            continue
        name = archive["name"]
        if not read_archive or not sec_facts.is_shard(cik, name):
            raise Exclusion("unverified_historical_filing_index")
        columns = read_archive(name)
        periodic.extend(matches(columns))
        archives.append(columns)
    if archives:
        fund = pipeline.regulated_fund_evidence(sub, cik, cutoff, archives)
        if fund:
            raise Exclusion(fund["reason"], fund)
    if not periodic:
        raise Exclusion("unknown_periodic_form")
    if max(periodic)[1] in FOREIGN_PERIODIC:
        raise Exclusion("foreign_private_issuer")
    return sic


def build_rows(candidates, as_of, *, user_agent=None, snapshots_dir=None, yahoo_dir=None,
               max_cap=Decimal("2000000000"), min_dollar_volume=Decimal("50000"), live=False,
               bulk=None, strict=True, workers=4, cache_dir=None):
    """Join SEC issuer scope and current shares with a complete raw-price window."""
    window = session_window(as_of)
    if not strict or datetime.now(NY) < session_close(as_of):
        raise ValueError("a complete regular session is required")
    if not (max_cap.is_finite() and max_cap > 0 and min_dollar_volume.is_finite() and min_dollar_volume >= 0):
        raise ValueError("invalid capitalization or liquidity threshold")
    meta = getattr(bulk, "manifest", {}).get("archives", {}).get("submissions", {})
    vintage = meta.get("last_modified") if (meta.get("url") or "").startswith("https://www.sec.gov/") else None
    if vintage and datetime.fromisoformat(vintage) >= following_open(as_of):
        raise ValueError("historical issuer classification requires a contemporaneous SEC archive")
    if not bulk and not snapshots_dir:
        raise ValueError("use SEC bulk or dated snapshots")
    headers = (pipeline.prepare_headers(candidates, as_of, bulk, cache_dir, user_agent)
               if live and cache_dir and hasattr(bulk, "member_modified_utc") else {})
    ciks = Counter(item["cik"] for item in candidates)
    quotes = ChartCache(cache_dir) if cache_dir else None

    def sec_doc(cik, kind, shard=None):
        try:
            if bulk:
                return bulk.read_submission_archive(cik, shard) if shard else bulk.read(cik, kind)
            return json.loads((snapshots_dir / kind / (shard or f"CIK{cik}.json")).read_bytes())
        except (OSError, KeyError) as exc:
            raise Exclusion("missing_" + kind) from exc

    def one(item):
        symbol, cik = item["symbol"], item["cik"]
        name = item.get("name", "")
        if ciks[cik] > 1:
            raise Exclusion("duplicate_cik_skipped")
        if not is_candidate_common_stock(symbol, name) or re.search(r"\bclass\s+[A-Z0-9]\b", name, re.I):
            raise Exclusion("non_common_or_class_specific")
        sub = sec_doc(cik, "submissions")
        if any(ticker != symbol and ex in {"Nasdaq", "NYSE", "NYSE American"} and is_candidate_common_stock(ticker, "")
               for ticker, ex in zip(sub.get("tickers", ()), sub.get("exchanges", ()))):
            raise Exclusion("multiple_listed_securities_need_reconciliation")
        sector = pipeline.industry_evidence(sub, cik, as_of, bulk, cache_dir or snapshots_dir)
        if not sector["sector_source"] and snapshots_dir and cache_dir != snapshots_dir:
            sector = pipeline.header_evidence(sub, cik, as_of, snapshots_dir) or sector
        if "_incorporation" in sector:
            sub = dict(sub, stateOfIncorporation=sector.pop("_incorporation"))
        domestic_scope(sub, cik, as_of, name, sector=sector,
                       read_archive=lambda shard: sec_doc(cik, "submissions", shard))
        facts = sec_doc(cik, "companyfacts")
        if sec_facts.cik_number(facts.get("cik")) != cik:
            raise Exclusion("source_cik_mismatch")
        if not facts.get("facts", {}).get("us-gaap"):
            raise Exclusion("non_us_gaap_or_missing_facts")
        share = extract_latest_shares(facts, as_of, strict=True)
        if not share:
            raise Exclusion("missing_shares")
        if yahoo_dir:
            path = yahoo_dir / (symbol + ".json")
            if not path.is_file():
                raise Exclusion("missing_quote")
            chart, source = json.loads(path.read_bytes()), path.resolve().as_uri()
        elif quotes:
            chart, source = quotes.get(symbol, as_of, since=share["shares_date"], allow_fetch=live)
        else:
            raise Exclusion("missing_quote")
        quote = confirmed_quote(chart, as_of, symbol)
        if quote.pop("unrounded_adv") < min_dollar_volume:
            raise Exclusion("below_min_dollar_volume")
        if share["shares_date"] < quote.pop("first_bar"):
            raise Exclusion("share_action_window_unverified")
        splits = sorted(d for d in quote.pop("split_days") if d <= as_of)
        if any(d > share["shares_date"] for d in splits):
            raise Exclusion("split_since_share_observation")
        close = quote.pop("close")
        cap = Decimal(share["shares"]) * Decimal(close)
        if cap >= max_cap:
            raise Exclusion("above_max_cap")
        runway = compute_pharma_cash(facts, sector, as_of)
        return dict(cik=cik, symbol=symbol, issuer_name=name, scope=SCOPE, universe_date=as_of, currency="USD",
                    price_date=as_of, market_cap=format(cap, "f"), cap_basis=CAP_BASIS, cap_source=source,
                    as_traded_close=close, shares_filed=share.pop("filed"), split_dates=",".join(splits),
                    cap_calculation_basis="single_common_class_shares_x_close", adv_basis="mean_of_20_session_close_times_volume",
                    estimate_note="Raw close × last disclosed shares.", exchange=item.get("exchange", ""),
                    directory_created=item.get("directory_created", ""),
                    universe_provenance=item.get("universe_provenance", "supplied_watchlist"),
                    **share, **quote, **pipeline.apply_runway(sector, runway, cik))

    def safely(item):
        try:
            return True, one(item)
        except (OSError, ValueError, ArithmeticError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                reason = f"quote_http_{exc.code}"
            else:
                reason = str(exc) if isinstance(exc, Exclusion) else "source_error"
            error = dict(cik=item["cik"], symbol=item["symbol"], reason=reason, detail=str(exc))
            if isinstance(exc, Exclusion) and exc.evidence:
                error["evidence"] = exc.evidence
            return False, error

    rows, rejected = [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for ok, row in pool.map(safely, candidates):
            (rows if ok else rejected).append(row)
    counts = Counter(row["reason"] for row in rejected)
    stats = dict(input_candidates=len(candidates), selected=len(rows), rejection_counts=dict(counts), rejections=rejected,
                 directory=getattr(candidates, "coverage", {}), classification_archive_time=vintage,
                 sector_header_coverage=dict(headers), volume_window=list(window))
    for key in ("duplicate_cik_skipped", "missing_quote", "below_min_dollar_volume", "missing_shares", "above_max_cap"):
        stats[key] = counts[key]
    return rows, stats


def compute_pharma_cash(facts, sector, as_of):
    if pipeline.pharma_industry(sector["sic"], sector["sic_description"]):
        return pipeline.compute_cash_runway(facts, as_of)
    return {}


DIRECTORIES = (("company_tickers_exchange.json", SEC_TICKERS_URL),
               ("nasdaqlisted.txt", NASDAQ_LISTED_URL), ("otherlisted.txt", OTHER_LISTED_URL))


def load_candidates_live(user_agent, limit=None, *, as_of, cache_dir):
    root = cache_dir / as_of
    for name, url in DIRECTORIES:
        path = root / name
        if path.is_file():
            continue
        headers = {"User-Agent": sec_facts.contact(user_agent)} if url == SEC_TICKERS_URL else None
        save_bytes(path, _http_get_bytes(url, headers))
    return directory_candidates(root, as_of, limit)


def load_candidates_from_csv(path, limit=None):
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        candidates = []
        for row in reader:
            sym = (row.get("symbol") or "").strip().upper()
            cik_raw = (row.get("cik") or "").strip()
            if not sym or not cik_raw:
                continue
            candidates.append({
                "symbol": sym,
                "cik": sec_facts.cik_number(cik_raw),
                "name": (row.get("name") or "").strip(),
                "exchange": (row.get("exchange") or "").strip(),
            })
            if limit and len(candidates) >= limit:
                break
        return candidates


def write_universe_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--max-cap", default="2000000000")
    parser.add_argument("--min-dollar-volume", default="50000")
    for name in ("output", "tickers-csv", "snapshots", "yahoo-dir", "directory-dir", "sec-bulk", "audit-output"):
        parser.add_argument("--" + name, type=Path, required=name == "output")
    parser.add_argument("--cache-dir", type=Path, default=Path("scans/_market_cache"))
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    parser.add_argument("--max-symbols", type=int)
    parser.add_argument("--workers", type=int, default=4, choices=range(1,17))
    args = parser.parse_args()

    try:
        cutoff = sec_facts.iso_date(args.as_of)
        session = us_sessions.assess(cutoff)
        if session["status"] == "closed":
            raise ValueError(f"{cutoff} is not a US trading session: {session['reason']}")
        if args.directory_dir:
            candidates = directory_candidates(args.directory_dir, cutoff, args.max_symbols)
        elif args.tickers_csv:
            candidates = load_candidates_from_csv(args.tickers_csv, limit=args.max_symbols)
        elif args.live:
            candidates = load_candidates_live(args.user_agent, limit=args.max_symbols, as_of=cutoff, cache_dir=args.cache_dir)
        else:
            raise ValueError("provide --live or --tickers-csv")

        from contextlib import nullcontext
        if args.sec_bulk or (args.live and not args.snapshots):
            from sync_sec_bulk import BulkStore, sync
            root = args.sec_bulk or args.cache_dir.parent / "_sec_bulk"
            sync(root, args.user_agent, offline=bool(args.sec_bulk))
            store = BulkStore(root)
        else:
            store = nullcontext()
        with store as bulk:
            rows, stats = build_rows(candidates, cutoff, user_agent=args.user_agent, snapshots_dir=args.snapshots,
                                     yahoo_dir=args.yahoo_dir, max_cap=Decimal(args.max_cap),
                                     min_dollar_volume=Decimal(args.min_dollar_volume), live=args.live,
                                     cache_dir=args.cache_dir, strict=True, workers=args.workers, bulk=bulk)
        write_universe_csv(args.output, rows)
        audit = args.audit_output or args.output.with_suffix(".coverage.json")
        save_bytes(audit, json.dumps(stats, indent=2, ensure_ascii=False).encode())
        print(json.dumps({"as_of": cutoff, "output": str(args.output), "audit": str(audit),
                          "stats": {k:v for k,v in stats.items() if k != "rejections"}}, indent=2, ensure_ascii=False))
    except (ValueError, OSError, HTTPError, URLError) as exc:
        parser.exit(2, f"build_universe: {exc}\n")


if __name__ == "__main__":
    main()
