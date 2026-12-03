#!/usr/bin/env python3
"""Render an adjudicated shortlist against the published daily roster and SEC evidence."""
import argparse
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


def render(folder):
    data = json.loads((folder / "review_decisions.json").read_bytes(), object_pairs_hook=screen.unique_object)
    cutoff = iso_date(data["as_of"])
    roster = daily_scan.previous_scan(folder, cutoff)
    if not roster["complete"] or roster["as_of"] != cutoff:
        raise ValueError("The full daily roster must have the same cutoff as the review.")
    decisions = {}
    for row in data["issuers"]:
        cik = cik_number(row["cik"])
        member = roster["members"].get(cik)
        if not member or member["symbol"] != row["symbol"] or cik in decisions:
            raise ValueError(f"Duplicate or mismatched issuer: {row['symbol']}")
        for key in ("business", "reason", "risk", "trigger"):
            screen.nonblank(row.get(key), key)
        if row["decision"] not in {"入选", "观察", "排除"} or not row["sources"]:
            raise ValueError(f"Missing decision or evidence: {row['symbol']}")
        links = [source_link(s, cik, cutoff) for s in row["sources"]]
        decisions[cik] = (row, member["tier"], links)
    if set(decisions) != set(roster["members"]):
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
            out += [f"### {row['symbol']} · {row['name']}（原 {tier} 档）", "",
                    f"**做什么**　{row['business']}", "",
                    f"**{decision}理由**　{row['reason']}", "",
                    f"**最大风险**　{row['risk']}", "",
                    f"**复核触发点**　{row['trigger']} {' · '.join(links)}", ""]
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-dir", type=Path, required=True)
    args = parser.parse_args()
    output = args.scan_dir / "final_shortlist.md"
    try:
        text = render(args.scan_dir)
    except (ValueError, KeyError, OSError) as error:
        parser.exit(1, f"Invalid review: {error}\n")
    output.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
