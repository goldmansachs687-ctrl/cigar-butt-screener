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
import subprocess
import sys
import tempfile

import auto_haircut
import book_value_report
import daily_disclosures as disclosures
import export_worksheet
import issuer_sector
import screen
import sec_facts
import trap_filter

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
    return status == "pass" or (status == "caution" and book_value_report.positive_fcf(row)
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
        ("D", any(event["disposition"] for event in events)),
        ("C", matches("book_value_usd") and row.get("liabilities_to_assets") is not None
              and Fraction(row["liabilities_to_assets"]) < Fraction(3, 5) and book_value_report.positive_fcf(row)),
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
                                    -max(date.fromisoformat(e["filed"]).toordinal() for e in item[2] if e["disposition"]),
                                    item[0]["symbol"]))
    # Give the cash-flow screen room to surface names even in a heavy event week.
    reserved = dict.fromkeys(ORDER, 0)
    priority_slots = max(1, top * 2 // 5)
    for _ in range(top):
        progressed = False
        for tier in ORDER:
            if sum(reserved.values()) >= top:
                break
            if reserved[tier] < len(buckets[tier]) and (tier == "C" or sum(reserved[t] for t in ORDER[:-1]) < priority_slots):
                reserved[tier] += 1
                progressed = True
        if not progressed:
            break
    for tier in ORDER:
        reserved[tier] += min(top - sum(reserved.values()), len(buckets[tier]) - reserved[tier])
    return [entry for tier in ORDER for entry in buckets[tier][:reserved[tier]]]


def research(scan_dir, data, as_of, top, user_agent=None, snapshots=None):
    l2, l3, _, _ = data
    export_worksheet.agree("daily cutoff", l2["as_of_eod"], as_of)
    days = l3.get("thresholds", {}).get("dilution_lookback_days", 180)
    if days != 180:
        raise ValueError("daily scan requires an upstream 180-day financing window")
    root = auto_haircut.snapshot_path(scan_dir, l2, snapshots)
    originals = disclosures.Originals(PROJECT / "scans" / "_market_cache" / "sec_filings", user_agent)
    values, gaps, previous = [], {}, {}
    eligible_rows = [row for row in l3["candidates"] if eligible(row, as_of)]
    # Scan every 2.01 among eligible issuers so event-only names have a route.
    for row in eligible_rows:
        cik = sec_facts.cik_number(row["cik"])
        facts, submissions = trap_filter._load_sec_pair(cik, root, False, None, as_of=as_of)
        if submissions and sec_facts.cik_number(submissions.get("cik")) != cik:
            raise ValueError(f"{row['symbol']}: SEC submissions CIK mismatch")
        if facts and sec_facts.cik_number(facts.get("cik")) != cik:
            raise ValueError(f"{row['symbol']}: SEC companyfacts CIK mismatch")
        # For pharma, a solely non-operating inflow can make FCF positive. Require reported sales.
        if issuer_sector.pharma_industry(row.get("sic"), row.get("sic_description")):
            gaap = (facts or {}).get("facts", {}).get("us-gaap", {})
            sales = trap_filter.observations(gaap, REVENUE_TAGS, "USD", as_of, duration=True)
            if not any(point[0] > 0 and point[1] == row["accession"] and end == row["period_end"]
                       for (_, end), point in sales.items()):
                continue
        filings = [f for f in disclosures.filings(submissions, as_of)
                   if f["form"] in {"8-K", "8-K/A"} and f["items"] & disclosures.ITEMS.keys()]
        events = [event for filing in filings if "2.01" in filing["items"]
                  for event in originals.event(cik, filing)]
        key = row["symbol"]
        gaps[key] = (submissions is None or any(v is None for v in (submissions.get("_archives") or {}).values())
                     or bool((submissions or {}).get("_source_excerpt")))
        matched = tiers(row, events)
        if matched:
            values.append((row, matched, events))
            previous[key] = disclosures.quarter_changes(row, facts, submissions, as_of)
    chosen = select(values, top)
    for row, _, events in chosen:
        cik = sec_facts.cik_number(row["cik"])
        _, submissions = trap_filter._load_sec_pair(cik, root, False, None, as_of=as_of)
        for filing in disclosures.filings(submissions, as_of):
            if filing["form"] in {"8-K", "8-K/A"} and "2.01" not in filing["items"] and filing["items"] & disclosures.ITEMS.keys():
                events.extend(originals.event(cik, filing))
        events.sort(key=lambda e: (e["filed"], e["accession"], e["item"]), reverse=True)
    return chosen, previous, gaps


def cell(value):
    return str(value).replace("|", "／").replace("\n", " ")


def dollar(value):
    return "—" if value is None else f"{Decimal(str(value)) / 1000000:,.2f}"


def percentage(value):
    return "—" if value is None else f"{Decimal(str(value)):.1%}"


def render(as_of, chosen, previous, gaps, assessment, top):
    counts = Counter(matches[0] for _, matches, _ in chosen)
    states = Counter(result["routes"]["asset"]["status"] for result in assessment["results"])
    lines = [f"# 美股小盘烟蒂股 · 每日候选 · {as_of}", "",
             f"本期 **{len(chosen)} 家**，上限 {top} 家。" +
             " · ".join(f"{tier} {LABELS[tier]} {counts[tier]} 家" for tier in ORDER) + "。", "",
             "A 为 P/NCAV≤0.85。B 为可核算 P/TBV≤0.85。C 为 P/B≤0.85、负债/资产<60% 且自由现金流为正。"
             "D 需有 8-K Item 2.01 处置或清算措辞。符合多档时按 A、B、D、C 归入首档，各档留位，空余名额顺延。"
             "同档先列排雷通过，再按折价排序。轻度待核仅纳入自由现金流为正且融资披露不超过两份者。", "",
             "**模板估算，待人工复核原件。** 金额以百万美元计。基准／压力净值扣除全部负债及情景税费、处置费、现金消耗和其他索偿准备。"
             "折价为 1−市值÷对应正净值。净值非正时折价留空。状态使用 screen.py 的 30% 折价门槛。", "",
             "资产路径 " + "、".join(f"`{state}` {states[state]} 家" for state in ("numerical_match", "base_only", "no_match", "incomplete")) + "。"
             "[自动底稿](worksheets_auto.json) · [计算结果](worksheets_auto_validation.json)", "",
             "| 代码与原件 | 主档 | 市值 | P/NCAV | P/TBV | P/B | 基准净值／折价 | 压力净值／折价 | F-Score | 排雷 | 180 天 8-K 摘要 |",
             "|---|---|---:|---:|---:|---:|---:|---:|---|---|---|"]
    for (row, matches, events), result in zip(chosen, assessment["results"]):
        asset = result["routes"]["asset"]
        score = row.get("piotroski", {}).get("score_range") if row.get("f_score") is not None else None
        score_text = (str(score[0]) if score[0] == score[1] else f"{score[0]}–{score[1]}") + "/9" if score else "—"
        lead = next((e for e in events if e["item"] == "2.01"), events[0] if events else None)
        evidence = f'[{lead["filed"]} {disclosures.ITEMS[lead["item"]]}]({lead["url"]})' if lead else ("索引覆盖不足" if gaps[row["symbol"]] else "无相关索引")
        links = f'[{row["symbol"]}]({row["filing_url"]})'
        stats = [book_value_report.display(row.get(field)) for field in ("p_to_ncav", "p_to_tbv", "p_to_b")]
        scenarios = [f"{dollar(asset.get(day+'_nav'))}／{percentage(asset.get(day+'_discount'))}" for day in ("base", "stress")]
        lines.append("| " + " | ".join(map(cell, [links, matches[0], dollar(row["market_cap_usd"]), *stats, *scenarios,
                                                  score_text, row["tier_3_status"], evidence])) + " |")
    lines += ["", "## 公司速览及申报变动", ""]
    for (row, matches, events), result in zip(chosen, assessment["results"]):
        key = row["symbol"]
        asset = result["routes"]["asset"]
        badges = "、".join(matches)
        lines += [f"### {key} · {row.get('issuer_name') or key}", "",
                  f"SEC 行业 {row.get('sic_description') or '待核'}。符合 {badges}。同日常规收盘价 {row['as_traded_close']} 美元，"
                  f"本档依据的财报期末为 {row['period_end']}。年化自由现金流 {dollar(row['cash_runway'].get('annualized_fcf_usd'))} 百万美元，"
                  f"近 180 天融资披露 {row['dilution_count']} 份。试算状态 `{asset['status']}`。"]
        if row["tier_3_status"] == "caution":
            lines.append("第三层待核项 " + book_value_report.share(row["flags"]) + "。")
        if asset["status"] == "incomplete":
            lines.append(f"试算待补 {asset.get('reason', '见底稿')}。")
        if previous[key]:
            period, link, changes = previous[key]
            if changes:
                movement = "、".join(f"{label} {dollar(old)} → {dollar(new)}" for label, old, new in changes)
                lines.append(f"相对上一报告期的变动（百万美元）为 {movement}。[上一期申报 {period}]({link})")
        else:
            lines.append("缺少可比上期数据。")
        if gaps[key]:
            lines.append("SEC 事项索引覆盖不足。")
        if any(e["item"] == "2.01" and e["filed"] > row["period_end"] for e in events):
            lines.append("报告期后有 Item 2.01，试算仍基于表列期末余额，须核实交易是否已影响现金和净资产。")
        if any(e["item"] == "2.02" and e["filed"] > row["filed"] for e in events):
            lines.append("定期报告后另有业绩公告。核对是否披露更新的资产负债表或股数。")
        # The full item coverage is retained below; show only a short excerpt per original.
        for event in events:
            excerpt = event["text"]
            label = ("处置／清算措辞" if event["disposition"] else "收购措辞" if event["acquisition"]
                     else disclosures.ITEMS[event["item"]])
            details = f"（原文节选「{cell(excerpt)}…」）" if excerpt else "（原文未缓存或未定位到段落）"
            lines.append(f"- {event['filed']} · {label} {details}。[Item {event['item']}]({event['url']})")
        lines.append("")
    return "\n".join(lines) + "\n"


def run(scan_dir, as_of, top=20, *, user_agent=None, snapshots=None):
    if not 1 <= top <= 20:
        raise ValueError("--top must be between 1 and 20")
    data = export_worksheet.load_scan(scan_dir)
    chosen, previous, gaps = research(scan_dir, data, as_of, top, user_agent, snapshots)
    worksheet = export_worksheet.export(scan_dir, symbols=[r["symbol"] for r, _, _ in chosen], auto=True,
                                        snapshots=snapshots, scan_data=data)
    for (row, _, events), issuer in zip(chosen, worksheet["issuers"]):
        items = [f"期后 Item 2.01 {e['filed']}。重新勾稽现金、购入或售出资产和承接负债。{e['url']}"
                 for e in events if e["item"] == "2.01" and e["filed"] > row["period_end"]]
        issuer["open_items"].extend(items)
        issuer["routes"]["asset"]["open_items"].extend(items)
    raw = (json.dumps(worksheet, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    assessed = screen.run(raw)
    with tempfile.TemporaryDirectory(dir=scan_dir, prefix=".daily-") as stage:
        stage = Path(stage)
        (stage / "worksheets_auto.json").write_bytes(raw)
        encoded = json.dumps(assessed, default=str, ensure_ascii=False, indent=2, allow_nan=False)
        (stage / "worksheets_auto_validation.json").write_text(encoded + "\n", encoding="utf-8")
        (stage / "daily_candidates.md").write_text(render(as_of, chosen, previous, gaps, assessed, top), encoding="utf-8")
        for name in ("worksheets_auto.json", "worksheets_auto_validation.json", "daily_candidates.md"):
            os.replace(stage / name, scan_dir / name)
    return len(chosen)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--scan-dir", type=Path, help="cache/output directory, defaults to scans/<as-of>")
    parser.add_argument("--top", type=int, default=20)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="run the full upstream scan and fetch SEC originals")
    mode.add_argument("--fetch-filings", action="store_true", help="reuse completed Layer 1–3 files and fetch SEC originals")
    parser.add_argument("--snapshots", type=Path, help="optional offline SEC snapshots directory")
    args = parser.parse_args()
    try:
        cutoff = sec_facts.iso_date(args.as_of)
        if not 1 <= args.top <= 20:
            raise ValueError("--top must be between 1 and 20")
        scan_dir = args.scan_dir or PROJECT / "scans" / cutoff
        agent = os.getenv("SEC_USER_AGENT") if args.live or args.fetch_filings else None
        if (args.live or args.fetch_filings) and not agent:
            raise ValueError("online mode requires SEC_USER_AGENT with name and contact email")
        if args.live:
            command = [sys.executable, "-B", str(PROJECT / "scripts" / "run_scan.py"), "--as-of", cutoff,
                       "--live", "--daily-inputs-only", "--output-dir", str(scan_dir)]
            if args.snapshots is not None:
                command.extend(("--snapshots", str(args.snapshots)))
            subprocess.run(command, check=True)
        count = run(scan_dir, cutoff, args.top, user_agent=agent, snapshots=args.snapshots)
        print(f"Wrote {count} candidates to {scan_dir / 'daily_candidates.md'}")
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"daily_scan: {exc}\n")


if __name__ == "__main__":
    main()
