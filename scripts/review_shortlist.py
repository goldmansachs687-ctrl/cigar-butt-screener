#!/usr/bin/env python3
"""Render an adjudicated shortlist against the published daily roster and SEC evidence."""
import argparse
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import daily_scan
import screen
from sec_facts import cik_number, iso_date


def source_link(source, cik, cutoff):
    url = source["url"]
    link = urlsplit(url)
    if (link.scheme != "https" or link.netloc != "www.sec.gov"
            or not re.fullmatch(rf"/Archives/edgar/data/{int(cik)}/[0-9]{{18}}/[\w.\-/]+", link.path)
            or ".." in link.path.split("/") or iso_date(source["filed"]) > cutoff):
        raise ValueError(f"Invalid or post-cutoff SEC evidence for CIK {cik}: {url}")
    locator = screen.nonblank(source.get("locator"), "SEC locator")
    return f"[{locator}]({url})"


# A portable projection of the original layer-three report. Keep the fields consumed
# by daily_scan.eligible so the decision about mild warnings stays in one place.
POOL_FIELDS = ("symbol", "cik", "issuer_name", "sector_bucket", "tier_3_status", "flags",
               "dilution_count", "accession", "period_end", "filed", "filing_url", "form")
POOL_FILE = "review_risk_pool.json"


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=screen.unique_object)


def risk_projection(raw):
    report = json.loads(raw, object_pairs_hook=screen.unique_object)
    rows = []
    for candidate in report["candidates"]:
        row = {key: candidate[key] for key in POOL_FIELDS}
        row["cash_runway"] = {"annualized_fcf_usd": candidate["cash_runway"].get("annualized_fcf_usd")}
        rows.append(row)
    if len(rows) != report["candidate_count"] or len({cik_number(r["cik"]) for r in rows}) != len(rows):
        raise ValueError("Incomplete or duplicate layer-three population.")
    return dict(as_of=report["as_of_eod"], source_sha256=hashlib.sha256(raw).hexdigest(), candidates=rows)


def review_members(folder, data, cutoff):
    daily = daily_scan.previous_scan(folder, cutoff)
    if not daily["complete"] or daily["as_of"] != cutoff:
        raise ValueError("The full daily roster must have the same cutoff as the review.")
    scope = data.get("scope", "daily")
    if scope == "daily":
        return daily["members"]
    if scope != "eligible_layer_three":
        raise ValueError("Unrecognized review scope.")
    raw = (folder / POOL_FILE).read_bytes()
    if hashlib.sha256(raw).hexdigest() != data["population_sha256"]:
        raise ValueError("The risk pool digest does not match the review.")
    pool = json.loads(raw, object_pairs_hook=screen.unique_object)
    if iso_date(pool["as_of"]) != cutoff:
        raise ValueError("Mismatched layer-three cutoff.")
    original = folder / "tier3_filtered.json"
    if original.is_file() and risk_projection(original.read_bytes()) != pool:
        raise ValueError("Risk pool differs from the original layer-three report.")
    members = {}
    for row in pool["candidates"]:
        if daily_scan.eligible(row, cutoff):
            cik = cik_number(row["cik"])
            if cik in members:
                raise ValueError("Duplicate eligible issuer.")
            members[cik] = dict(row, tier=daily["members"].get(cik, {}).get("tier"))
    if not daily["members"].keys() <= members.keys():
        raise ValueError("Daily roster is outside this risk pool.")
    return members


def render(folder):
    data = json.loads((folder / "review_decisions.json").read_bytes(), object_pairs_hook=screen.unique_object)
    cutoff = iso_date(data["as_of"])
    members = review_members(folder, data, cutoff)
    decisions = {}
    for row in data["issuers"]:
        cik = cik_number(row["cik"])
        member = members.get(cik)
        if not member or member["symbol"] != row["symbol"] or cik in decisions:
            raise ValueError(f"Duplicate or mismatched issuer: {row['symbol']}")
        for key in ("business", "reason", "risk", "trigger"):
            screen.nonblank(row.get(key), key)
        if row["decision"] not in {"入选", "观察", "排除"} or not row["sources"]:
            raise ValueError(f"Missing decision or evidence: {row['symbol']}")
        links = [source_link(s, cik, cutoff) for s in row["sources"]]
        for related in row.get("related_sources", []):
            relation = screen.nonblank(related.get("relationship"), "relationship to reviewed issuer")
            links.append(relation + " " + source_link(related, cik_number(related["cik"]), cutoff))
        if data.get("scope") == "eligible_layer_three":
            screen.nonblank(row.get("cheap"), "discount explanation")
        label = ("原 " + member["tier"] + " 档") if member["tier"] else (
            "排雷通过" if member["tier_3_status"] == "pass" else "轻度风险")
        decisions[cik] = (row, label, links)
    if set(decisions) != set(members):
        raise ValueError("Review does not cover every published issuer.")
    count = sum(row["decision"] == "入选" for row, _, _ in decisions.values())
    out = [f"# 普通股终选名单 · {cutoff}", "",
           f"**复核 {len(decisions)} 家，正式入选 {count} 家。** {data['conclusion']}", "",
           data["criteria"], "", data["evidence_note"], ""]
    for decision, title in [("入选", "正式入选"), ("观察", "观察名单与晋级条件"), ("排除", "其余公司的排除依据")]:
        out += ["## " + title, ""]
        rows = [(row, tier, links) for row, tier, links in decisions.values() if row["decision"] == decision]
        if not rows:
            out += ["本期无。", ""]
            continue
        for row, tier, links in rows:
            out += [f"### {row['symbol']} · {row['name']}（{tier}）", "",
                    f"**做什么**　{row['business']}", "",
                    *([f"**为什么便宜或看起来便宜**　{row['cheap']}", ""] if row.get("cheap") else []),
                    f"**{decision}理由**　{row['reason']}", "",
                    f"**最大风险**　{row['risk']}", "",
                    f"**复核触发点**　{row['trigger']} {' · '.join(links)}", ""]
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-dir", type=Path, required=True)
    parser.add_argument("--export-risk-pool", action="store_true",
                        help="export the dated layer-three population for an uncapped research review")
    args = parser.parse_args()
    output = args.scan_dir / "final_shortlist.md"
    try:
        if args.export_risk_pool:
            pool = risk_projection((args.scan_dir / "tier3_filtered.json").read_bytes())
            (args.scan_dir / POOL_FILE).write_text(json.dumps(pool, ensure_ascii=False, indent=2) + "\n",
                                                   encoding="utf-8")
            return
        text = render(args.scan_dir)
    except (ValueError, KeyError, OSError) as error:
        parser.exit(1, f"Invalid review: {error}\n")
    output.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
