"""Point-in-time sector, balance sheet, quality, SEC events and worksheet analysis."""
import csv
import hashlib
import html
import io
import json
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import screen
import sec_facts


# Industry and issuer scope
NY = ZoneInfo("America/New_York")
SEC_SUBMISSIONS_ZIP = "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"
SECTOR_FIELDS = ("sic", "sic_description", "sector_bucket", "sector_annualized_fcf_usd", "sector_fcf_period_end",
                 "sector_fcf_accession", "sector_fcf_source", "sector_fcf_filed", "sector_source",
                 "sector_source_date", "sector_source_accession", "sector_source_method", "sector_source_sha256",
                 "sector_source_member", "sector_source_timestamp", "sector_description_source",
                 "sector_description_sha256", "sector_filing_date", "sector_header_change_date")
FINANCIAL = re.compile(r"\b(?:banks?|banking|bancorp(?:oration)?|bancshares|reinsurance|insurance|"
                       r"savings institutions?|credit unions?|broker.dealers?|securities brokers?|"
                       r"investment (?:companies|company|fund|trust)|real estate investment trusts?|"
                       r"financial holdings?(?: companies| company)?|finance services|investment advice|"
                       r"security brokers?|mortgage bankers?|personal credit institutions?|pension funds?)\b", re.I)


def sic_code(value):
    value = str(value or "").strip()
    return value.zfill(4) if re.fullmatch(r"\d{2,4}", value) and int(value) else ""


def finite_decimal(value):
    try:
        value = Decimal(str(value))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def classify_fcf(value):
    value = finite_decimal(value)
    return "unknown" if value is None else "positive" if value > 0 else "nonpositive"


def reported_liabilities(row):
    values = row.get("value_inputs_usd") or {}
    basis = row.get("liabilities_basis")
    if basis == "Liabilities":
        return finite_decimal(values.get(basis))
    if basis == "LiabilitiesCurrent_plus_LiabilitiesNoncurrent":
        parts = [finite_decimal(values.get(k)) for k in basis.split("_plus_")]
        if None not in parts:
            return sum(parts)
    return None


def pharma_industry(sic, description):
    return bool(sic_code(sic)) and (sic_code(sic) in {"2834", "2835", "2836"} or
                                    bool(re.search(r"PHARMACEUTICAL|BIOLOGICAL", description or "", re.I)))


def sector_bucket(sic, sic_description, annualized_fcf_usd):
    if not sic_code(sic):
        return "unknown_sector"
    if pharma_industry(sic, sic_description) and classify_fcf(annualized_fcf_usd) != "positive":
        return "biotech_pharma"
    return "operating_non_biotech"


def apply_runway(record, runway, cik):
    value, period, acc, filed, url = "", "", "", "", ""
    if pharma_industry(record["sic"], record["sic_description"]):
        amount = runway.get("annualized_fcf_usd")
        value = str(amount) if classify_fcf(amount) != "unknown" else ""
        period, acc, filed = runway.get("period_end") or "", runway.get("accession") or "", runway.get("cashflow_filed") or ""
        if sec_facts.ACCESSION.fullmatch(acc):
            url = sec_facts.filing_index(cik, acc)
    record.update(sector_bucket=sector_bucket(record["sic"], record["sic_description"], value),
                  sector_annualized_fcf_usd=value, sector_fcf_period_end=period, sector_fcf_accession=acc,
                  sector_fcf_filed=filed, sector_fcf_source=url)
    return record


def excluded_financial(sic, description, issuer_name=""):
    code = int(sic_code(sic) or 0)
    if code:
        return 6000 <= code <= 6499 or 6600 <= code <= 6999 or code == 9995
    return bool(FINANCIAL.search(description or "") or FINANCIAL.search(issuer_name or ""))


def regulated_fund_evidence(sub, cik, cutoff, archives=()):
    """Read the issuer's own elections, withdrawals and dated SEC file numbers."""
    try:
        same_issuer = sub and sec_facts.cik_number(sub.get("cik")) == sec_facts.cik_number(cik)
    except ValueError:
        same_issuer = False
    if not same_issuer:
        return None
    fund_forms = {"N-CSR", "N-CSRS", "N-CEN", "N-PORT-P", "N-2", "N-2/A"}
    relevant = fund_forms | sec_facts.FORMS | {"N-54A", "N-54C"}
    elections, periodic, funds = [], [], []
    for cols in (sub.get("filings", {}).get("recent", {}), *archives):
        forms = cols.get("form", ())
        def cell(name, index):
            values = cols.get(name) or ()
            return str(values[index] or "") if index < len(values) else ""
        for i, form in enumerate(forms):
            if form not in relevant:
                continue
            acc, filed = cell("accessionNumber", i), cell("filingDate", i)
            valid_acc = bool(sec_facts.ACCESSION.fullmatch(acc))
            if not valid_acc and form not in fund_forms:
                continue
            try:
                filed = sec_facts.iso_date(filed)
                stamp = cell("acceptanceDateTime", i)
                instant = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
                if instant and instant.tzinfo is None:
                    continue
                day = max(filed, instant.astimezone(NY).date().isoformat()) if instant else filed
                if day > cutoff:
                    continue
            except ValueError:
                continue
            source = (sec_facts.filing_index(cik, acc)
                      if valid_acc else f"{sec_facts.API}/submissions/CIK{sec_facts.cik_number(cik)}.json")
            evidence = {"form": form, "filed": filed, "available": day, "accession": acc if valid_acc else "",
                        "file_number": cell("fileNumber", i), "cik": sec_facts.cik_number(cik),
                        "source": source}
            order = (day, instant.timestamp() if instant else 0, acc)
            if form in {"N-54A", "N-54C"}:
                elections.append((order, evidence))
            elif form in fund_forms:
                funds.append((order, evidence))
            else:
                periodic.append((order, evidence))
    election = max(elections, key=lambda item: item[0], default=None)
    current = max(periodic, key=lambda item: item[0], default=None)
    bdc_periodic = current and re.fullmatch(r"814-\d+", current[1]["file_number"])
    if election and election[1]["form"] == "N-54A":
        result = {"reason": "business_development_company", "election": election[1]}
        if bdc_periodic:
            result["periodic"] = current[1]
        return result
    if not election and bdc_periodic:
        return {"reason": "business_development_company", "periodic": current[1]}
    # Withdrawal ends the BDC election. Independent fund reports retain their force.
    # A BDC also files N-2 prospectuses, so ignore its pre-withdrawal N-2 only on an 814 number.
    active_funds = (item for item in funds if not election or item[0] > election[0] or
                    item[1]["form"] not in {"N-2", "N-2/A"} or not re.fullmatch(r"814-\d+", item[1]["file_number"]))
    last_fund = max(active_funds, key=lambda item: item[0], default=None)
    if last_fund:
        return {"reason": "registered_investment_fund", "filing": last_fund[1]}
    return None


def unknown():
    return {**dict.fromkeys(SECTOR_FIELDS, ""), "sector_bucket": "unknown_sector"}


def as_of_fields(row, cutoff):
    record = unknown()
    try:
        cik = sec_facts.cik_number(row.get("cik"))
        available = sec_facts.iso_date(row.get("sector_source_date"))
        stamp = datetime.fromisoformat((row.get("sector_source_timestamp") or "").replace("Z", "+00:00"))
        if stamp.tzinfo is None or available > cutoff or not re.fullmatch(r"[0-9a-f]{64}", row.get("sector_source_sha256") or ""):
            return record
        day = stamp.astimezone(NY).date().isoformat()
        method = row.get("sector_source_method")
        if method in {"sec_zip_member_ut", "sec_archive_timestamp"}:
            if row.get("sector_source") != SEC_SUBMISSIONS_ZIP or day != available or row.get("sector_source_member") != f"CIK{cik}.json":
                return record
            desc_url = SEC_SUBMISSIONS_ZIP
        elif method == "dated_sec_filing_header":
            acc = row.get("sector_source_accession") or ""
            base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}"
            filed = sec_facts.iso_date(row.get("sector_filing_date"))
            changed = sec_facts.iso_date(row.get("sector_header_change_date") or filed)
            if (not sec_facts.ACCESSION.fullmatch(acc) or row.get("sector_source") != base + ".hdr.sgml" or
                    available != max(filed, day, changed)):
                return record
            desc_url = base + "-index.htm"
        else:
            return record
    except (TypeError, ValueError):
        return record
    record.update({key: value if (value := row.get(key)) is not None else "" for key in SECTOR_FIELDS})
    record["sic"] = sic_code(record["sic"])
    if record["sic_description"] and (record["sector_description_source"] != desc_url or
            not re.fullmatch(r"[0-9a-f]{64}", record["sector_description_sha256"]) or
            (desc_url == SEC_SUBMISSIONS_ZIP and record["sector_description_sha256"] != record["sector_source_sha256"])):
        record.update(sic_description="", sector_description_source="", sector_description_sha256="")
    fields = ("sector_annualized_fcf_usd", "sector_fcf_period_end", "sector_fcf_filed",
              "sector_fcf_accession", "sector_fcf_source")
    if any(record[k] for k in fields):
        _, end, filed, acc, url = (record[k] for k in fields)
        try:
            valid = (sec_facts.iso_date(end) <= sec_facts.iso_date(filed) <= cutoff and
                     sec_facts.ACCESSION.fullmatch(acc) and sec_facts.filing_index(cik, acc) == url)
        except ValueError:
            valid = False
        if not valid:
            record.update(dict.fromkeys(fields, ""))
    record["sector_bucket"] = sector_bucket(record["sic"], record["sic_description"], record["sector_annualized_fcf_usd"])
    return record


