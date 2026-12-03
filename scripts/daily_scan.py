#!/usr/bin/env python3
"""Generate a ranked daily watchlist and unaudited scenarios from a dated US scan."""
import argparse
from collections import Counter
from datetime import date
from decimal import Decimal
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import csv
import hashlib
import sys
from contextlib import ExitStack
import tempfile

import build_universe
import screen
import sec_facts
import smallcap
import screener_pipeline as pipeline
import sync_sec_bulk

PROJECT = Path(__file__).resolve().parents[1]
ORDER = ("A", "B", "D", "C")
LABELS = {"A": "净流动资产", "B": "有形净资产", "D": "处置或清算线索", "C": "正 FCF、低市净率"}
LIGHT = {"review_MinorityInterest", "review_RedeemableNoncontrollingInterestEquityCarryingAmount",
         "parent_and_consolidated_equity_differ", "residual_equity_may_include_noncontrolling_interests",
         "insufficient_f_score_signals", "recent_dilution_filings(1)", "recent_dilution_filings(2)"}
REVENUE_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax")


def eligible(row, as_of):
    if row.get("sector_bucket") != "operating_non_biotech" or row.get("dilution_count") not in (0, 1, 2):
        return False
    if not all(row.get(k) for k in ("accession", "period_end", "filed", "filing_url")):
        return False
    age = (date.fromisoformat(as_of) - date.fromisoformat(row["period_end"])).days
    if not 0 <= age <= 180 or not row["period_end"] <= row["filed"] <= as_of or row["form"] not in sec_facts.FORMS:
        return False
    status = row["tier_3_status"]
    return status == "pass" or (status == "caution" and pipeline.positive_fcf(row)
                                and bool(row.get("flags")) and set(row["flags"]) <= LIGHT)


def tiers(row, events):
    cap = Fraction(row["market_cap_usd"])
    if cap <= 0:
        return []
    def matches(key):
        amount = row.get(key)
        return amount is not None and 100 * cap <= 85 * Fraction(amount)
    return [tier for tier, hit in (
        ("A", matches("ncav_usd")),
        ("B", row.get("tbv_exact") is True and matches("tangible_book_value_usd")),
        ("D", any(event.get("direction") in pipeline.DISPOSAL_KINDS for event in events)),
        ("C", matches("book_value_usd") and row.get("liabilities_to_assets") is not None
              and Fraction(row["liabilities_to_assets"]) < Fraction(3, 5) and pipeline.positive_fcf(row)),
    ) if hit]


