#!/usr/bin/env python3
"""Export a dated, unverified valuation worksheet from a completed three-file scan."""
import argparse
import csv
import hashlib
import io
import json
import os
import sys
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit

import auto_haircut
import book_value_report
import build_universe
import screen
import sec_facts


INPUTS = ("universe.csv", "smallcap_report.json", "tier3_filtered.json")


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def index_rows(rows, label):
    by_symbol = {}
    for row in rows:
        symbol = screen.nonblank(row.get("symbol"), label + " symbol").upper()
        if symbol in by_symbol:
            raise ValueError(f"{label}: duplicate symbol {symbol}")
        by_symbol[symbol] = row
    return by_symbol


def agree(label, left, right):
    if left != right:
        raise ValueError(f"inconsistent {label}: {left!r} vs {right!r}")


def source(url, kind, observed, available, locator):
    parts = urlsplit(screen.nonblank(url, kind + " URL"))
    entry = dict(kind=kind, observed=observed, available=available, locator=locator, url=url)
    if parts.scheme == "https" and parts.hostname:
        return entry
    if parts.scheme != "file" or parts.netloc or not Path(unquote(parts.path)).is_absolute():
        raise ValueError(f"{kind}: expected HTTPS or an existing local file URL")
    path = Path(unquote(parts.path)).resolve(strict=True)
    project = Path(__file__).resolve().parents[1]
    archive_root = project if project in path.parents else path.parent
    entry.update(url="archive:" + path.relative_to(archive_root).as_posix(), archive_root=archive_root.as_uri(),
                 cached_url=url, sha256=digest(path.read_bytes()))
    return entry


def fact(value, unit, src):
    if value is None:
        return None
    return {"v": str(screen.number(value)), "unit": unit, "src": src}


def stock_class_review(universe, tier, period_end, as_of, linked_symbols, flags):
    obs = universe["shares_date"]
    issues = []
    if (len(linked_symbols) > 1 or universe.get("cap_calculation_basis") != "single_common_class_shares_x_close"
            or universe.get("cap_basis") != "all_common_classes_raw_close"):
        issues.append("核实全部普通股经济类别，含未上市股类、存托比例和各类在外股数。")
    if len(linked_symbols) > 1:
        issues.append("同一 CIK 关联多个代码：" + "、".join(linked_symbols) + "。分股类逐项填报，避免重复。")
    if not tier:
        issues.append("本期未进入第三层排雷，补查现金流、融资文件及财报期末至估值日的股本变化。")
    share_events = tier.get("post_period_share_events", [])
    for event in share_events:
        day = event.get("date") or event.get("later")
        if day and period_end < day <= as_of:
            issues.append(f"核实报表期末后的股本变化（{day}），并与最新股数逐笔勾稽。")
    for split in (universe.get("split_dates") or "").split(","):
        if period_end < split.strip() <= as_of:
            issues.append(f"核实 {split.strip()} 生效的拆股及其对股数的影响。")
    dilution = tier.get("dilution") or {}
    for filing in (dilution.get("item_3_02_filed_after_share_count", []) + dilution.get("item_3_02_filings", [])
                   + dilution.get("filings", [])):
        if min(period_end, obs) < filing["filed"] <= as_of:
            issues.append(f"核实期后融资披露 {filing['filed']} {filing['accession']}，查明证券类别、发行结果和金额。")
    if not dilution.get("checked") or not dilution.get("item_3_02_checked") or dilution.get("unknown_8k_item_rows"):
        issues.append("融资文件或 8-K 事项索引覆盖不全，须查股数观察日至估值日的发行、转股和回购。")
    capital_markers = ("share_class", "common_class", "shares_", "share_change", "share_count", "share_observation",
                       "dilution", "split", "convertib", "conversion", "equity_sale", "issuance", "financing",
                       "repurchase", "buyback", "unknown_items_for_recent_8k")
    capital_flags = {flag for flag in flags if any(marker in flag.lower() for marker in capital_markers)}
    issues.extend("核实股本标记 " + flag for flag in flags if flag in capital_flags)
    verified = not issues
    issues.extend("核实扫描标记 " + flag for flag in flags if flag not in capital_flags)
    issues.append(f"市值采用 {obs} 的在外股数（{universe['shares_filed']} 披露）。复核截至估值日的股类、融资、回购和未上市经济权益。")
    return verified, list(dict.fromkeys(issues))