def bulk_evidence(sub, cik, cutoff, bulk):
    if not hasattr(bulk, "member_modified_utc"):
        return None
    entry = bulk.manifest["archives"]["submissions"]
    if (entry.get("url") != SEC_SUBMISSIONS_ZIP or
            not re.fullmatch(r"[0-9a-f]{64}", entry.get("sha256") or "")):
        return None
    stamp = bulk.member_modified_utc(cik)
    method = "sec_zip_member_ut"
    if not stamp:
        stamp, method = entry.get("last_modified"), "sec_archive_timestamp"
    if not stamp:
        return None
    available = datetime.fromisoformat(stamp).astimezone(NY).date().isoformat()
    if available > cutoff:
        return None
    record = unknown()
    record.update(sic=sic_code(sub.get("sic")), sic_description=str(sub.get("sicDescription") or "").strip(),
                  sector_source=entry["url"], sector_source_date=available, sector_source_method=method,
                  sector_source_sha256=entry["sha256"], sector_source_member=f"CIK{cik}.json",
                  sector_source_timestamp=stamp, sector_description_source=entry["url"], sector_description_sha256=entry["sha256"])
    record["_incorporation"] = sub.get("stateOfIncorporation") or ""
    return record


def latest_periodic(sub, cutoff):
    recent = sub.get("filings", {}).get("recent", {})
    matches = [(filed, acc) for filed, acc, form in zip(recent.get("filingDate", []),
               recent.get("accessionNumber", []), recent.get("form", []))
               if form in sec_facts.FORMS | {"20-F", "20-F/A", "40-F", "40-F/A"} and
               sec_facts.iso_date(filed) <= cutoff and sec_facts.ACCESSION.fullmatch(acc)]
    return max(matches, default=None)


def header_dir(cache, cik, acc):
    return Path(cache) / "sector_headers" / f"CIK{cik}" / acc


def header_evidence(sub, cik, cutoff, cache):
    pair = latest_periodic(sub, cutoff)
    if not cache or not pair:
        return None
    filed, acc = pair
    folder = header_dir(cache, cik, acc)
    try:
        raw = (folder / (acc + ".hdr.sgml")).read_bytes()
    except OSError:
        return None
    source = raw.decode("utf-8", errors="replace")
    def field(name, body):
        match = re.search(rf"^\s*<{name}>([^\r\n<]+)", body, re.M | re.I)
        return match[1].strip() if match else ""
    accepted = field("ACCEPTANCE-DATETIME", source)
    if (field("ACCESSION-NUMBER", source) != acc or field("FILING-DATE", source) != filed.replace("-", "") or
        not re.fullmatch(r"\d{14}", accepted) or max(accepted[:8], field("DATE-OF-FILING-DATE-CHANGE", source)) > cutoff.replace("-", "")):
        return None
    filers = [body for body in re.findall(r"<FILER>(.*?)</FILER>", source, re.S | re.I) if field("CIK", body) == cik]
    if len(filers) != 1:
        return None
    code = sic_code(field("ASSIGNED-SIC", filers[0]))
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}"
    record = unknown()
    changed = field("DATE-OF-FILING-DATE-CHANGE", source)
    try:
        changed = datetime.strptime(changed, "%Y%m%d").date().isoformat() if changed else filed
        accepted_at = datetime.strptime(accepted, "%Y%m%d%H%M%S").replace(tzinfo=NY)
    except ValueError:
        return None
    available = max(filed, changed, accepted_at.date().isoformat())
    record.update(sic=code, sector_source=base+".hdr.sgml", sector_source_date=available, sector_source_accession=acc,
                  sector_source_method="dated_sec_filing_header", sector_source_sha256=hashlib.sha256(raw).hexdigest(),
                  sector_source_timestamp=accepted_at.isoformat(),
                  sector_filing_date=filed, sector_header_change_date=changed)
    record["_incorporation"] = field("STATE-OF-INCORPORATION", filers[0])
    index_path = folder / (acc + "-index.htm")
    if code and index_path.is_file():
        body = index_path.read_text(encoding="utf-8", errors="replace")
        # Multiple filers can appear in one index. Keep the matching CIK's own identInfo paragraph.
        for company, details in re.findall(r'<span class="companyName">(.*?)</span>\s*<p class="identInfo">(.*?)</p>', body, re.S | re.I):
            if not re.search(rf'CIK=0*{int(cik)}(?:&|")', company, re.I):
                continue
            match = re.search(rf'SIC=0*{int(code)}(?:&[^"]*)?">0*{int(code)}</a></b>\s*([^<]+)<', details, re.I)
            if match:
                record.update(sic_description=html.unescape(match[1]).strip(), sector_description_source=base+"-index.htm",
                              sector_description_sha256=hashlib.sha256(index_path.read_bytes()).hexdigest())
    return record


def industry_evidence(sub, cik, cutoff, bulk=None, cache=None):
    cik = sec_facts.cik_number(cik)
    return bulk_evidence(sub, cik, cutoff, bulk) or header_evidence(sub, cik, cutoff, cache) or unknown()


def prepare_headers(rows, cutoff, store, cache_dir, user_agent):
    archive = Originals(cache_dir, user_agent)
    counts = Counter()
    for row in rows:
        cik = row["cik"]
        try:
            sub = store.get_submissions(cik)
            if bulk_evidence(sub, cik, cutoff, store):
                counts["dated_zip_member"] += 1
                continue
        except (KeyError, OSError, ValueError):
            counts["missing_submissions_member"] += 1
            continue
        pair = latest_periodic(sub, cutoff)
        if not pair:
            counts["no_periodic_accession"] += 1
            continue
        _, acc = pair
        folder = header_dir(cache_dir, cik, acc)
        for name in (acc + ".hdr.sgml", acc + "-index.htm"):
            archive.read(folder / name, sec_facts.filing_base(cik, acc) + name)
        result = header_evidence(sub, cik, cutoff, cache_dir)
        counts["header_sic" if result and result["sic"] else "unknown_sector"] += 1
        if archive.blocked:
            break
    return counts


CASH = "CashAndCashEquivalentsAtCarryingValue"
INVESTMENTS = ("ShortTermInvestments", "ShortTermInvestmentsAvailableForSale", "MarketableSecuritiesCurrent")
RECEIVABLES = ("AccountsReceivableNetCurrent", "AccountsNotesAndOtherReceivablesNetCurrent", "ReceivablesNetCurrent")
INVENTORY = "InventoryNet"

# Financial observations and trap filter
DILUTION_FORMS = {
    "S-1", "S-1/A", "S-3", "S-3/A", "S-3ASR", "S-3MEF", "S-1MEF",
    "F-1", "F-1/A", "F-3", "F-3/A", "F-3ASR",
    "424B1", "424B2", "424B3", "424B4", "424B5", "EFFECT",
}


def observations(taxonomy, tags, unit, as_of, *, duration=False):
    """Pick the latest observation; equal-rank conflicts remain unknown."""
    chosen = {}
    for priority, tag in enumerate(tags):
        for o in taxonomy.get(tag, {}).get("units", {}).get(unit, []):
            start, end, filed = o.get("start"), o.get("end"), o.get("filed")
            if duration != bool(start) or (o.get("form") and o["form"] not in sec_facts.FORMS):
                continue
            try:
                end, filed = sec_facts.iso_date(end), sec_facts.iso_date(filed)
                if duration:
                    start = sec_facts.iso_date(start)
                value = Decimal(str(o["val"]))
                if not value.is_finite() or not (start or end) <= end <= filed <= as_of:
                    continue
            except (KeyError, ValueError, InvalidOperation):
                continue
            key = (start or "", end)
            rank = (filed, -priority)
            point = (value, o.get("accn"), filed)
            old = chosen.get(key)
            if old is None or rank > old[0]:
                chosen[key] = rank, point
            elif rank == old[0] and old[1] != point:
                chosen[key] = rank, None
    return {k: v for k, (_, v) in chosen.items() if v is not None}


def date_span(start, end):
    return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def same_report(first, second):
    return first and second and first[1:] == second[1:]


def share_points(facts, as_of):
    # Weighted-average shares used for EPS do not establish actual equity outstanding.
    for taxonomy, tag in (("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")):
        pts = observations(facts.get(taxonomy, {}), (tag,), "shares", as_of)
        if pts:
            return {end: p[0] for (_, end), p in pts.items() if p[0] > 0}
    return {}