def select(candidates, top):
    """Assign the first qualifying tier and guarantee representation before filling spare seats."""
    buckets = {tier: [] for tier in ORDER}
    seen = set()
    for row, matches, events in sorted(candidates, key=lambda item: item[0]["symbol"]):
        if not matches or row["cik"] in seen:
            continue
        seen.add(row["cik"])
        buckets[matches[0]].append((row, matches, events))
    metrics = {"A": "ncav_usd", "B": "tangible_book_value_usd", "C": "book_value_usd"}
    for tier, rows in buckets.items():
        metric = metrics.get(tier)
        rows.sort(key=lambda item: (item[0]["tier_3_status"] != "pass",
                                    Fraction(item[0]["market_cap_usd"]) / Fraction(item[0][metric]) if metric else
                                    -max(date.fromisoformat(e["filed"]).toordinal() for e in item[2] if e.get("direction") in pipeline.DISPOSAL_KINDS),
                                    item[0]["symbol"]))
    # Reserve up to 60% for C, then fill empty seats in priority order.
    quota = max(1, top * 2 // 5)
    counts = dict.fromkeys(ORDER, 0)
    while sum(counts.values()) < quota:
        available = [tier for tier in ORDER[:-1] if counts[tier] < len(buckets[tier])]
        if not available:
            break
        for tier in available[:quota - sum(counts.values())]:
            counts[tier] += 1
    counts["C"] = min(top - sum(counts.values()), len(buckets["C"]))
    for tier in ORDER:
        counts[tier] += min(top - sum(counts.values()), len(buckets[tier]) - counts[tier])
    return [entry for tier in ORDER for entry in buckets[tier][:counts[tier]]]


def research(scan_dir, data, as_of, top, user_agent=None, snapshots=None):
    l2, l3, _, _ = data
    pipeline.agree("daily cutoff", l2["as_of_eod"], as_of)
    if l3.get("thresholds", {}).get("dilution_lookback_days", 180) != 180:
        raise ValueError("daily scan requires a 180-day financing window")
    root = pipeline.snapshot_path(scan_dir, l2, snapshots)
    originals = pipeline.Originals(PROJECT / "scans/_market_cache/sec_filings", user_agent)
    ranked, inputs = [], {}
    records = {r["cik"]: r for r in l2["results"]}
    for row in l3["candidates"]:
        if not eligible(row, as_of):
            continue
        cik = sec_facts.cik_number(row["cik"])
        facts, sub = pipeline._load_sec_pair(cik, root, as_of=as_of)
        if any(sec_facts.cik_number(doc.get("cik")) != cik for doc in (facts, sub) if doc):
            raise ValueError(f"{row['symbol']}: SEC CIK mismatch")
        if pipeline.pharma_industry(row.get("sic"), row.get("sic_description")) and not filed_sales(row, facts, as_of):
            continue
        filings = pipeline.filings(sub, as_of)
        events = [event for filing in filings if "2.01" in filing["items"] for event in originals.event(cik, filing)]
        seen = {e["accession"] for e in events}
        leads = records.get(cik, {}).get("disclosure_search", {}).get("corporate_events", {}).get("leads", [])
        for lead in leads:
            if lead["kind"] == "acquisition_or_disposition_index_only" and lead["accession"] not in seen:
                day = lead["available"]
                if 0 <= (date.fromisoformat(as_of) - date.fromisoformat(day)).days < 180:
                    events.append(dict(item="2.01", filed=day, direction="unclassified_mna_event_review",
                                       label="方向待核", text=None, url=lead["url"], accession=lead["accession"]))
        if matches := tiers(row, events):
            ranked.append((row, matches, events))
            inputs[row["symbol"]] = facts, sub, filings
    chosen = select(ranked, top)
    previous, gaps = {}, {}
    for row, tier, events in chosen:
        symbol = row["symbol"]
        facts, sub, filings = inputs[symbol]
        if tier[0] == "C":
            row["daily_balances"] = pipeline.supplement_balances(row, facts)
        previous[symbol] = pipeline.quarter_changes(row, facts, sub, as_of)
        gaps[symbol] = not sub or "_source_excerpt" in sub or None in sub["_archives"].values()
        for filing in filings:
            if "2.01" not in filing["items"] and filing["items"] & pipeline.ITEMS.keys():
                events.extend(originals.event(row["cik"], filing))
        events.sort(key=lambda e: (e["filed"], e["accession"], e["item"]), reverse=True)
    return chosen, previous, gaps


def filed_sales(row, facts, as_of):
    gaap = (facts or {}).get("facts", {}).get("us-gaap", {})
    sales = pipeline.observations(gaap, REVENUE_TAGS, "USD", as_of, duration=True)
    return any(point[0] > 0 and point[1] == row["accession"] and end == row["period_end"]
               for (_, end), point in sales.items())


def dollar(value):
    return "—" if value is None else f"{Decimal(str(value)) / 1000000:,.2f}"


def percentage(value):
    return "—" if value is None else f"{Decimal(str(value)):.1%}"


def operating_metrics(row, as_of):
    cap = pipeline.finite_decimal(row.get("market_cap_usd"))
    if cap is None or cap <= 0:
        return None, None, False
    runway = row.get("cash_runway") or {}
    fcf = pipeline.finite_decimal(runway.get("annualized_fcf_usd"))
    if runway.get("cashflow_filed") and runway["cashflow_filed"] > as_of:
        fcf = None
    raw = row.get("daily_balances", row.get("value_inputs_usd") or {})
    cash = pipeline.finite_decimal(raw.get(pipeline.CASH))
    short = next((raw[tag] for tag in pipeline.INVESTMENTS if tag in raw), None)
    short = pipeline.finite_decimal(short)
    liabilities = pipeline.reported_liabilities(row)
    net_cash = (cash + (short or 0) - liabilities) / cap if None not in (cash, liabilities) else None
    return fcf / cap if fcf is not None else None, net_cash, net_cash is not None and short is None


def previous_scan(folder, cutoff):
    """Recover actual published membership. Layer 3 by itself is a broader population."""
    folder = Path(folder)
    if not folder.is_dir():
        raise ValueError(f"--prev-scan directory not found: {folder}")
    md = folder / "daily_candidates.md"
    text = md.read_text(encoding="utf-8") if md.is_file() else ""
    match = re.search(r"^# [^\n]*?(\d{4}-\d{2}-\d{2})\s*$", text, re.M)
    published = sec_facts.iso_date(match[1]) if match else None
    layer = folder / "tier3_filtered.json"
    data = json.loads(layer.read_bytes()) if layer.is_file() else {}
    layer_day = sec_facts.iso_date(data["as_of_eod"]) if data.get("as_of_eod") else None
    day = published or layer_day
    if day and day > cutoff:
        raise ValueError(f"--prev-scan cutoff {day} is after {cutoff}")
    rows = {sec_facts.cik_number(r["cik"]): r for r in data.get("candidates", []) if r.get("cik")
            and layer_day == day}
    symbols = {}
    for cik, row in rows.items():
        symbols.setdefault(row.get("symbol"), []).append(cik)
    # In V4 the SEC link in the first column carries the CIK. A same-vintage
    # tier3 symbol can resolve historical non-SEC links without conflating issuers.
    lines = text.splitlines()
    members, complete = {}, False
    for pos, line in enumerate(lines):
        headers = [value.strip() for value in line.strip("|").split("|")]
        if not ("代码与原件" in headers and "档" in headers and "排雷" in headers):
            continue
        complete = published is not None
        for record in lines[pos + 2:]:
            if not record.startswith("|"):
                break
            cells = [value.strip() for value in record.strip("|").split("|")]
            if len(cells) != len(headers):
                complete = False
                continue
            values = dict(zip(headers, cells))
            link = re.fullmatch(r"\[([^\]]+)\]\(([^)]+)\)", values["代码与原件"])
            symbol, url = link.groups() if link else (values["代码与原件"], "")
            identity = re.match(r"https://www\.sec\.gov/Archives/edgar/data/(\d{1,10})/", url)
            candidates = symbols.get(symbol, [])
            cik = sec_facts.cik_number(identity[1]) if identity else candidates[0] if len(candidates) == 1 else None
            if not cik or cik in members:
                complete = False
                continue
            row = rows.get(cik, {})
            members[cik] = dict(row, symbol=symbol, filing_url=url or row.get("filing_url"),
                                tier=values["档"], tier_3_status=values["排雷"])
        break
    declared = re.search(r"^\*\*(\d+) 家\*\*", text, re.M)
    complete = complete and bool(declared) and len(members) == int(declared[1])
    if published:
        names = dict(re.findall(r"^### (\S+) · ([^\n]+)$", text, re.M))
        for row in members.values():
            if row["symbol"] in names:
                row["issuer_name"] = names[row["symbol"]]
    return dict(as_of=day, members=members, complete=complete, rows=rows)


def comparison_events(ciks, chosen, root, prior_day, cutoff, bulk=None):
    """Look for filings in the actual interval, including issuers that left the watchlist."""
    days = (date.fromisoformat(cutoff) - date.fromisoformat(prior_day)).days
    if not days:
        return [], []
    items = {"2.01", "3.01", "5.02"}
    confirmed, gaps = {}, []
    for row, _, events in chosen:
        cik = sec_facts.cik_number(row["cik"])
        for event in events:
            if event["item"] in items and prior_day < event["filed"] <= cutoff:
                confirmed[cik, event["accession"], event["item"]] = event
    originals = pipeline.Originals(PROJECT / "scans/_market_cache/sec_filings")
    for cik in sorted(ciks):
        try:
            sub = pipeline.read_submissions(cik, root, cutoff, days)
            # A delisted issuer's file can remain in the pinned SEC bulk archive
            # even though only this scan's eligible issuers were materialized.
            if not sub and bulk is not None:
                sub = bulk.get_submissions(cik)
            if not sub or sec_facts.cik_number(sub.get("cik")) != cik:
                raise ValueError("SEC index unavailable for requested issuer")
            if bulk is not None:
                shards = sub.setdefault("_archives", {})
                for shard in sub["filings"].get("files", []):
                    name = shard["name"]
                    if prior_day < shard["filingTo"] and shard["filingFrom"] <= cutoff and not shards.get(name):
                        try:
                            shards[name] = bulk.read_submission_archive(cik, name)
                        except (KeyError, OSError, ValueError):
                            shards[name] = None
            rows, complete, with_items = pipeline.indexed_filings(sub, cutoff, days)
        except (KeyError, OSError, TypeError, ValueError):
            gaps.append(cik)
            continue
        current_reports = [r for r in rows if r["form"] in pipeline.CURRENT_REPORTS]
        if not complete or not with_items or any(not r["item_text"].strip() for r in current_reports):
            gaps.append(cik)
        for filing in current_reports:
            if not any((cik, filing["accession"], item) not in confirmed for item in filing["items"] & items):
                continue
            for event in originals.event(cik, filing):
                if event["item"] in items:
                    confirmed.setdefault((cik, event["accession"], event["item"]), event)
    return sorted(((cik, event) for (cik, _, _), event in confirmed.items()),
                  key=lambda pair: (pair[1]["filed"], pair[0], pair[1]["accession"], pair[1]["item"])), gaps


def change_summary(prior, chosen, layer3, root, cutoff):
    current = {sec_facts.cik_number(r["cik"]): dict(r, tier=tiers[0]) for r, tiers, _ in chosen}
    old = prior["members"]
    before = {**prior["rows"], **old}
    after = {**{sec_facts.cik_number(r["cik"]): r for r in layer3["candidates"]}, **current}
    ciks = set(old) | set(current)
    def reference(cik):
        row = current.get(cik) or old[cik]
        label = f"{row['symbol']}（CIK {cik}）"
        return f"[{label}]({row['filing_url']})" if row.get("filing_url") else label
    lines = ["## 本期变动摘要", "", f"上一期 {prior['as_of'] or '日期未知'}，本期 {cutoff}。"
             "新进和退出按两期发布的每日名单统计，排雷和申报覆盖两期名单中的公司。", ""]
    missing = "上期日报名单缺失或不完整，无法确认。"
    if not prior["complete"]:
        lines.append(missing)
    for key, label, members in (("new_entrants", "新进", current.keys() - old.keys()),
                                ("exited", "退出", old.keys() - current.keys())):
        value = "、".join(reference(c) for c in sorted(members)) or "无"
        lines.append(f"- **{label}** `{key}`　{value if prior['complete'] else '待核'}。")
    changes, gaps = [], []
    for cik in sorted(ciks & before.keys() & after.keys()):
        earlier, later = before[cik], after[cik]
        differences = []
        for field, label in (("symbol", "代码"), ("issuer_name", "名称"), ("tier", "档位"), ("tier_3_status", "排雷")):
            a, b = earlier.get(field), later.get(field)
            if a and b and a != b:
                differences.append(f"{label} {a} → {b}")
            elif (field == "tier_3_status" or field == "tier" and cik in old and cik in current) and not (a and b):
                gaps.append(cik)
        if isinstance(earlier.get("flags"), list) and isinstance(later.get("flags"), list):
            a, b = set(earlier["flags"]), set(later["flags"])
            if a != b:
                differences.append(f"标记 {'、'.join(sorted(a)) or '无'} → {'、'.join(sorted(b)) or '无'}")
        if differences:
            changes.append(f"{reference(cik)}（{'，'.join(differences)}）")
    gaps.extend((ciks - before.keys()) | (ciks - after.keys()))
    status = "、".join(changes) or ("可比项未见变化" if gaps or not prior["complete"] else "无")
    lines.append(f"- **档位及排雷变化** `status_changed`　{status}。")
    if gaps:
        lines.append("  以下公司缺少可比排雷或档位记录　" + "、".join(reference(c) for c in sorted(set(gaps))) + "。")
    lines.append("- **新增 8-K 事项** `new_catalysts_8k`")
    if not prior["as_of"]:
        lines.append("  上期日期缺失，无法确定新增申报区间。")
    else:
        with ExitStack() as stack:
            bulk = None
            if (prior["as_of"] < cutoff and root and root.name == "snapshots" and root.parent.parent.name == "generations"
                    and (root.parent / "manifest.json").is_file()):
                try:
                    bulk = stack.enter_context(sync_sec_bulk.BulkStore(root.parents[2], root.parent.name))
                except (OSError, ValueError):
                    pass  # The materialized snapshots can still supply dated evidence.
            events, gaps = comparison_events(ciks, chosen, root, prior["as_of"], cutoff, bulk)
        for cik, event in events:
            lines.append(f"  - {reference(cik)} · {event['filed']} · [{event['label']} / Item {event['item']}]({event['url']})")
        if gaps:
            lines.append("  以下公司在两期之间的 SEC 事项索引覆盖不足　" + "、".join(reference(c) for c in gaps) + "。")
        elif not events:
            lines.append("  已覆盖的比对范围内无新增申报。" if not prior["complete"] else "  无。")
    return "\n".join(lines)


def render(as_of, chosen, previous, gaps, assessment, top):
    counts = Counter(matches[0] for _, matches, _ in chosen)
    assets = {result["issuer"].split(" / ")[0]: result["routes"]["asset"] for result in assessment["results"]}
    states = Counter(result["status"] for result in assets.values())
    by_tier = " · ".join(f"{k} {LABELS[k]} {counts[k]}" for k in ORDER)
    by_state = "、".join(f"`{k}` {n}" for k, n in sorted(states.items())) or "无"
    lines = [f"# 美股小盘烟蒂股 · 每日候选 V4.1 · {as_of}", "",
             f"**{len(chosen)} 家**（上限 {top}）。{by_tier}。", "",
             "A 与 B 市值不超过相应资产净值的 85%。C 为 P/B≤0.85、负债/资产<60% 且 FCF 为正。"
             "D 只收 2.01 出售或清算线索。多档按 A、B、D、C 归档。", "",
             "**模板估算，待人工复核原件。** A/B 以百万美元计，目标折价 30%。期后 2.01 暂停。"
             "C 档 FCF收益率=年化 FCF／市值。净现金=现金和短投减全部负债，≥ 表示短投缺标签，仅计现金。", "",
             f"A/B 资产路径 {by_state}。[底稿](worksheets_auto.json) · [验证](worksheets_auto_validation.json)", "",
             "| 代码与原件 | 档 | 市值 | P/NCAV | P/TBV | P/B | FCF收益率 | 净现金/市值 | 基准净值／折价 | 压力净值／折价 | 试算状态 | F-Score | 排雷 | 事件方向 |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|"]
    for row, matches, events in chosen:
        tier, symbol = matches[0], row["symbol"]
        asset = assets.get(symbol, {})
        score = row.get("piotroski", {}).get("score_range") if row.get("f_score") is not None else None
        if score:
            score = (str(score[0]) if score[0] == score[1] else f"{score[0]}–{score[1]}") + "/9"
        directions = [f"[{e['label']}]({e['url']})" for e in events if e["item"] == "2.01"]
        fcf, net, floor = operating_metrics(row, as_of) if tier == "C" else (None, None, False)
        ratios = [pipeline.display(row.get(k)) for k in ("p_to_ncav", "p_to_tbv", "p_to_b")]
        scenario = [f"{dollar(asset[k+'_nav'])}／{percentage(asset[k+'_discount'])}"
                    if k+"_nav" in asset else "—" for k in ("base", "stress")]
        status = asset.get("status", "持续经营" if tier == "C" else "事件跟踪")
        cols = [f"[{symbol}]({row['filing_url']})", tier, dollar(row["market_cap_usd"]), *ratios,
                percentage(fcf), ("≥" if floor else "") + percentage(net), *scenario, status, score or "—", row["tier_3_status"],
                " · ".join(directions) or ("索引待核" if gaps[symbol] else "无")]
        lines.append("| " + " | ".join(str(v).replace("|", "／") for v in cols) + " |")
    lines += ["", "## 公司与申报变动", ""]
    for row, matches, events in chosen:
        symbol = row["symbol"]
        lines += [f"### {symbol} · {row.get('issuer_name') or symbol}", "",
                  f"{row.get('sic_description') or '行业待核'}。符合 {'、'.join(matches)}，"
                  f"财报期末 {row['period_end']}，近 180 天融资披露 {row['dilution_count']} 份。"]
        if row.get("flags"):
            lines.append("排雷标记 " + "、".join(row["flags"]) + "。")
        if previous[symbol]:
            period, link, changes = previous[symbol]
            delta = "、".join(f"{label} {dollar(old)} → {dollar(new)}" for label, old, new in changes)
            if delta:
                lines.append(f"较上期（百万美元）{delta}。[{period} 申报]({link})")
        if gaps[symbol]:
            lines.append("SEC 事项索引覆盖不足。")
        if assets.get(symbol, {}).get("status") == "post_period_mna_pending":
            lines.append("期后交易待核。用交割后余额重算现金、资产及承接负债。")
        if any(e["item"] == "2.02" and e["filed"] > row["filed"] for e in events):
            lines.append("定期报告后有业绩公告，核对更新余额。")
        for e in events:
            label = "期后收购待核" if e["direction"] == "acquisition" and e["filed"] > row["period_end"] else e["label"]
            direction = f" `{e['direction']}`" if e["direction"] else ""
            excerpt = f"「{e['text']}…」" if e["text"] else "原文未缓存或段落待定位"
            lines.append(f"- {e['filed']} · {label}{direction} {excerpt}。[Item {e['item']}]({e['url']})")
        lines.append("")
    return "\n".join(lines) + "\n"


def run(scan_dir, as_of, top=20, *, user_agent=None, snapshots=None, prev_scan=None):
    if not 1 <= top <= 20:
        raise ValueError("--top must be between 1 and 20")
    prior = previous_scan(prev_scan, as_of) if isinstance(prev_scan, (str, Path)) else prev_scan
    data = pipeline.load_scan(scan_dir)
    chosen, previous, gaps = research(scan_dir, data, as_of, top, user_agent, snapshots)
    liquidation = [(row, events) for row, matches, events in chosen if matches[0] in "AB"]
    payload = pipeline.export(scan_dir, data, [row["symbol"] for row, _ in liquidation], snapshots)
    for (row, events), issuer in zip(liquidation, payload["issuers"]):
        pending = [dict(id=e["accession"], filed=e["filed"], url=e["url"], direction=e["direction"])
                   for e in events if e["item"] == "2.01" and row["period_end"] < e["filed"] <= as_of]
        if pending:
            for route in issuer["routes"].values():
                route["post_period_mna"] = pending
    raw = json_bytes(payload)
    assessed = screen.run(raw)
    report = render(as_of, chosen, previous, gaps, assessed, top)
    if prior is not None:
        root = pipeline.snapshot_path(scan_dir, data[0], snapshots)
        title, remainder = report.split("\n", 1)
        report = title + "\n\n" + change_summary(prior, chosen, data[1], root, as_of) + "\n" + remainder
    with tempfile.TemporaryDirectory(dir=scan_dir, prefix=".daily-") as stage:
        stage = Path(stage)
        files = {"worksheets_auto.json": raw, "worksheets_auto_validation.json": json_bytes(assessed),
                 "daily_candidates.md": report.encode()}
        for name, binary in files.items():
            (stage / name).write_bytes(binary)
        for name in files:
            os.replace(stage / name, scan_dir / name)
    return len(chosen)


def json_bytes(obj):
    return (json.dumps(obj, default=str, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def prepare(args):
    """Generate the three cache inputs with the same live and offline checks."""
    cutoff, out = args.as_of, args.scan_dir
    market_cache = PROJECT / "scans" / "_market_cache"
    if args.tickers_csv:
        candidates = build_universe.load_candidates_from_csv(args.tickers_csv, args.max_symbols)
    elif args.live and not args.directory_dir:
        candidates = build_universe.load_candidates_live(args.user_agent, args.max_symbols,
                                                         as_of=cutoff, cache_dir=market_cache)
    else:
        candidates = build_universe.directory_candidates(args.directory_dir or market_cache / cutoff,
                                                        cutoff, args.max_symbols)
    snapshots = args.snapshots
    with ExitStack() as stack:
        bulk = None
        if snapshots is None:
            cache = PROJECT / "scans" / "_sec_bulk"
            receipt = sync_sec_bulk.sync(cache, args.user_agent, offline=not args.live, generation=args.bulk_generation)
            bulk = stack.enter_context(sync_sec_bulk.BulkStore(cache, receipt["generation"]))
        print(f"Layer 1 · {len(candidates)} tickers", file=sys.stderr)
        rows, stats = build_universe.build_rows(candidates, cutoff, snapshots_dir=snapshots, bulk=bulk,
                                                yahoo_dir=args.yahoo_dir, live=args.live, user_agent=args.user_agent,
                                                workers=6, cache_dir=market_cache)
        out.mkdir(parents=True, exist_ok=True)
        if not rows:
            (out / "layer1_no_eligible_rows.json").write_bytes(json_bytes(stats))
            raise ValueError("no eligible rows; see layer1_no_eligible_rows.json")
        extraction = bulk.materialize([r["cik"] for r in rows], as_of=cutoff) if bulk else None
    if extraction:
        snapshots = Path(extraction["snapshots_dir"])
    with tempfile.TemporaryDirectory(dir=out, prefix=".scan-") as temp:
        stage = Path(temp)
        universe = stage / "universe.csv"
        build_universe.write_universe_csv(universe, rows)
        print(f"Layers 2–3 · {len(rows)} issuers", file=sys.stderr)
        l2 = smallcap.run(argparse.Namespace(universe=universe, as_of=cutoff, universe_date=cutoff, snapshots=snapshots,
            nano_cap="50000000", micro_cap="300000000", max_cap="2000000000", max_ratio="2/3", max_age_days=180,
            live=False, user_agent=None, evidence=None, filings=None, archive_dir=None))
        allowed = {r["cik"] for r in l2["results"] if r["eligibility"] == "in_scope"}
        book = pipeline.screen_universe([r for r in rows if r["cik"] in allowed], cutoff, snapshots)
        l2.update(report_version=2, book_value_screen=book, security_directory=stats["directory"],
                  layer1=stats, min_dollar_volume="50000", sec_bulk=bulk.manifest if bulk else None,
                  sec_extraction=extraction or {"snapshots_dir": str(snapshots.resolve())},
                  trap_filter_inputs=pipeline.join_for_traps(l2["candidates"], book["results"]))
        raw = json_bytes(l2)
        l3 = pipeline.trap_report(l2, snapshots)
        l3.update(report_version=2, source_report_sha256=hashlib.sha256(raw).hexdigest())
        (stage / "smallcap_report.json").write_bytes(raw)
        (stage / "tier3_filtered.json").write_bytes(json_bytes(l3))
        for file in stage.iterdir():
            os.replace(file, out / file.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--scan-dir", type=Path, help="defaults to scans/<as-of>")
    parser.add_argument("--prev-scan", type=Path, help="compare against this previous daily scan directory")
    parser.add_argument("--top", type=int, default=20)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="build and fetch SEC filings")
    mode.add_argument("--fetch-filings", action="store_true", help="reuse scan and fetch SEC filings")
    parser.add_argument("--snapshots", type=Path, help="optional offline SEC snapshots directory")
    parser.add_argument("--bulk-generation")
    for name in ("tickers-csv", "yahoo-dir", "directory-dir"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--max-symbols", type=int)
    args = parser.parse_args()
    try:
        cutoff = sec_facts.iso_date(args.as_of)
        if not 1 <= args.top <= 20:
            raise ValueError("--top must be between 1 and 20")
        scan_dir = args.scan_dir or PROJECT / "scans" / cutoff
        agent = os.getenv("SEC_USER_AGENT") if args.live or args.fetch_filings else None
        if (args.live or args.fetch_filings) and not agent:
            raise ValueError("online mode requires SEC_USER_AGENT with name and contact email")
        if args.snapshots and args.bulk_generation:
            raise ValueError("choose --snapshots or --bulk-generation")
        prior = previous_scan(args.prev_scan, cutoff) if args.prev_scan is not None else None
        if args.live or args.bulk_generation or args.tickers_csv:
            args.as_of, args.scan_dir, args.user_agent = cutoff, scan_dir, agent
            prepare(args)
        count = run(scan_dir, cutoff, args.top, user_agent=agent, snapshots=args.snapshots, prev_scan=prior)
        print(f"Wrote {count} candidates to {scan_dir / 'daily_candidates.md'}")
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, csv.Error) as exc:
        parser.exit(2, f"daily_scan: {exc}\n")


if __name__ == "__main__":
    main()