def make_issuer(universe, record, book, tier, as_of, csv_row, linked_symbols, max_age):
    symbol = universe["symbol"]
    cik = sec_facts.cik_number(universe["cik"])
    for row in (record, book):
        agree(symbol + " CIK", cik, sec_facts.cik_number(row["cik"]))
    agree(symbol + " scope", record["eligibility"], "in_scope")
    for key in ("universe_date", "price_date"):
        agree(symbol + " " + key, universe[key], as_of)
    agree(symbol + " currency", universe["currency"], "USD")
    for key in ("market_cap", "cap_source", "price_date", "cap_basis", "shares_date", "shares_source"):
        if key in record["market"]:
            agree(symbol + " " + key, record["market"][key], universe[key])
    if tier is not None:
        agree(symbol + " third-layer CIK", cik, sec_facts.cik_number(tier["cik"]))
        for key in ("period_end", "filed", "accession", "filing_url", "value_inputs_usd", "liabilities_basis",
                    "ncav_usd", "shares", "shares_date", "as_traded_close", "market_cap_usd"):
            agree(symbol + " " + key, tier.get(key), book.get(key))
    else:
        tier = {}
    for key in ("shares", "as_traded_close", "shares_date"):
        agree(symbol + " " + key, book[key], universe[key])
    cap, shares, close = (screen.number(universe[k]) for k in ("market_cap", "shares", "as_traded_close"))
    if min(cap, shares, close) <= 0:
        raise ValueError(f"{symbol}: nonpositive market data")
    agree(symbol + " market cap", cap, screen.number(book["market_cap_usd"]))
    single = universe.get("cap_calculation_basis") == "single_common_class_shares_x_close"
    if single:
        agree(symbol + " shares × close", cap, shares * close)
    if (not all(book.get(k) for k in ("period_end", "filed", "accession", "filing_url"))
            or book.get("form") not in sec_facts.FORMS):
        raise ValueError(f"{symbol}: missing eligible period-end 10-K/10-Q filing")
    end, filed = (sec_facts.iso_date(book[k]) for k in ("period_end", "filed"))
    obs, pub = (sec_facts.iso_date(universe[k]) for k in ("shares_date", "shares_filed"))
    if not (end <= filed <= as_of and obs <= pub <= as_of):
        raise ValueError(f"{symbol}: source dates outside cutoff")
    if (date.fromisoformat(as_of) - date.fromisoformat(end)).days > max_age:
        raise ValueError(f"{symbol}: valuation filing older than {max_age} days")
    accession = screen.nonblank(book["accession"], "accession")
    if not sec_facts.ACCESSION.fullmatch(accession):
        raise ValueError(f"{symbol}: malformed accession")
    filing_url = book["filing_url"]
    ncav_record = record.get("routes", {}).get("ncav", {})
    for key, val in (("accession", accession), ("filed", filed), ("period_end", end)):
        if ncav_record.get("filing"):
            agree(symbol + " NCAV " + key, ncav_record["filing"][key], val)
    sources = {}
    raw = book.get("value_inputs_usd") or {}
    def statement(sid, value, tag):
        if value is None:
            return None
        sources[sid] = source(filing_url, "filing", end, filed,
                              f"{symbol} CIK {cik}, {book['form']} {accession}, consolidated balance sheet, {tag}; USD base units.")
        return fact(value, "USD", sid)
    current = statement("current-assets", raw.get("AssetsCurrent"), "us-gaap:AssetsCurrent")
    basis = book.get("liabilities_basis")
    liabilities = None
    if basis == "Liabilities":
        liabilities = raw["Liabilities"]
    elif basis == "LiabilitiesCurrent_plus_LiabilitiesNoncurrent":
        liabilities = screen.number(raw["LiabilitiesCurrent"]) + screen.number(raw["LiabilitiesNoncurrent"])
    total = statement("total-liabilities", liabilities, basis)
    for line in ncav_record.get("facts", []):
        if line.get("taxonomy") != "us-gaap" or line.get("unit") != "USD" or line.get("conflicting_values"):
            continue
        target = {"AssetsCurrent": current, "Liabilities": total}.get(line.get("tag"))
        if target and len(line.get("values", [])) == 1:
            agree(symbol + " underlying NCAV " + line["tag"], Decimal(target["v"]), Decimal(str(line["values"][0])))
    if current and total:
        agree(symbol + " reported NCAV", Decimal(current["v"]) - Decimal(total["v"]), Decimal(str(book["ncav_usd"])))
    sources["shares"] = source(universe["shares_source"], "filing", obs, pub,
                               f"{symbol} CIK {cik}, {universe.get('shares_form') or 'SEC filing'}; "
                               f"{universe.get('shares_tag') or 'reported outstanding common shares'}, actual shares.")
    sources["close"] = source(universe["cap_source"], "raw_close", as_of, as_of,
                              f"{symbol} {universe.get('exchange') or 'US'} regular-session USD/share, universe.csv record {csv_row}; "
                              f"{universe.get('as_traded_close_basis') or universe['cap_basis']}, "
                              f"split conversion factor {universe.get('split_factor_to_quote_units') or 'see source'}.")
    if sources["close"].get("cached_url"):
        path = Path(unquote(urlsplit(sources["close"]["cached_url"]).path))
        if path.suffix == ".json":
            chart = json.loads(path.read_bytes())
            if isinstance(chart, dict) and "chart" in chart:
                agree(symbol + " cached close", screen.number(build_universe.confirmed_quote(chart, as_of, symbol)["close"]), close)
    flags = list(dict.fromkeys(book.get("flags", []) + tier.get("flags", [])))
    verified_classes, common_questions = stock_class_review(universe, tier, end, as_of, linked_symbols, flags)
    senior_questions = ["核对优先股清算额和少数股东索偿，区分已计入全部负债和需额外扣减的部分。"]
    if not current or not total:
        senior_questions.append("补核同一份申报中的流动资产和全部负债总额。")
    asset_questions = ["按资产负债表主表拆分流动与非流动资产，逐项与附注核对，确保明细合计等于各自总额。",
                      "按资产类别核实权属、限制和期后回收，填入基准及压力回收比例。",
                      "估计处置税费、等待期现金消耗、或有义务，两种情景分别取证。"]
    if raw.get("AssetsNoncurrent") is not None and book.get("assets_basis"):
        noncurrent = statement("noncurrent-assets", raw["AssetsNoncurrent"], "us-gaap:AssetsNoncurrent")
    elif (current and raw.get("Assets") is not None and book.get("assets_basis") == "Assets"
          and screen.number(raw["Assets"]) >= screen.number(current["v"])):
        noncurrent = statement("noncurrent-assets", screen.number(raw["Assets"]) - screen.number(current["v"]),
                               "us-gaap:Assets less us-gaap:AssetsCurrent")
    else:
        noncurrent = None
        asset_questions.append("非流动资产未获可勾稽的完整总额，请补充明细与原件。")
    assets = [{"id": "current-assets", "amount": current, "base": None, "stress": None},
              {"id": "noncurrent-assets", "amount": noncurrent, "base": None, "stress": None}]
    inputs = {"row_number": csv_row, "market_cap_usd": str(cap), "tier_3_status": tier.get("tier_3_status", "not_evaluated"),
              "sic": book.get("sic"), "sic_description": book.get("sic_description"),
              "sector_bucket": tier.get("sector_bucket", book.get("sector_bucket")), "book_hit_routes": book.get("hit_routes", tier.get("book_hit_routes", [])),
              "valuation_flags": flags, "valuation_notes": book.get("valuation_notes", []),
              "value_inputs_usd": raw, "reported_liabilities_basis": basis,
              "financial_filing_url": filing_url, "reported_shares": fact(shares, "shares", "shares"),
              "post_period_share_events": tier.get("post_period_share_events")}
    equity = [{"id": code, "shares": fact(shares, "shares", "shares") if single and len(linked_symbols) == 1 else None,
               "close": fact(close, "USD/share", "close") if code == symbol.upper() else None} for code in linked_symbols]
    return {"id": f"{symbol} / CIK {cik}", "symbol": symbol, "cik": cik, "issuer_name": book.get("issuer_name"),
            "currency": "USD", "period_end": end, "sources": sources, "all_common_classes": verified_classes,
            "open_items": common_questions + senior_questions + asset_questions,
            "equity": equity,
            "scan_context": inputs, "routes": {
                "ncav": {"basis": "consolidated", "current_assets": current, "total_liabilities": total,
                         "preferred": None, "outside_interests": None, "open_items": common_questions + senior_questions},
                "asset": {"basis": "consolidated", "scope_note": "报表汇总金额为起点。复核时须将汇总行替换为不重复的资产明细。",
                          "reported_liabilities": total,
                          "assets": assets, "deductions": {k: {"base": None, "stress": None} for k in screen.DEDUCTIONS},
                          "open_items": common_questions + senior_questions + asset_questions}}}