def cash_capex(gaap, period, operating):
    ppe, intangible, combined = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireIntangibleAssets",
                                 "PaymentsToAcquireProductiveAssets")
    amounts = {}
    for tag in (ppe, intangible, combined):
        points = gaap.get(tag, {}).get("units", {}).get("USD", [])
        try:
            values = {Decimal(str(obs["val"])) for obs in points
                      if (obs.get("start"), obs.get("end")) == period and obs.get("filed") == operating[2]
                      and obs.get("accn") == operating[1] and (not obs.get("form") or obs["form"] in sec_facts.FORMS)}
        except (KeyError, ValueError, InvalidOperation):
            return None, "invalid_capex_observation", {}
        if len(values) > 1 or any(not value.is_finite() or value < 0 for value in values):
            return None, "conflicting_capex_observations", {}
        if values:
            amounts[tag] = values.pop()
    details = {k: str(v) for k, v in amounts.items()}
    if combined in amounts:
        known_components = sum(v for k, v in amounts.items() if k != combined)
        if known_components > amounts[combined]:
            return None, "components_exceed_reported_productive_assets_total", details
        return amounts[combined], "reported_productive_assets_total_includes_intangibles", details
    if ppe not in amounts:
        return None, "missing_ppe_or_productive_assets_total", details
    if intangible in amounts:
        return amounts[ppe] + amounts[intangible], "reported_ppe_plus_separate_intangible_purchases", details
    return amounts[ppe], "reported_ppe_only_no_separate_intangible_fact", details


def compute_cash_runway(facts_json, as_of):
    gaap = (facts_json or {}).get("facts", {}).get("us-gaap", {})
    cash = observations(gaap, (CASH,), "USD", as_of)
    investments = observations(gaap, INVESTMENTS, "USD", as_of)
    cfo = observations(gaap, ("NetCashProvidedByUsedInOperatingActivities",), "USD", as_of, duration=True)
    end = max([k[1] for k in (*cash, *cfo)], default=None)
    result = dict(period_end=end, cash_usd=None, short_term_investments_usd=None, liquid_cash_usd=None,
                  annualized_fcf_usd=None, annualized_ocf_usd=None, runway_months=None, status="unknown_cashflow",
                  runway_basis=None)
    if not end or date_span(end, as_of) > 181:
        return result
    cash_point = cash.get(("", end))
    invest = investments.get(("", end))
    if cash_point and cash_point[0] >= 0:
        result["cash_usd"] = str(cash_point[0])
        if same_report(cash_point, invest) and invest[0] >= 0:
            result["short_term_investments_usd"] = str(invest[0])
            result["liquid_cash_usd"] = str(cash_point[0] + invest[0])
    windows = [k for k in cfo if k[1] == end and 75 <= date_span(*k) <= 380]
    if not windows:
        return result
    period = min(windows)  # longest disclosed YTD/FY operating period ending on the latest date
    operating = cfo[period]
    if cash_point and not same_report(operating, cash_point):
        return result
    scale = Decimal(365) / Decimal(date_span(*period))
    annual_ocf = operating[0] * scale
    result.update(annualized_ocf_usd=str(annual_ocf), cashflow_start=period[0], accession=operating[1], cashflow_filed=operating[2])
    capex, result["capex_basis"], result["capex_reported_components_usd"] = cash_capex(gaap, period, operating)
    if capex is not None:
        result["capex_period_usd"] = str(capex)
        flow = (operating[0] - capex) * scale
        result["annualized_fcf_usd"] = str(flow)
        if flow >= 0:
            result["status"] = "cash_generative" if flow > 0 else "cash_flow_break_even"
            return result
        basis = "free_cash_flow_burn"
    elif annual_ocf < 0:
        flow = annual_ocf
        basis = "operating_cash_burn_capex_unknown"
    else:
        return result
    available = result["liquid_cash_usd"] or result["cash_usd"]
    if available is None:
        result["status"] = "unknown_cash_balance"
        return result
    result.update(runway_months=float((Decimal(available) * 12 / -flow).quantize(Decimal("0.1"))),
                  runway_basis=("cash_and_short_term_investments" if result["liquid_cash_usd"] is not None
                                else "reported_cash_only") + "_over_" + basis,
                  status="burning_cash" if result["annualized_fcf_usd"] is not None else "operating_burn_proxy")
    return result


def _ratio(a, b):
    return a / b if a is not None and b is not None and b > 0 else None


def compute_piotroski_f_score(facts_json, as_of):
    facts = (facts_json or {}).get("facts", {})
    gaap = facts.get("us-gaap", {})
    definitions = {"income": ("NetIncomeLoss",), "cfo": ("NetCashProvidedByUsedInOperatingActivities",),
                   "revenue": ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet"),
                   "gross": ("GrossProfit",), "issue": ("ProceedsFromIssuanceOfCommonStock",)}
    flows = {k: observations(gaap, tags, "USD", as_of, duration=True) for k, tags in definitions.items()}
    periods = {p for history in flows.values() for p in history if 330 <= date_span(*p) <= 380}
    signals = {}
    issuance_basis = None
    latest_end = max((p[1] for p in periods), default=None)
    periods_now = [p for p in periods if p[1] == latest_end]
    if len(periods_now) == 1 and date_span(latest_end, as_of) <= 550:
        p = periods_now[0]
        prev_end = (date.fromisoformat(p[0]) - timedelta(days=1)).isoformat()
        previous = [q for q in periods if q[1] == prev_end]
        q = previous[0] if len(previous) == 1 else None
        older_end = (date.fromisoformat(q[0]) - timedelta(days=1)).isoformat() if q else None
        def flow(name, when):
            v = flows[name].get(when)
            return v[0] if v is not None else None
        balance_tags = {"assets": ("Assets",), "ca": ("AssetsCurrent",), "cl": ("LiabilitiesCurrent",),
                        "debt": ("LongTermDebtNoncurrent", "LongTermDebt")}
        balances = {k: observations(gaap, v, "USD", as_of) for k, v in balance_tags.items()}
        def balance(name, end):
            v = balances[name].get(("", end))
            return v[0] if v and v[0] >= 0 else None
        def improving(key, current, prior):
            if current is not None and prior is not None:
                signals[key] = current > prior
        ni, cfo = flow("income", p), flow("cfo", p)
        assets_now, assets_prev, assets_older = (balance("assets", end) for end in (latest_end, prev_end, older_end))
        roa = _ratio(ni, assets_prev)
        if roa is not None:
            signals["roa_positive"] = roa > 0
        improving("roa_improving", roa, _ratio(flow("income", q), assets_older))
        if cfo is not None:
            signals["cfo_positive"] = cfo > 0
        improving("accrual_quality", cfo, ni)
        improving("margin_improving", _ratio(flow("gross", p), flow("revenue", p)),
                  _ratio(flow("gross", q), flow("revenue", q)))
        improving("turnover_improving", _ratio(flow("revenue", p), assets_prev),
                  _ratio(flow("revenue", q), assets_older))
        improving("liquidity_improving", _ratio(balance("ca", latest_end), balance("cl", latest_end)),
                  _ratio(balance("ca", prev_end), balance("cl", prev_end)))
        if None not in (assets_now, assets_prev, assets_older):
            improving("leverage_decreasing", _ratio(balance("debt", prev_end), (assets_prev + assets_older) / 2),
                      _ratio(balance("debt", latest_end), (assets_now + assets_prev) / 2))
        proceeds = flow("issue", p)
        if proceeds is not None and proceeds >= 0:
            signals["no_dilution"] = proceeds == 0
            issuance_basis = "reported_common_issuance_proceeds"
        else:
            shares = share_points(facts, as_of)
            if latest_end in shares and prev_end in shares:
                signals["no_dilution"] = shares[latest_end] <= shares[prev_end]
                issuance_basis = "net_shares_outstanding_proxy"
    score = sum(signals.values())
    return {"f_score": score if signals else None, "available_signals": len(signals), "signals": signals,
            "score_range": [score, score + 9 - len(signals)], "period_end": latest_end, "issuance_basis": issuance_basis}




ITEM_CODE = re.compile(r"(?<![\d.])\d\.\d\d(?![\d.])")
CURRENT_REPORTS = {"8-K", "8-K/A"}


def read_submissions(cik, root, as_of, days=180):
    if root is None:
        return None
    cik = sec_facts.cik_number(cik)
    folder = Path(root) / "submissions"
    try:
        data = json.loads((folder / f"CIK{cik}.json").read_bytes())
    except (OSError, ValueError):
        return None
    floor = (date.fromisoformat(as_of) - timedelta(days=days - 1)).isoformat()
    archives = data["_archives"] = {}
    for entry in data["filings"].get("files", []):
        if entry["filingFrom"] > as_of or entry["filingTo"] < floor:
            continue
        name = entry["name"]
        archives[name] = None
        if sec_facts.is_shard(cik, name):
            try:
                archives[name] = json.loads((folder / name).read_bytes())
            except (OSError, ValueError):
                pass
    return data


def indexed_filings(submissions, as_of, days):
    data = submissions or {}
    index = data.get("filings", {})
    archives = data.get("_archives", {})
    floor = (date.fromisoformat(as_of) - timedelta(days=days - 1)).isoformat()
    blocks = [index.get("recent"), *(archives.get(a["name"]) for a in index.get("files", [])
                                    if a["filingFrom"] <= as_of and a["filingTo"] >= floor)]
    complete, item_coverage = "_source_excerpt" not in data, True
    rows = []
    for block in blocks:
        if not block:
            complete = False
            continue
        columns = [block.get(key) for key in ("form", "filingDate", "accessionNumber")]
        if not all(isinstance(c, list) for c in columns) or len({len(c) for c in columns}) != 1:
            complete = False
            continue
        items = block.get("items")
        good_items = isinstance(items, list) and len(items) == len(columns[0])
        item_coverage &= good_items
        primary = block.get("primaryDocument") or []
        for i, (form, filed, acc) in enumerate(zip(*columns)):
            try:
                filed = sec_facts.iso_date(filed)
            except ValueError:
                complete = False
                continue
            if not floor <= filed <= as_of:
                continue
            if not isinstance(acc, str) or not sec_facts.ACCESSION.fullmatch(acc):
                complete = False
                continue
            raw = items[i] if good_items and isinstance(items[i], str) else ""
            rows.append(dict(form=form, filed=filed, accession=acc, items=set(ITEM_CODE.findall(raw)),
                             item_text=raw, primary=primary[i] if i < len(primary) else ""))
    return rows, complete, item_coverage


