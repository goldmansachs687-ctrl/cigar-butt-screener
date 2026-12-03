#!/usr/bin/env python3
"""End-to-end 4-layer US small-cap cigar-butt scanner.

Chains:
  Layer 1: build_universe.py (US common stocks < max_cap & liquidity filter)
  Layer 2: smallcap.py (NCAV, net cash, listed stakes, corporate events)
  Layer 3: trap_filter.py (cash-burn runway, Piotroski F-Score, dilution check)
And renders a concise Markdown funnel summary for Layer 4 human/AI verification.
"""
import argparse
import csv
import hashlib
import tempfile
from contextlib import ExitStack
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

import build_universe
import book_value_report
import book_value_screen
import final_shortlist
import sec_facts
import smallcap
import trap_filter
import us_sessions


def render_markdown_summary(as_of, l1_stats, l2_report, l3_report):
    cov = l2_report["coverage"]
    rs = l2_report["route_summary"]
    lines = [
        f"# 美股小盘烟蒂股分层扫描报告（估值日：{as_of}）",
        "",
        "## 漏斗统计",
        "",
        f"- **第 1 层（自动建池与流动性）**：候选 `{l1_stats['input_candidates']}` 家 → 入池 `{l1_stats['selected']}` 家"
        f"（缺报价 {l1_stats['missing_quote']}、低成交额 {l1_stats['below_min_dollar_volume']}、缺股本 {l1_stats['missing_shares']}、超市值上限 {l1_stats['above_max_cap']}）",
        f"- **第 2 层（SEC 四路初筛）**：有效入池 `{cov['in_scope']}` 家（nano: {cov['size_bands']['nano']}, micro: {cov['size_bands']['micro']}, small: {cov['size_bands']['small']}）→ "
        f"NCAV 命中 `{rs['ncav']['hits']}`、净现金命中 `{rs['net_cash']['hits']}`、持股命中 `{rs['listed_stakes']['hits']}`、事件命中 `{rs['corporate_events']['hits']}`。四路线索共 `{len(l2_report['candidates'])}` 家",
        f"- 账面折价筛选命中 `{len(l2_report['book_value_screen']['candidates'])}` 家，与以上四路合并去重后，送第三层 `{l3_report['candidate_count']}` 家。[账面折价排名与逐笔原件](book_value_candidates.md)",
        f"- **第 3 层（排雷与质量过滤）**：通过 `{l3_report['status_counts'].get('pass', 0)}` 家、"
        f"需谨慎 `{l3_report['status_counts'].get('caution', 0)}` 家、"
        f"高危陷阱 `{l3_report['status_counts'].get('trap_flagged', 0)}` 家",
        "",
        "## 第三层候选清单（含原四路线索）",
        "",
    ]
    for bucket, label in book_value_report.SECTORS.items():
        rows = [r for r in l3_report["candidates"] if r["sector_bucket"] == bucket]
        lines += [f"### {label}（{len(rows)}）", ""]
        if not rows:
            lines += ["本组没有线索。", ""]
            continue
        lines += ["| 代码 | SIC · 行业 | 市值档 | 总市值 (USD) | 第 2 层命中 | 第 3 层结论 | 现金续航 (月) | F-Score | 排雷标记 |",
                  "|---|---|---|---:|---|---|---:|---:|---|"]
        for c in rows:
            runway = c["cash_runway"]["runway_months"]
            runway_str = "正 FCF" if book_value_report.positive_fcf(c) else (str(runway) if runway is not None else "未知")
            score = c["piotroski"]
            low, high = score["score_range"]
            f_str = "未知" if score["f_score"] is None else f"{low}/9" if low == high else f"{low}–{high}/9"
            hits = ", ".join(c["hit_routes"]) or ("线索 " + ",".join(c["leads_to_check"]))
            flags = "、".join(c["flags"]) or "无"
            lines.append(f"| {c['symbol']} | {book_value_report.industry(c)} | {c['size_band'] or '-'} | {c['market_cap_usd']} | "
                         f"{hits} | {c['tier_3_status']} | {runway_str} | {f_str} | {flags} |")
        lines.append("")
    lines.append("")
    return final_shortlist.link_from_summary("\n".join(lines), as_of)


PROJECT = Path(__file__).resolve().parents[1]