def load_scan(scan_dir):
    scan_dir = Path(scan_dir)
    files = {}
    hashes = {}
    for name in INPUTS:
        raw = (scan_dir / name).read_bytes()
        hashes[name] = digest(raw)
        files[name] = (raw if name == INPUTS[0] else json.loads(raw, object_pairs_hook=screen.unique_object))
    l2, l3 = (files[name] for name in INPUTS[1:])
    as_of = sec_facts.iso_date(l2["as_of_eod"])
    agree("third-layer cutoff", l3["as_of_eod"], as_of)
    agree("valuation cutoff", l2["book_value_screen"]["as_of_eod"], as_of)
    agree("universe digest", l2["universe_sha256"], hashes["universe.csv"])
    agree("third-layer source", l3["source_report"], "smallcap_report.json")
    if "source_report_sha256" in l3:
        agree("third-layer source_report_sha256", l3["source_report_sha256"], hashes["smallcap_report.json"])
    reader = csv.DictReader(io.StringIO(files["universe.csv"].decode("utf-8-sig"), newline=""), strict=True)
    return l2, l3, list(reader), hashes


def export(scan_dir, *, symbols=None, top=5, auto=False, snapshots=None, scan_data=None):
    scan_dir = Path(scan_dir)
    l2, l3, rows, hashes = scan_data if scan_data is not None else load_scan(scan_dir)
    as_of = l2["as_of_eod"]
    root = auto_haircut.snapshot_path(scan_dir, l2, snapshots) if auto else None
    by_symbol = index_rows(rows, "universe")
    by_cik = {}
    for sym, row in by_symbol.items():
        by_cik.setdefault(sec_facts.cik_number(row["cik"]), []).append(sym)
    positions = {row["symbol"].upper(): n for n, row in enumerate(rows, 2)}
    records = index_rows(l2["results"], "discovery")
    books = index_rows(l2["book_value_screen"]["results"], "book valuation")
    tiers = index_rows(l3["candidates"], "third layer")
    if symbols is None:
        if top <= 0:
            raise ValueError("top must be positive")
        candidates = [r for r in tiers.values() if r.get("book_hit_routes") and r["tier_3_status"] == "pass"]
        if any(not r.get("sector_bucket") for r in candidates):
            raise ValueError("sector_bucket missing for pass candidates; regenerate the classified scan")
        selected = sorted((r for r in candidates if r["sector_bucket"] == "operating_non_biotech"), key=book_value_report.ranking)
        symbols = [r["symbol"].upper() for r in selected[:top]]
    else:
        symbols = [s.strip().upper() for s in symbols]
        if not all(symbols) or len(set(symbols)) != len(symbols) or (not symbols and not auto):
            raise ValueError("symbols must be nonempty and distinct")
    issuers = []
    for sym in symbols:
        if sym not in by_symbol:
            raise ValueError(f"{sym}: issuer not present in universe.csv")
        if sym not in records or sym not in books:
            raise ValueError(f"{sym}: issuer not present in the valuation or discovery results")
        linked = by_cik[sec_facts.cik_number(by_symbol[sym]["cik"])]
        if sum(t in symbols for t in linked) > 1:
            raise ValueError(f"{sym}: multiple requested classes of the same issuer; reconcile them in one issuer worksheet")
        book, tier = books[sym], tiers.get(sym)
        issuer = make_issuer(by_symbol[sym], records[sym], book, tier, as_of, positions[sym],
                             linked, l2["book_value_screen"]["max_age_days"])
        if auto:
            auto_haircut.fill(issuer, book, tier, as_of, root, source=source, fact=fact)
            for evidence in issuer["sources"].values():
                if evidence["url"].startswith("archive:"):
                    evidence.pop("archive_root", None)
                    evidence.pop("cached_url", None)
        issuers.append(issuer)
    return {"version": 1, "as_of": as_of, "min_discount": "0.30", "max_age_days": l2["book_value_screen"]["max_age_days"],
            "source_sha256": hashes, "issuers": issuers}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-dir", type=Path, required=True)
    choose = parser.add_mutually_exclusive_group()
    choose.add_argument("--symbols", help="comma-separated ticker symbols")
    choose.add_argument("--top", type=int, default=5, help="first N pass, operating_non_biotech issuers (default 5)")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--auto-haircut", action="store_true", help="apply unverified asset recovery and expense scenarios")
    parser.add_argument("--snapshots", type=Path, help="optional companyfacts snapshot directory")
    args = parser.parse_args()
    try:
        if args.output.resolve() in {(args.scan_dir / name).resolve() for name in INPUTS}:
            raise ValueError("output must differ from the scan inputs")
        result = export(args.scan_dir, symbols=args.symbols.split(",") if args.symbols is not None else None, top=args.top,
                        auto=args.auto_haircut, snapshots=args.snapshots)
        raw = (json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
        screen.run(raw)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(raw)
                handle.flush()
                os.replace(temporary, args.output)
            finally:
                temporary.unlink(missing_ok=True)
        print(f"Wrote {len(result['issuers'])} issuer worksheets to {args.output}")
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        parser.exit(2, f"export_worksheet: {exc}\n")


if __name__ == "__main__":
    main()