def filings(submissions, as_of, days=180):
    rows, _, _ = indexed_filings(submissions, as_of, days)
    found = {}
    for row in rows:
        if row["form"] in CURRENT_REPORTS:
            prior = found.get(row["accession"])
            if prior:
                row["items"].update(prior["items"])
                row["primary"] = row["primary"] or prior["primary"]
            found[row["accession"]] = row
    return sorted(found.values(), key=lambda row: (row["filed"], row["accession"]), reverse=True)


def scan_dilution_filings(submissions_json, as_of, lookback_days=180, *, shares_date=None):
    if lookback_days < 1:
        raise ValueError("dilution lookback must be positive")
    rows, checked, items_checked = indexed_filings(submissions_json, as_of, lookback_days)
    hits, listing, unknown = {}, {}, set()
    for row in rows:
        filed, acc, form, items = (row[k] for k in ("filed", "accession", "form", "items"))
        key = (filed, acc)
        detail = dict(filed=filed, accession=acc, form=form)
        if form in DILUTION_FORMS:
            hits[key] = dict(detail, kind="registration_or_prospectus")
        elif form in CURRENT_REPORTS:
            if not row["item_text"].strip():
                unknown.add(key)
            if "3.01" in items:
                listing[key] = dict(detail, item="3.01")
            if "3.02" in items:
                hits[key] = dict(detail, kind="unregistered_equity_sales_item_3_02")
    observed = [hits[key] for key in sorted(hits, reverse=True)]
    sales = [r for r in observed if r["kind"] == "unregistered_equity_sales_item_3_02"]
    unknown.difference_update((r["filed"], r["accession"]) for r in sales)
    complete = checked and not unknown
    items_checked = bool(items_checked and complete)
    return dict(count=len(observed) if complete else None, observed_count=len(observed), checked=checked,
                registration_prospectus_count=len(observed)-len(sales) if checked else None,
                item_3_02_count=len(sales) if items_checked else None, item_3_02_checked=items_checked,
                item_3_02_filings=sales, item_3_02_filed_after_share_count=[r for r in sales if shares_date and r["filed"] > shares_date],
                unknown_8k_item_rows=len(unknown), item_3_01_listing_notices=[listing[key] for key in sorted(listing, reverse=True)],
                shares_observed=shares_date, filings=observed[:10],
                **{"from": (date.fromisoformat(as_of) - timedelta(days=lookback_days-1)).isoformat(),
                   "through": as_of, "unit": "filings", "count_basis": "dated registration, prospectus and 8-K Item 3.02"})


def post_period_changes(candidate, facts, period, as_of):
    if not period:
        return [], []
    warnings, details = [], []
    split_dates = candidate.get("split_dates") or []
    if isinstance(split_dates, str):
        split_dates = [value.strip() for value in split_dates.split(",") if value.strip()]
    for day in sorted(set(split_dates)):
        if period < day <= as_of:
            warnings.append(f"post_period_split_review({day})")
            details.append({"type": "reported_split", "date": day})
    # Compare like with like within each independent share-count series. A round
    # trip between intermediate disclosures must still trigger investigation.
    for taxonomy, tag in (("dei", "EntityCommonStockSharesOutstanding"), ("us-gaap", "CommonStockSharesOutstanding")):
        points = observations(facts.get(taxonomy, {}), (tag,), "shares", as_of)
        shares = {day: point[0] for (_, day), point in points.items() if point[0] > 0}
        before = max((day for day in shares if day <= period), default=None)
        after = sorted(day for day in shares if day > period)
        comparisons = list(zip(after, after[1:]))
        if before and date_span(before, period) <= 100:
            comparisons.extend((before, day) for day in after)
        for earlier, later in comparisons:
            change = shares[later] / shares[earlier] - 1
            if abs(change) >= Decimal("0.20"):
                warning = f"post_period_share_change_review({earlier},{later})"
                if warning not in warnings:
                    warnings.append(warning)
                details.append({"type": "outstanding_share_change", "tag": tag, "earlier": earlier,
                                "later": later, "before": str(shares[earlier]), "after": str(shares[later]),
                                "change": str(change)})
    return warnings, details


def evaluate_candidate(
    candidate,
    facts_json,
    submissions_json,
    as_of,
    *,
    min_runway_months=12.0,
    min_f_score=3,
    dilution_lookback_days=180,
):
    """Run all Layer 3 trap checks on one candidate."""
    cik = sec_facts.cik_number(candidate["cik"])
    if facts_json and sec_facts.cik_number(facts_json.get("cik", cik)) != cik:
        facts_json = None
    if submissions_json and sec_facts.cik_number(submissions_json.get("cik", cik)) != cik:
        submissions_json = None
    runway = compute_cash_runway(facts_json, as_of)
    sector = apply_runway(as_of_fields(candidate, as_of), runway, cik)
    piotroski = compute_piotroski_f_score(facts_json, as_of)
    dilution = scan_dilution_filings(submissions_json, as_of, lookback_days=dilution_lookback_days,
                                     shares_date=candidate.get("shares_date"))
    flags = list(candidate.get("flags", []))
    months = runway["runway_months"]
    if months is not None and months < min_runway_months:
        flags.append(f"low_cash_runway({months}m<{min_runway_months}m)")
    if runway["annualized_fcf_usd"] is None or runway["status"] == "unknown_cash_balance":
        flags.append("incomplete_cashflow_or_balance")
    if candidate.get("period_end") and runway["period_end"] and runway["period_end"] < candidate["period_end"]:
        flags.append("cashflow_older_than_valuation_statement")
    lower, upper = piotroski["score_range"]
    if upper < min_f_score:
        flags.append(f"weak_f_score({lower}/{piotroski['available_signals']})")
    elif lower < min_f_score:
        flags.append("insufficient_f_score_signals")
    count = dilution["observed_count"]
    if count:
        flags.append(f"recent_dilution_filings({count})")
    risk_flags = {"item_3_02_filings": "unregistered_equity_sale_disclosure_review",
                  "item_3_02_filed_after_share_count": "item_3_02_filed_after_market_cap_share_observation",
                  "item_3_01_listing_notices": "listing_compliance_or_transfer_item_3_01_verify_current_status",
                  "unknown_8k_item_rows": "unknown_items_for_recent_8k"}
    flags.extend(flag for key, flag in risk_flags.items() if dilution[key])
    if not dilution["checked"]:
        flags.append("dilution_filing_coverage_incomplete")
    period = candidate.get("period_end") or runway["period_end"]
    share_flags, changes = post_period_changes(candidate, (facts_json or {}).get("facts", {}), period, as_of)
    flags.extend(share_flags)
    high_risk = months is not None and ((months < 6 and runway["status"] == "burning_cash") or
                                        (months < min_runway_months and count))
    verdict = "trap_flagged" if high_risk else "caution" if flags else "pass"
    return {**candidate, **sector, "hit_routes": candidate.get("hit_routes", []), "leads_to_check": candidate.get("leads_to_check", []),
            "tier_3_status": verdict, "flags": flags, "cash_runway": runway, "piotroski": piotroski, "dilution": dilution,
            "runway_months": months, "f_score": piotroski["f_score"], "dilution_count": dilution["count"],
            "post_period_share_events": changes}


def _load_sec_pair(cik, snapshots_dir, *, as_of):
    if snapshots_dir is None:
        return None, None
    path = Path(snapshots_dir) / "companyfacts" / f"CIK{sec_facts.cik_number(cik)}.json"
    try:
        facts = json.loads(path.read_bytes(), parse_float=Decimal)
    except (OSError, ValueError):
        facts = None
    return facts, read_submissions(cik, snapshots_dir, as_of)


def trap_report(report, snapshots):
    as_of = report["as_of_eod"]
    rows = [evaluate_candidate(row, *_load_sec_pair(row["cik"], snapshots, as_of=as_of), as_of)
            for row in report["trap_filter_inputs"]]
    return dict(schema="us_smallcap_tier3_trap_filter_v1", as_of_eod=as_of, source_report=INPUTS[1],
                thresholds=dict(min_runway_months=12, min_f_score=3, dilution_lookback_days=180),
                candidate_count=len(rows), status_counts=dict(Counter(row["tier_3_status"] for row in rows)),
                candidates=rows)


# Reported balance-sheet valuation
INTANGIBLE_TAGS = ("Goodwill", "IntangibleAssetsNetExcludingGoodwill", "IntangibleAssetsNetIncludingGoodwill",
                   "FiniteLivedIntangibleAssetsNet", "IndefiniteLivedIntangibleAssetsExcludingGoodwill")