def json_file(path, obj):
    with path.open("w", encoding="utf-8") as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def scan(args):
    cutoff = sec_facts.iso_date(args.as_of)
    if us_sessions.assess(cutoff)["status"] == "closed":
        raise ValueError(f"{cutoff} is not a US trading session")
    if args.live and not args.user_agent:
        raise ValueError("--live requires SEC_USER_AGENT or --user-agent")
    bulk_generation = getattr(args, "bulk_generation", None)
    if args.snapshots and bulk_generation is not None:
        raise ValueError("choose either --snapshots or --bulk-generation for SEC financial data")
    if not args.live and not args.snapshots and not args.bulk_offline and bulk_generation is None:
        raise ValueError("provide --live, --snapshots, --bulk-offline or --bulk-generation")
    if not 0 <= args.max_age_days <= 180:
        raise ValueError("book-value balance-sheet age must be between 0 and 180 days")
    if args.workers < 1 or args.workers > 12 or (args.max_symbols is not None and args.max_symbols < 1):
        raise ValueError("workers must be 1–12 and max-symbols must be positive")
    cap, volume = Decimal(args.max_cap), Decimal(args.min_dollar_volume)
    if not (Decimal(0) < cap <= Decimal(2000000000) and volume >= Decimal(50000)):
        raise ValueError("book-value scan requires a positive cap ceiling up to 2B and dollar volume at least 50,000")

    out = args.output_dir
    out.parent.mkdir(parents=True, exist_ok=True)
    directory_dir = args.directory_dir or args.market_cache / cutoff
    if args.tickers_csv:
        candidates = build_universe.load_candidates_from_csv(args.tickers_csv, limit=args.max_symbols)
    elif args.directory_dir or all((directory_dir / f).is_file() for f in (
            "company_tickers_exchange.json", "nasdaqlisted.txt", "otherlisted.txt")):
        candidates = build_universe.directory_candidates(directory_dir, cutoff, args.max_symbols)
    elif args.live:
        candidates = build_universe.load_candidates_live(args.user_agent, limit=args.max_symbols,
                                                        as_of=cutoff, cache_dir=args.market_cache)
    else:
        raise ValueError("offline scan requires --tickers-csv or a dated --directory-dir")
    universe_scope = getattr(candidates, "coverage", {"universe_provenance": "user_supplied_list", "attempted": len(candidates)})

    with ExitStack() as stack:
        bulk, generation = None, None
        snapshots = args.snapshots
        if snapshots is None:
            import sync_sec_bulk
            selected = sync_sec_bulk.sync(args.bulk_cache, args.user_agent, offline=args.bulk_offline, generation=bulk_generation)
            bulk = stack.enter_context(sync_sec_bulk.BulkStore(args.bulk_cache, generation=selected["generation"]))
            generation = bulk.manifest
        print(f"Layer 1: screening {len(candidates)} directory candidates", file=sys.stderr, flush=True)
        rows, stats = build_universe.build_rows(candidates, cutoff, user_agent=args.user_agent, snapshots_dir=snapshots,
            yahoo_dir=args.yahoo_dir, max_cap=cap, min_dollar_volume=volume, live=args.live,
            bulk=bulk, strict=True, workers=args.workers, cache_dir=args.market_cache)
        extraction = None
        if bulk is not None:
            print(f"SEC: materializing snapshots for {len(rows)} eligible issuers", file=sys.stderr, flush=True)
            extraction = bulk.materialize([row["cik"] for row in rows], as_of=cutoff)
            snapshots = Path(extraction["snapshots_dir"])
        if not rows:
            diagnostic = {"as_of": cutoff, "security_directory": universe_scope, "layer1": stats}
            out.mkdir(parents=True, exist_ok=True)
            json_file(out / "layer1_no_eligible_rows.json", diagnostic)
            raise ValueError("no eligible rows; inspect layer1_no_eligible_rows.json for coverage and source failures")

        with tempfile.TemporaryDirectory(prefix=".scan-", dir=out.parent) as tmp:
            stage = Path(tmp) / "deliverables"
            stage.mkdir()
            universe = stage / "universe.csv"
            build_universe.write_universe_csv(universe, rows)
            l2_args = argparse.Namespace(universe=universe, as_of=cutoff, universe_date=cutoff, nano_cap="50000000",
                    micro_cap="300000000", max_cap=str(cap), snapshots=snapshots, live=False, user_agent=None,
                    evidence=None, filings=None, max_ratio=args.max_ratio, max_age_days=args.max_age_days, archive_dir=None)
            print("Layer 2: evaluating SEC filings and book discounts", file=sys.stderr, flush=True)
            l2 = smallcap.run(l2_args)
            eligible = {r["cik"] for r in l2["results"] if r["eligibility"] == "in_scope"}
            book = book_value_screen.screen_universe([r for r in rows if r["cik"] in eligible], cutoff,
                                                     snapshots, max_age_days=args.max_age_days)
            l2.update(report_version=2, book_value_screen=book, security_directory=universe_scope, layer1=stats,
                      min_dollar_volume=str(volume), sec_bulk=generation, sec_extraction=extraction,
                      trap_filter_inputs=book_value_report.join_for_traps(l2["candidates"], book["results"]))
            l2_path = stage / "smallcap_report.json"
            json_file(l2_path, l2)
            print(f"Layer 3: reviewing {len(l2['trap_filter_inputs'])} distinct issuers", file=sys.stderr, flush=True)
            l3 = trap_filter.run(argparse.Namespace(report=l2_path, snapshots=snapshots, live=False, user_agent=None,
                    as_of=cutoff, min_runway_months=args.min_runway_months, min_f_score=args.min_f_score,
                    dilution_lookback_days=args.dilution_lookback_days))
            l3.update(report_version=2, source_report_sha256=hashlib.sha256(l2_path.read_bytes()).hexdigest())
            l3["candidates"].sort(key=lambda r: (0, *book_value_report.ranking(r)) if r.get("book_hit_routes") else (1,))
            json_file(stage / "tier3_filtered.json", l3)
            daily_only = getattr(args, "daily_inputs_only", False)
            if not daily_only:
                shortlist = final_shortlist.render(l2, l3, final_shortlist.read_review(out),
                                                   final_shortlist.worksheet_links(out, stage, cutoff))
                (stage / "final_shortlist.md").write_text(shortlist, encoding="utf-8")
                (stage / "book_value_candidates.md").write_text(book_value_report.render(l2, l3), encoding="utf-8")
                (stage / "scan_summary.md").write_text(render_markdown_summary(cutoff, stats, l2, l3), encoding="utf-8")
            if out.exists():
                for file in stage.iterdir():
                    os.replace(file, out / file.name)
            else:
                os.replace(stage, out)
    result = {"as_of": cutoff, "directory_candidates": len(candidates), "universe": len(rows),
              "book_candidates": len(book["candidates"]), "tier3_union_counts": l3["status_counts"]}
    if not daily_only:
        result.update(report=str(out / "book_value_candidates.md"), final_shortlist=str(out / "final_shortlist.md"))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of", required=True, metavar="YYYY-MM-DD", help="US trading session date")
    parser.add_argument("--output-dir", type=Path, required=True, help="directory for layered outputs")
    parser.add_argument("--max-cap", default="2000000000", help="exclusive max market cap in USD")
    parser.add_argument("--min-dollar-volume", default="50000", help="min 20d avg dollar volume in USD")
    parser.add_argument("--tickers-csv", type=Path, help="optional custom watchlist CSV (symbol,cik)")
    parser.add_argument("--snapshots", type=Path, help="local SEC snapshots dir")
    parser.add_argument("--yahoo-dir", type=Path, help="local Yahoo chart JSON dir for offline runs")
    parser.add_argument("--live", action="store_true", help="fetch live SEC & Yahoo data")
    parser.add_argument("--user-agent", default=os.getenv("SEC_USER_AGENT"))
    parser.add_argument("--max-symbols", type=int, help="optional cap on scanned symbols")
    parser.add_argument("--max-ratio", default="2/3", help="NCAV market cap / surplus ceiling")
    parser.add_argument("--max-age-days", type=int, default=180)
    parser.add_argument("--min-runway-months", type=float, default=12.0)
    parser.add_argument("--min-f-score", type=int, default=3)
    parser.add_argument("--dilution-lookback-days", type=int, default=180)
    parser.add_argument("--bulk-cache", type=Path, default=PROJECT / "scans" / "_sec_bulk")
    parser.add_argument("--bulk-offline", action="store_true", help="reuse local SEC archives without syncing")
    parser.add_argument("--bulk-generation", metavar="ID", help="use this archived SEC generation offline")
    parser.add_argument("--market-cache", type=Path, default=PROJECT / "scans" / "_market_cache")
    parser.add_argument("--directory-dir", type=Path, help="dated Nasdaq directories and SEC exchange mapping")
    parser.add_argument("--workers", type=int, default=6, help="concurrent Layer 1 workers (1–12)")
    parser.add_argument("--daily-inputs-only", action="store_true", help="prepare dated Layer 1–3 data for daily_scan.py")
    args = parser.parse_args()

    try:
        print(json.dumps(scan(args), ensure_ascii=False, indent=2))
    except (ValueError, OSError, ArithmeticError, csv.Error) as exc:
        parser.exit(2, f"run_scan: {exc}\n")


if __name__ == "__main__":
    main()