CURRENT_NONINTANGIBLES = (CASH, INVESTMENTS[0], RECEIVABLES[0], INVENTORY)
PPE = "PropertyPlantAndEquipmentNet"
TAGS = ("Assets", "AssetsNoncurrent", "Liabilities", "LiabilitiesCurrent", "LiabilitiesNoncurrent", "AssetsCurrent", "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "PreferredStockLiquidationPreference",
        "PreferredStockValue", "MinorityInterest", "RedeemableNoncontrollingInterestEquityCarryingAmount",
        *INTANGIBLE_TAGS, *CURRENT_NONINTANGIBLES, PPE)


def usd_balances(companyfacts, filing, *, tags=TAGS):
    gaap = companyfacts.get("facts", {}).get("us-gaap", {})
    values, conflicting = {}, []
    for tag in tags:
        distinct = sec_facts.instant_values(gaap.get(tag, {}).get("units", {}).get("USD", []), filing)
        if len(distinct) == 1 and next(iter(distinct)).is_finite():
            values[tag] = distinct.pop()
        elif distinct:
            conflicting.append(tag)
    return values, conflicting


def ratio(cap, denominator):
    return str(cap / denominator) if denominator is not None and denominator > 0 else None


def reconciled_total(values, unusable, total, first, second, flags):
    if any(tag in unusable for tag in (total, first, second)):
        return None, None
    reported, left, right = (values.get(tag) for tag in (total, first, second))
    if reported is not None:
        stated_parts = [part for part in (left, right) if part is not None]
        if any(part > reported for part in stated_parts) or (len(stated_parts) == 2 and left + right != reported):
            flags.append("inconsistent_components_" + total)
            return None, None
        return reported, total
    if left is not None and right is not None:
        return left + right, first + "_plus_" + second
    return None, None


def intangible_deduction(values, unusable, flags):
    total = "IntangibleAssetsNetIncludingGoodwill"
    other = "IntangibleAssetsNetExcludingGoodwill"
    finite = "FiniteLivedIntangibleAssetsNet"
    indefinite = "IndefiniteLivedIntangibleAssetsExcludingGoodwill"
    if unusable.intersection((total, other, finite, indefinite, "Goodwill")):
        return None, None, None

    other_value, other_basis = reconciled_total(values, unusable, other, finite, indefinite, flags)
    if other in values and other_value is None:  # reported subtotal contradicts its components
        return None, None, None
    parts = {}
    if "Goodwill" in values:
        parts["Goodwill"] = values["Goodwill"]
    if other_value is not None:
        parts[other_basis] = other_value
    else:
        parts.update((tag, values[tag]) for tag in (finite, indefinite) if tag in values)

    known = sum(parts.values()) if parts else None
    complete = "Goodwill" in parts and other_value is not None
    if total in values:
        reported = values[total]
        if known is not None and (known > reported or (complete and known != reported)):
            flags.append("inconsistent_components_" + total)
            return None, None, None
        return reported, reported, total
    return known if complete else None, known, "_plus_".join(parts) or None


def rounding_allowance(amount):
    """Half the coarsest decimal unit compatible with this nonnegative companyfacts value."""
    if not amount:
        return Decimal(0)
    digits = amount.as_tuple()
    exponent = digits.exponent
    for digit in reversed(digits.digits):
        if digit:
            break
        exponent += 1
    return Decimal((0, (5,), exponent - 1))


def intangible_ceiling(values, unusable, assets, assets_basis, exact, minimum, basis, flags):
    """Bound reported goodwill and other intangibles using only disjoint, net carrying amounts."""
    relevant = (*INTANGIBLE_TAGS, "Assets", "AssetsCurrent", "AssetsNoncurrent", *CURRENT_NONINTANGIBLES, PPE)
    if unusable.intersection(relevant) or any("inconsistent_components_" + tag in flags for tag in relevant):
        return None, None, "conflicting_inputs", None

    # Current assets can contain a disposal group with goodwill (ASC 350-20-50-5).
    # Only remove individually identified nonintangibles. Never stack a subtotal and its children,
    # use gross PP&E, or deduct all current assets from total assets.
    current = values.get("AssetsCurrent")
    noncurrent = values.get("AssetsNoncurrent")
    if assets is not None and current is not None:
        noncurrent = assets - current
    components = {tag: values[tag] for tag in CURRENT_NONINTANGIBLES if tag in values}
    ppe = values.get(PPE)
    if ppe is not None:
        components[PPE] = ppe
    # Companyfacts omits iXBRL decimals. Check directly disclosed intangibles against the
    # original carrying amounts as before; a rounding allowance must never create a P/TBV hit.
    allowances = {tag: rounding_allowance(amount) for tag, amount in components.items()}
    effective = {tag: max(Decimal(0), amount - allowances[tag]) for tag, amount in components.items()}
    checked_amounts = components if exact is not None else effective
    current_sum = sum(checked_amounts[tag] for tag in CURRENT_NONINTANGIBLES if tag in checked_amounts)
    residual = assets - sum(checked_amounts.values()) if assets is not None else None
    if ((current is not None and current_sum > current)
            or (noncurrent is not None and checked_amounts.get(PPE, 0) > noncurrent)
            or (residual is not None and (residual < 0 or (minimum is not None and minimum > residual)))):
        flags.append("inconsistent_components_intangible_asset_bounds")
        return None, None, "conflicting_inputs", None
    if exact is not None:
        return exact, basis, "exact", None
    if residual is None:
        return None, None, "lower_only" if minimum is not None else "unknown", None
    audit = {
        "basis": "reported_total_assets_less_component_minima_half_coarsest_decimal_unit",
        "reported_assets_usd": str(assets),
        "rounding_allowance_usd": format(sum(allowances.values(), Decimal(0)), "f"),
        "effective_deduction_usd": format(sum(effective.values(), Decimal(0)), "f"),
        "components": {tag: {"reported_usd": format(amount, "f"), "rounding_allowance_usd": format(allowances[tag], "f"),
                             "effective_deduction_usd": format(effective[tag], "f")} for tag, amount in components.items()},
    }
    deducted = [tag for tag, amount in components.items() if amount > 0]
    if deducted:
        return residual, "_minus_".join([assets_basis, *deducted]), "asset_residual", audit
    return assets, assets_basis, "assets_only", audit


def bounded_ratio(amount, equity, rounding):
    if amount is None or equity is None or equity <= 0:
        return None
    with localcontext() as context:
        context.rounding = rounding
        return str(amount / equity)


def evaluate(row, as_of, snapshots_dir, max_age_days=180):
    keys = ("symbol cik issuer_name size_band as_traded_close shares shares_date split_dates "
            "cap_calculation_basis estimate_note").split()
    result = {key: row.get(key) for key in keys}
    result.update(as_of_fields(row, as_of), market_cap_usd=row.get("market_cap", row.get("market_cap_usd")),
                  status="insufficient", tbv_exact=False, hit_routes=[], flags=[], valuation_notes=[])
    try:
        cik = result["cik"] = sec_facts.cik_number(row["cik"])
        cap = finite_decimal(result["market_cap_usd"])
        if cap is None or cap <= 0 or row.get("currency", "USD") != "USD":
            raise ValueError("market cap must be positive USD")
        if any(row.get(k, as_of) != as_of for k in ("price_date", "universe_date")):
            raise ValueError("market-cap snapshot differs from scan date")
        result["size_band"] = result["size_band"] or ("nano" if cap < 50000000 else "micro" if cap < 300000000 else "small")
        filename = f"CIK{cik}.json"
        root, sources = Path(snapshots_dir), sec_facts.Sources(None)
        filing = sec_facts.select_filing(sources, cik, sec_facts.iso_date(as_of), None, None, root / "submissions" / filename)
        end, filed, acc, form = filing
        result.update(period_end=end, filed=filed, accession=acc, form=form, filing_url=sec_facts.filing_index(cik, acc))
        if date_span(end, as_of) > max_age_days + 1:
            raise ValueError("stale balance sheet")
        facts = sources.read("", root / "companyfacts" / filename)
        if sec_facts.cik_number(facts["cik"]) != cik:
            raise ValueError("wrong companyfacts CIK")
        result["issuer_name"] = result["issuer_name"] or facts.get("entityName")
        value_book(result, cap, *usd_balances(facts, filing))
    except (ValueError, OSError, TypeError, KeyError, ArithmeticError) as exc:
        result["reason"] = str(exc)
    return result


EQUITY = "StockholdersEquity"
CONSOLIDATED = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
SENIOR_TAGS = ("PreferredStockLiquidationPreference", "PreferredStockValue", "MinorityInterest",
               "RedeemableNoncontrollingInterestEquityCarryingAmount")


def value_book(result, cap, values, conflicts):
    flags = result["flags"]
    unusable = set(conflicts)
    flags.extend("conflicting_" + tag for tag in conflicts)
    for tag, amount in list(values.items()):
        if amount < 0 and tag not in {EQUITY, CONSOLIDATED, "MinorityInterest"}:
            unusable.add(tag)
            flags.append("invalid_negative_" + tag)
            values.pop(tag)
    result["value_inputs_usd"] = {k:str(v) for k,v in values.items()}
    assets, asset_basis = reconciled_total(values, unusable, "Assets", "AssetsCurrent", "AssetsNoncurrent", flags)
    debt, debt_basis = reconciled_total(values, unusable, "Liabilities", "LiabilitiesCurrent", "LiabilitiesNoncurrent", flags)
    current, equity = values.get("AssetsCurrent"), values.get(EQUITY)
    parent = equity
    equity_basis = EQUITY if parent is not None else None
    if parent is None and EQUITY not in unusable and None not in (assets, debt):
        equity, equity_basis = assets - debt, "Assets_minus_Liabilities"
        flags.append("residual_equity_may_include_noncontrolling_interests")
    flags.extend("review_" + tag for tag in SENIOR_TAGS if values.get(tag, 0) > 0)
    if parent is not None and CONSOLIDATED in values and values[CONSOLIDATED] != parent:
        flags.append("parent_and_consolidated_equity_differ")

    exact, minimum, basis = intangible_deduction(values, unusable, flags)
    upper, upper_basis, state, audit = intangible_ceiling(values, unusable, assets, asset_basis, exact, minimum, basis, flags)
    if state == "conflicting_inputs":
        exact = minimum = basis = None
    elif parent is None:
        state = "missing_equity" if equity is None else "unverified_equity"
    elif parent <= 0:
        state = "nonpositive_equity"
    ncav = current - debt if None not in (current, debt) else None
    tbv = equity - exact if None not in (equity, exact) else None
    tbv_upper = equity - minimum if None not in (equity, minimum) else None
    if tbv_upper is None and equity is not None and equity <= 0:
        tbv_upper, basis = equity, "nonnegative_intangible_assets"
    if tbv_upper is not None and tbv_upper <= 0:
        flags.append("nonpositive_tangible_book_value_upper_bound")
    if tbv is None and equity is not None:
        result["valuation_notes"].append("intangible_breakdown_incomplete")
    leverage = ratio(debt, assets) if debt is not None else None
    amounts = dict(ncav_usd=ncav, book_value_usd=equity, tangible_book_value_usd=tbv,
                   tangible_book_value_upper_bound_usd=tbv_upper, intangibles_lower_bound_usd=minimum,
                   intangibles_upper_bound_usd=upper)
    result.update({k: str(v) if v is not None else None for k,v in amounts.items()})
    result.update(assets_basis=asset_basis, liabilities_basis=debt_basis, book_value_basis=equity_basis,
                  intangibles_basis=basis if exact is not None else None, intangibles_bound_basis=basis,
                  intangibles_upper_bound_basis=upper_basis, intangibles_residual_audit=audit,
                  intangibles_to_equity_status=state,
                  intangibles_lower_to_equity=bounded_ratio(minimum, parent, ROUND_FLOOR),
                  intangibles_upper_to_equity=bounded_ratio(upper, parent, ROUND_CEILING),
                  p_to_ncav=ratio(cap, ncav), p_to_b=ratio(cap, equity), p_to_tbv=ratio(cap, tbv),
                  tbv_exact=tbv is not None, liabilities_to_assets=leverage,
                  ncav_at_two_thirds=None if ncav is None else 3*cap <= 2*ncav,
                  below_book_value=None if equity is None else cap < equity,
                  below_tangible_book_value=bound_hit(cap, tbv, tbv_upper, 1))
    book_hit = None
    if equity is not None:
        if 100*cap >= 85*equity:
            book_hit = False
        elif leverage is not None:
            book_hit = 10*debt < 6*assets
    matches = dict(ncav=None if ncav is None else cap <= ncav,
                   tbv=bound_hit(100*cap, tbv, tbv_upper, 85), book_value=book_hit)
    hits = [name for name, hit in matches.items() if hit]
    result.update(route_matches=matches, hit_routes=hits,
                  status="hit" if hits else "insufficient" if None in matches.values() else "not_matched")


def bound_hit(price, exact, upper, scale):
    if exact is not None:
        return price < scale * exact
    if upper is not None and price >= scale * upper:
        return False
    return None


def screen_universe(rows, as_of, snapshots_dir, *, max_age_days=180):
    if max_age_days < 0:
        raise ValueError("max_age_days must be nonnegative")
    results = [evaluate(row, as_of, snapshots_dir, max_age_days) for row in rows]
    return {"schema": "us_book_value_screen_v1", "as_of_eod": as_of, "max_age_days": max_age_days,
            "results": results, "candidates": [row for row in results if row["status"] == "hit"],
            "counts": dict(Counter(row["status"] for row in results))}


# Current reports and quarter comparisons
ITEMS = {"2.01": "收购或处置", "2.02": "业绩更新", "3.01": "上市资格", "3.02": "未注册股权出售", "5.02": "高管／董事变动"}
HEADING = re.compile(r"^Item\s+(\d\.\d{2})\.?(?!\d)\s*", re.I | re.M)
SALE = re.compile(
    r"\b(?:sale of|sold|divestiture|disposition of|agreed to sell|agreement to sell|will sell)\b", re.I)
CLOSED_SALE = re.compile(
    r"\b(?:completed|closed|consummated) (?:the |its |our )?(?:previously announced )?"
    r"(?:asset )?(?:sale|divestiture|disposition)\b|"
    r"\b(?:we|the company|the registrant|it) (?:has |had )?sold\b", re.I)
LIQUIDATION = re.compile(r"\b(?:plan of (?:complete )?liquidation|liquidating distribution|liquidation distribution|"
                         r"liquidation of (?:its|the|our) (?:assets|business|operations)|liquidation\b(?! preference| value)|"
                         r"wind[ -]down|winding down)\b", re.I)
BUY = re.compile(r"\b(?:acquired|acquisition of|completed (?:its|the) acquisition|purchased all of the)\b", re.I)
BUY_COUNTERPARTY = re.compile(
    r"\b(?:seller|sellers) (?:has |have )?sold\b|\bsale of\b.{0,120}\bto (?:the (?:company|registrant|buyer)|us)\b",
    re.I)
DISPOSAL_KINDS = {"asset_sale_completed", "asset_sale_or_liquidation_pending"}


def event_direction(text):
    """Classify issuer-side transaction prose, retaining ambiguity for manual review."""
    text = re.sub(r"^(?:Completion of Acquisition or Disposition of Assets|"
                  r"Entry into a Material Definitive Agreement)\.?\s*", "", text or "", flags=re.I)
    purchase = BUY.search(text)
    proceeds = " ".join(sentence for sentence in re.split(r"(?<=[.!?])\s+", text)
                        if not BUY_COUNTERPARTY.search(sentence))
    sale, liquidation = SALE.search(proceeds), LIQUIDATION.search(proceeds)
    if purchase and (sale or liquidation):
        return "mixed_mna_event_review", "收购及出售／清算", sale or liquidation
    if purchase:
        return "acquisition", "收购", purchase
    if liquidation:
        return "asset_sale_or_liquidation_pending", "清算", liquidation
    if sale:
        state = "asset_sale_completed" if CLOSED_SALE.search(proceeds) else "asset_sale_or_liquidation_pending"
        return state, "出售／剥离", sale
    return "unclassified_mna_event_review", "方向待核", None


SIGNAL = {
    "2.02": re.compile(r"\b(?:issued|announced|reported|released)\b", re.I),
    "3.01": re.compile(r"\b(?:received|determined|delist\w*|deficien\w*)\b", re.I),
    "3.02": re.compile(r"\b(?:issued|agreed|sold|entered)\b", re.I),
    "5.02": re.compile(r"\b(?:appointed|resigned|retiring|retired|elected|terminated|effective)\b", re.I),
}
DOC_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.(?:htm|html|txt)\Z", re.I)
MAX_BYTES = 12 * 1024 * 1024


def sections(raw):
    body = "\n".join(sec_facts.filing_text(raw))
    matches = list(HEADING.finditer(body))
    found = {}
    for i, match in enumerate(matches):
        text = re.sub(r"\s+", " ", body[match.end():matches[i+1].start() if i+1 < len(matches) else len(body)]).strip()
        key = match.group(1)
        if len(text) > len(found.get(key, "")):
            found[key] = text
    return found


class Originals:
    """Throttle SEC originals and stop fetching after denial or rate limiting."""
    def __init__(self, cache, user_agent=None):
        self.cache = cache
        self.user_agent = sec_facts.contact(user_agent) if user_agent else None
        self.last_request = 0.0
        self.blocked = False

    def read(self, path, url):
        from sync_sec_bulk import request, atomic_output
        if path.is_file():
            return path.read_bytes()
        if not self.user_agent or self.blocked:
            return None
        time.sleep(max(0, .3 - (time.monotonic()-self.last_request)))
        self.last_request = time.monotonic()
        try:
            with request(url, self.user_agent) as response:
                raw = response.read(MAX_BYTES + 1)
            if raw and len(raw) <= MAX_BYTES and b"Your Request Originates from an Undeclared Automated Tool" not in raw:
                with atomic_output(path) as out:
                    out.write(raw)
                return raw
        except HTTPError as exc:
            self.blocked = exc.code in {403, 429}
        except OSError:
            pass
        return None

    def event(self, cik, row):
        acc, name = row["accession"], row["primary"]
        base = sec_facts.filing_base(cik, acc)
        valid = bool(name and DOC_NAME.fullmatch(name))
        raw = self.read(self.cache / acc / name, base + name) if valid else None
        parsed = sections(raw) if raw else {}
        entries = []
        items = sorted(row["items"] & ITEMS.keys())
        word_limit = 24 // max(1, len(items))
        for item in items:
            paragraph = parsed.get(item)
            # Some 2.01 notices explicitly incorporate the substantive deal terms under 1.01.
            if item == "2.01" and paragraph and "incorporated by reference" in paragraph.lower():
                related = re.search(r"\bItem\s+(\d\.\d{2})\b", paragraph, re.I)
                if related and related.group(1) != item and related.group(1) in parsed:
                    paragraph = parsed[related.group(1)]
            direction, label, match = event_direction(paragraph) if item == "2.01" else (
                None, ITEMS[item], SIGNAL[item].search(paragraph or ""))
            # Locate the matched wording within the original paragraph for the short quotation.
            needle = match.group() if match else ""
            offset = (paragraph or "").lower().find(needle.lower())
            start = len(paragraph[:offset].split()) if paragraph and offset >= 0 else 0
            excerpt = " ".join(paragraph.split()[start:start + word_limit]) if paragraph else None
            entries.append(dict(item=item, filed=row["filed"], text=excerpt, direction=direction, label=label,
                                url=base + (name if valid else acc + "-index.htm"), accession=acc))
        return entries


def quarter_changes(row, facts, submissions, as_of):
    if not facts or not submissions:
        return []
    previous_end = (date.fromisoformat(row["period_end"]) - timedelta(days=1)).isoformat()
    eligible = [f for f in sec_facts.filing_rows(submissions["filings"]["recent"], as_of, None, None)
                if f[0] <= previous_end]
    if not eligible:
        return []
    prior = max(eligible)
    now = tuple(row[k] for k in ("period_end", "filed", "accession", "form"))
    old, _ = usd_balances(facts, prior)
    current, _ = usd_balances(facts, now)
    fields = (("现金", CASH), ("流动资产", "AssetsCurrent"),
              ("总负债", "Liabilities"), ("股东权益", "StockholdersEquity"))
    changes = [(label, old[key], current[key]) for label, key in fields if key in old and key in current]
    acc = prior[2]
    link = f"https://www.sec.gov/Archives/edgar/data/{int(row['cik'])}/{acc.replace('-', '')}/{acc}-index.htm"
    return (prior[0], link, changes)


# Reconcile the three dated inputs before creating a version 1 worksheet.
INPUTS = ("universe.csv", "smallcap_report.json", "tier3_filtered.json")


def agree(label, left, right):
    if left != right:
        raise ValueError(f"inconsistent {label}")


def load_scan(scan_dir):
    raw, layer2, layer3 = ((scan_dir / name).read_bytes() for name in INPUTS)
    l2, l3 = (json.loads(data, object_pairs_hook=screen.unique_object) for data in (layer2, layer3))
    hashes = {name: hashlib.sha256(blob).hexdigest() for name, blob in zip(INPUTS, (raw, layer2, layer3))}
    as_of = sec_facts.iso_date(l2["as_of_eod"])
    agree("third-layer cutoff", l3["as_of_eod"], as_of)
    agree("valuation cutoff", l2["book_value_screen"]["as_of_eod"], as_of)
    agree("universe digest", l2["universe_sha256"], hashes[INPUTS[0]])
    agree("third-layer source", l3["source_report"], INPUTS[1])
    if "source_report_sha256" in l3:
        agree("third-layer source_report_sha256", l3["source_report_sha256"], hashes[INPUTS[1]])
    return l2, l3, list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)), hashes


def source(url, kind, observed, available, locator):
    entry = dict(kind=kind, observed=observed, available=available, locator=locator, url=url)
    link = urlsplit(url)
    if link.scheme == "https" and link.hostname:
        return entry
    path = Path(unquote(link.path))
    if link.scheme != "file" or link.netloc or not path.is_absolute():
        raise ValueError(f"{kind}: invalid evidence URL")
    root = Path(__file__).resolve().parents[1]
    path = path.resolve(strict=True)
    return dict(entry, url="archive:" + path.relative_to(root if root in path.parents else path.parent).as_posix(),
                sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def fact(value, unit, src):
    return {"v": str(screen.number(value)), "unit": unit, "src": src} if value is not None else None


def stock_class_review(row, tier, linked):
    flags = tier.get("flags", [])
    markers = ("share_", "shares_", "class", "split", "equity_sale", "issuance", "financing", "dilution", "repurchase")
    risk = [flag for flag in flags if any(term in flag.lower() for term in markers)]
    dilution = tier.get("dilution") or {}
    events = tier.get("post_period_share_events") or []
    sales = dilution.get("item_3_02_filed_after_share_count", [])
    covered = dilution.get("checked") and dilution.get("item_3_02_checked") and not dilution.get("unknown_8k_item_rows")
    single = len(linked) == 1 and row.get("cap_calculation_basis") == "single_common_class_shares_x_close"
    verified = bool(single and covered and not (risk or events or sales))
    notes = [f"核对 {row['shares_date']} 后各股类股数及融资。", "核对优先清偿额和外部股东索偿。"]
    if not single:
        notes.append("核实全部普通股经济类别：" + "、".join(linked))
    if not covered:
        notes.append("融资或 8-K 索引覆盖不足。")
    notes.extend(f"期后股本事件 {event}" for event in events + sales)
    notes.extend(flags)
    return verified, notes


def make_issuer(row, record, book, tier, as_of, linked, max_age):
    sym = row["symbol"]
    cik = sec_facts.cik_number(row["cik"])
    for part in (record, book, tier):
        agree(sym + " CIK", cik, sec_facts.cik_number(part["cik"]))
    agree(sym + " scope", record["eligibility"], "in_scope")
    for key in ("universe_date", "price_date"):
        agree(sym + " " + key, row[key], as_of)
    agree(sym + " currency", row["currency"], "USD")
    for key in ("period_end", "filed", "accession", "filing_url", "value_inputs_usd", "liabilities_basis",
                "ncav_usd", "shares", "shares_date", "as_traded_close", "market_cap_usd"):
        agree(sym + " " + key, tier.get(key), book.get(key))
    for key in ("shares", "as_traded_close", "shares_date"):
        agree(sym + " " + key, book[key], row[key])
    for key in ("market_cap", "cap_source", "price_date", "cap_basis", "shares_date", "shares_source"):
        if key in record["market"]:
            agree(sym + " " + key, record["market"][key], row[key])
    cap, shares, close = (screen.number(row[k]) for k in ("market_cap", "shares", "as_traded_close"))
    if min(cap, shares, close) <= 0 or row["cap_basis"] != "all_common_classes_raw_close":
        raise ValueError(f"{sym}: invalid raw close/share evidence")
    agree(sym + " market cap", cap, screen.number(book["market_cap_usd"]))
    single = len(linked) == 1 and row["cap_calculation_basis"] == "single_common_class_shares_x_close"
    if single:
        agree(sym + " shares × close", cap, shares * close)
    if (not sec_facts.ACCESSION.fullmatch(book.get("accession") or "") or book.get("form") not in sec_facts.FORMS):
        raise ValueError(f"{sym}: missing eligible 10-K/10-Q")
    day = sec_facts.iso_date
    end, filed, obs, pub = map(day, (book["period_end"], book["filed"], row["shares_date"], row["shares_filed"]))
    if not (end <= filed <= as_of and obs <= pub <= as_of):
        raise ValueError(f"{sym}: source dates outside cutoff")
    if (date.fromisoformat(as_of) - date.fromisoformat(end)).days > max_age:
        raise ValueError(f"{sym}: statement older than {max_age} days")
    sources = {"shares": source(row["shares_source"], "filing", obs, pub, "已披露普通股股数"),
               "close": source(row["cap_source"], "raw_close", as_of, as_of, "估值日未复权常规收盘价")}
    quote = urlsplit(row["cap_source"])
    if quote.scheme == "file" and quote.path.endswith(".json"):
        from build_universe import confirmed_quote
        chart = json.loads(Path(unquote(quote.path)).read_bytes())
        if "chart" in chart:
            agree(sym + " cached close", close, screen.number(confirmed_quote(chart, as_of, sym)["close"]))
    for sid, tag in (("current-assets", "AssetsCurrent"), ("total-liabilities", book["liabilities_basis"])):
        sources[sid] = source(book["filing_url"], "filing", end, filed, f"{book['accession']} · {tag or '待核'}")
    current, total = book["value_inputs_usd"].get("AssetsCurrent"), reported_liabilities(book)
    if current is not None and total is not None:
        agree(sym + " reported NCAV", Decimal(current) - total, Decimal(book["ncav_usd"]))
    verified, notes = stock_class_review(row, tier, linked)
    return dict(id=f"{sym} / CIK {cik}", symbol=sym, cik=cik, issuer_name=book.get("issuer_name"), currency="USD",
                period_end=end, sources=sources, all_common_classes=verified, review="not_human_verified", open_items=notes,
                equity=[{"id": code, "shares": fact(shares, "shares", "shares") if single else None,
                         "close": fact(close, "USD/share", "close") if code == sym else None} for code in linked],
                routes={"ncav": dict(basis="consolidated", current_assets=fact(current, "USD", "current-assets"),
                                     total_liabilities=fact(total, "USD", "total-liabilities"), preferred=None,
                                     outside_interests=None, open_items=notes.copy()),
                        "asset": dict(basis="consolidated", open_items=notes.copy())})


def export(scan_dir, scan_data, symbols, snapshots=None):
    l2, l3, rows, hashes = scan_data
    root = snapshot_path(scan_dir, l2, snapshots)
    def index(items):
        result = {row["symbol"]: row for row in items}
        if len(result) != len(items):
            raise ValueError("duplicate ticker in scan input")
        return result
    universe, records, books, tiers = map(index, (rows, l2["results"], l2["book_value_screen"]["results"], l3["candidates"]))
    max_age = l2["book_value_screen"]["max_age_days"]
    issuers, seen = [], set()
    for sym in symbols:
        row, book, tier = universe[sym], books[sym], tiers[sym]
        cik = sec_facts.cik_number(row["cik"])
        if cik in seen:
            raise ValueError(f"{sym}: multiple requested classes")
        seen.add(cik)
        linked = [code for code, u in universe.items() if sec_facts.cik_number(u["cik"]) == cik]
        issuer = make_issuer(row, records[sym], book, tier, l2["as_of_eod"], linked, max_age)
        fill(issuer, book, tier, l2["as_of_eod"], root)
        issuers.append(issuer)
    return dict(version=1, as_of=l2["as_of_eod"], min_discount="0.30", max_age_days=max_age, source_sha256=hashes,
                issuers=issuers)


# Automatic asset recovery
ZERO = Decimal(0)
RATES = {
    "cash_and_short_term_investments": ("1", ".95"),
    "receivables": (".75", ".50"),
    "inventory": (".50", ".25"),
    "other_current_assets": (".30", ".10"),
    "property_plant_equipment": (".40", ".20"),
    "intangibles": ("0", "0"),
    "other_noncurrent_assets": ("0", "0"),
}


def snapshot_path(scan_dir, report, override=None):
    if override is not None:
        return Path(override)
    extraction = report.get("sec_extraction") or {}
    generation = extraction.get("generation")
    if generation and Path(generation).name == generation:
        path = scan_dir.parent / "_sec_bulk" / "generations" / generation / "snapshots"
        if path.is_dir():
            return path
    return Path(extraction["snapshots_dir"]) if extraction.get("snapshots_dir") else None


def supplement_balances(book, facts):
    values = {k: Decimal(v) for k, v in book["value_inputs_usd"].items()}
    if facts:
        filing = tuple(book[k] for k in ("period_end", "filed", "accession", "form"))
        extra, _ = usd_balances(facts, filing, tags=(*INVESTMENTS, *RECEIVABLES))
        values.update((k, v) for k, v in extra.items() if k not in values and v >= 0)
    return values


def values_for(book, root, as_of):
    facts = None
    if root is not None:
        cik = sec_facts.cik_number(book["cik"])
        path = root / "companyfacts" / f"CIK{cik}.json"
        if path.is_file():
            facts = json.loads(path.read_bytes(), parse_float=Decimal)
            if sec_facts.cik_number(facts["cik"]) != cik or book["filed"] > as_of:
                raise ValueError(f"{book['symbol']}: companyfacts identity or cutoff mismatch")
    return supplement_balances(book, facts)


def split_assets(values, current, total):
    """Only partition a reported subtotal; aliases are alternatives, never additive."""
    def first(tags):
        key = next((k for k in tags if k in values), None)
        return (values[key], key) if key else (ZERO, None)

    cash, cash_tag = first((CASH,))
    short, short_tag = first(INVESTMENTS)
    ar, ar_tag = first(RECEIVABLES)
    inv, inv_tag = first((INVENTORY,))
    liquid_tags = " + ".join(k for k in (cash_tag, short_tag) if k)
    current_groups = [("cash_and_short_term_investments", cash + short, liquid_tags),
                      ("receivables", ar, ar_tag), ("inventory", inv, inv_tag)]
    notes = []
    if sum(amount for _, amount, _ in current_groups) > current:
        current_groups = []
        notes.append("流动明细无法与报表总额勾稽。全部流动资产按其他流动资产折价。")
    current_rest = current - sum(amount for _, amount, _ in current_groups)
    current_groups.append(("other_current_assets", current_rest, "AssetsCurrent 减已单列流动项目"))
    noncurrent = total - current
    ppe, ppe_tag = first((PPE,))
    _, intangible, tags = intangible_deduction(values, set(), [])
    intangible = intangible or ZERO
    fixed_groups = [("property_plant_equipment", ppe, ppe_tag), ("intangibles", intangible, tags)]
    if ppe + intangible > noncurrent:
        fixed_groups = []
        notes.append("非流动明细无法与报表总额勾稽。全部非流动资产按零回收。")
    rest = noncurrent - sum(amount for _, amount, _ in fixed_groups)
    fixed_groups.append(("other_noncurrent_assets", rest, "Assets 减 AssetsCurrent 及已单列非流动项目"))
    return [row for row in current_groups + fixed_groups if row[1] > 0], notes


def fill(issuer, book, tier, as_of, snapshots):
    routes = issuer["routes"]
    asset, ncav = routes["asset"], routes["ncav"]
    values = values_for(book, snapshots, as_of)
    total, basis = reconciled_total(values, set(), "Assets", "AssetsCurrent", "AssetsNoncurrent", [])
    current = values.get("AssetsCurrent")
    if current is None or total is None or not basis or current > total or not ncav["total_liabilities"]:
        asset["open_items"].append("缺少可勾稽的资产或负债总额，自动模板无法计算。")
        return
    liabilities = ncav["total_liabilities"]
    sources = issuer["sources"]
    lines, notes = split_assets(values, current, total)
    base_recovery = ZERO

    def assumption(key, explanation):
        link = Path(__file__).resolve().as_uri()
        sources[key] = {**source(link, "assumption", as_of, as_of, key), "rationale": explanation}

    assets = []
    for name, amount, locator in lines or [("other_current_assets", ZERO, "AssetsCurrent")]:
        sid = "reported-" + name
        sources[sid] = {**sources["current-assets"], "locator": f"{book['accession']} 合并资产负债表。{locator}，单位 USD。"}
        aid = "recovery-" + name
        rates = RATES[name]
        assumption(aid, f"基准／压力回收假设为 {rates[0]}／{rates[1]}，需核实权属、限制和回收率。")
        base_recovery += amount * Decimal(rates[0])
        assets.append({"id": name, "amount": fact(amount, "USD", sid),
                       "base": fact(rates[0], "ratio", aid), "stress": fact(rates[1], "ratio", aid)})

    preferred = max(values.get(tag, ZERO) for tag in SENIOR_TAGS[:2])
    nci = max(values.get(tag, ZERO) for tag in SENIOR_TAGS[2:])
    fcf = (tier or {}).get("cash_runway", {}).get("annualized_fcf_usd")
    if fcf is None:
        burn = (total * Decimal(".01"), total * Decimal(".03"))
        burn_note = "无可用年化 FCF。以总资产的 1%／3% 作观察期现金消耗准备。"
    else:
        annual_burn = max(ZERO, -Decimal(fcf))
        burn = (annual_burn / 4, annual_burn / 2)
        burn_note = "年化烧钱 × 3／6 个月。正 FCF 按零消耗。"
    estimated = {
        "preferred": (preferred, preferred, "优先额与账面值取高。缺签暂按零，核对索偿。"),
        "outside_interests": (nci, nci, "两类已见少数权益取高，缺签暂按零。"),
        "incremental_tax": (base_recovery * Decimal(".01"), base_recovery * Decimal(".02"), "按基准回收额的 1%／2% 计增量税。"),
        "disposal_cost": (base_recovery * Decimal(".02"), base_recovery * Decimal(".05"), "按基准回收额的 2%／5% 计处置费。"),
        "cash_burn": (*burn, burn_note),
        "other_claims": (total * Decimal(".01"), total * Decimal(".03"), "按总资产 1%／3% 计未入账索偿。"),
    }
    deductions = {"liabilities": {"base": liabilities, "stress": liabilities}}
    for key, (base, stress, reason) in estimated.items():
        sid = "deduction-" + key
        assumption(sid, reason)
        deductions[key] = {"base": fact(base, "USD", sid), "stress": fact(stress, "USD", sid)}
    asset.update(assets=assets, deductions=deductions,
                 scope_note="模板估算，待人工复核原件。全额扣除合并负债。",
                 open_items=issuer["open_items"] + notes + ["核对资产回收、税费、现金消耗和表外索偿。"])
    issuer["review"] = "not_human_verified"


# Layer joins and presentation metrics
def positive_fcf(row):
    return classify_fcf(row.get("cash_runway", {}).get("annualized_fcf_usd")) == "positive"


def join_for_traps(original, book_rows):
    old = {row["cik"]: row for row in original}
    merged = []
    for book in book_rows:
        prior = old.pop(book["cik"], None)
        hits = book["hit_routes"]
        # V2 used strict book thresholds; let V4 inspect exact boundary cases too.
        cap = finite_decimal(book.get("market_cap_usd"))
        boundary = cap and any(100*cap == 85*Decimal(book[key]) for key in
                               ("book_value_usd", "tangible_book_value_usd") if book.get(key) is not None)
        if not prior and not hits and not boundary:
            continue
        prior = prior or {}
        merged.append({**prior, **book, "book_hit_routes": hits,
                       "hit_routes": list(dict.fromkeys(prior.get("hit_routes", []) + hits)),
                       "leads_to_check": prior.get("leads_to_check", [])})
    return merged + list(old.values())


def display(value, digits=3):
    return "—" if value is None else format(Decimal(str(value)), f",.{digits}f")
