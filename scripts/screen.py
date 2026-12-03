#!/usr/bin/env python3
"""Evaluate evidence-backed common equity values. Standard-library, end-of-day research."""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

ZERO = Decimal(0)
ONE = Decimal(1)
DEDUCTIONS = ("liabilities", "preferred", "outside_interests", "incremental_tax",
              "disposal_cost", "cash_burn", "other_claims")
ROUTES = ("ncav", "asset", "holdco")


class Gap(ValueError):
    """A missing, mismatched or ambiguous input."""


def required(obj, key):
    if not isinstance(obj, dict) or key not in obj or obj[key] is None:
        raise Gap(f"missing {key}")
    return obj[key]


def nonblank(value, label):
    if not isinstance(value, str) or not value.strip():
        raise Gap(f"missing or blank {label}")
    return value.strip()


def day(value):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise Gap(f"invalid ISO date: {value!r}")


def number(value):
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation):
        raise Gap(f"invalid decimal: {value!r}")
    if not result.is_finite() or abs(result) > Decimal("1e50") or result < 0:
        raise Gap(f"expected finite nonnegative decimal: {value!r}")
    return result


def distinct_rows(obj, key, *, allow_empty=False):
    rows = required(obj, key)
    if not isinstance(rows, list) or (not rows and not allow_empty):
        raise Gap(f"{key} must be a {'possibly empty ' if allow_empty else 'nonempty '}list")
    ids = [nonblank(required(row, "id"), key + ".id") for row in rows]
    if any(row["id"] != clean for row, clean in zip(rows, ids)):
        raise Gap(f"{key}: trim whitespace from each id")
    if len(ids) != len(set(ids)):
        raise Gap(f"duplicate economic interest in {key}")
    return rows


class Ledger:
    def __init__(self, issuer, as_of, max_age):
        self.as_of = as_of
        self.period = day(required(issuer, "period_end"))
        if self.period > as_of:
            raise Gap("period_end is after the research cutoff")
        self.currency = nonblank(required(issuer, "currency"), "currency")
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise Gap("use an ISO currency code")
        self.sources = required(issuer, "sources")
        self.max_age = max_age
        self.trail = {}

    def fact(self, obj, key, path, unit, *, period=False, quote=False):
        name = path + "." + key
        try:
            fact = required(obj, key)
            value = number(required(fact, "v"))
            if required(fact, "unit") != unit:
                raise Gap(f"expected unit {unit}")
            sid = nonblank(required(fact, "src"), "src")
            if sid != fact["src"]:
                raise Gap("trim whitespace from source ID")
            source = required(self.sources, sid)
            url = urlsplit(nonblank(required(source, "url"), "source URL"))
            is_web = url.scheme == "https" and bool(url.netloc)
            is_archive = (url.scheme == "archive" and not url.netloc and url.path
                          and not Path(url.path).is_absolute() and ".." not in Path(url.path).parts
                          and re.fullmatch(r"[0-9a-f]{64}", str(source.get("sha256", ""))))
            if not (is_web or is_archive):
                raise Gap("source needs an HTTPS link or a hashed archive:relative/path")
            nonblank(required(source, "locator"), "source locator")
            kind = nonblank(required(source, "kind"), "source kind")
            if unit == "shares" and kind not in {"filing", "shares", "issuer_disclosure"}:
                raise Gap("quantity requires a disclosed share count")
            if path == "ncav" and key in {"current_assets", "total_liabilities"} and kind != "filing":
                raise Gap("reported totals require a filing")
            if source.get("kind") == "assumption":
                nonblank(required(source, "rationale"), "assumption rationale")
            obs, pub = day(required(source, "observed")), day(required(source, "available"))
            if not obs <= pub <= self.as_of:
                raise Gap("observation/publication outside cutoff")
            if (self.as_of - obs).days > self.max_age:
                raise Gap("observation exceeds configured maximum age")
            if period and obs != self.period:
                raise Gap("balance-sheet dates differ")
            if quote and (obs != self.as_of or source.get("kind") != "raw_close"):
                raise Gap("requires same-session unadjusted regular close")
            if unit == "ratio" and value > ONE:
                raise Gap("recovery must be between 0 and 1")
            self.trail[name] = {"v": value, "unit": unit, "src": sid}
            return value
        except Gap as exc:
            raise Gap(f"{name}: {exc}") from exc

    def market_cap(self, issuer):
        if issuer.get("all_common_classes") is not True:
            raise Gap("confirm all economic common share classes in all_common_classes")
        total = ZERO
        for row in distinct_rows(issuer, "equity"):
            path = "equity." + row["id"]
            shares = self.fact(row, "shares", path, "shares")
            close = self.fact(row, "close", path, self.currency + "/share", quote=True)
            if shares <= 0 or close <= 0:
                raise Gap(f"{path}: shares and closing price must be positive")
            total += shares * close
        return total


def discount(cap, nav):
    return ONE - cap / nav if nav > 0 else None


def ncav(data, book, cap, result):
    if required(data, "basis") != "consolidated":
        raise Gap("ncav requires consolidated financial statements")
    def balance(k):
        return book.fact(data, k, "ncav", book.currency, period=True)
    upper = balance("current_assets") - balance("total_liabilities")
    def filing_for(key):
        return book.sources[data[key]["src"]]["url"].split("#")[0]
    if filing_for("current_assets") != filing_for("total_liabilities"):
        raise Gap("map both statement totals to the same filed report")
    result["reported_ncav"] = upper
    if upper <= 0:
        result.update(status="no_match", reason="nonpositive NCAV before additional senior claims")
        return
    nav = upper - balance("preferred") - balance("outside_interests")
    if cap is None and nav > 0:
        result["common_ncav"] = nav
        raise Gap("positive common NCAV needs a complete ordinary-share market cap")
    result.update(common_ncav=nav, discount=discount(cap, nav),
                  status="numerical_match" if nav > 0 and 3 * cap <= 2 * nav else "no_match")


def value_assets(data, book, path, excluded):
    lines = []
    for row in distinct_rows(data, "assets", allow_empty=True):
        asset_id = row["id"]
        if asset_id in excluded:
            raise Gap("asset and listed lot share an economic interest: " + asset_id)
        prefix = path + ".assets." + asset_id
        amount = book.fact(row, "amount", prefix, book.currency)
        base = book.fact(row, "base", prefix, "ratio")
        stress = book.fact(row, "stress", prefix, "ratio")
        if stress > base:
            raise Gap(f"{prefix}: stress recovery exceeds base")
        lines.append({"id": asset_id, "base": amount * base, "stress": amount * stress})
    return lines


def net_asset_value(data, book, cap, result, route, minimum):
    allowed = {"parent_only"} if route == "holdco" else {"consolidated", "parent_only"}
    if required(data, "basis") not in allowed:
        raise Gap("unexpected accounting scope for " + route)
    lot_ids, marks, gross = set(), [], ZERO
    if route == "holdco":
        lots = distinct_rows(data, "lots")
        for row in lots:
            path = "holdco.lots." + row["id"]
            qty = book.fact(row, "shares", path, "shares")
            price = book.fact(row, "close", path, book.currency + "/share", quote=True)
            if qty <= 0 or price <= 0:
                raise Gap(f"{path}: economic shares and close must be positive")
            marks.append((row, path, qty * price))
            lot_ids.add(row["id"])
            gross += qty * price
        result.update(gross_listed_value=gross, gross_coverage=gross / cap,
                      gross_exceeds_cap=gross > cap, gross_discount=discount(cap, gross))
    nonblank(required(data, "scope_note"), route + ".scope_note")
    lines = value_assets(data, book, route, lot_ids)
    if route == "asset" and not lines:
        raise Gap("asset route needs at least one asset")
    for row, path, mark in marks:
        base = book.fact(row, "base", path, "ratio")
        stress = book.fact(row, "stress", path, "ratio")
        if stress > base:
            raise Gap(f"{path}: stress recovery exceeds base")
        lines.append({"id": row["id"], "base": mark * base, "stress": mark * stress})
    result["asset_bridge"] = lines
    deductions = required(data, "deductions")
    if not isinstance(deductions, dict) or set(deductions) - set(DEDUCTIONS):
        raise Gap("unknown deduction key; map additional claims to other_claims")
    costs = {}
    for key in DEDUCTIONS:
        item = required(deductions, key)
        path = route + ".deductions." + key
        base = book.fact(item, "base", path, book.currency)
        stress = book.fact(item, "stress", path, book.currency)
        if stress < base:
            raise Gap(f"{path}: stress deduction below base; retain a conservative cost")
        costs[key] = {"base": base, "stress": stress}
    result["deduction_bridge"] = costs
    for scenario in ("base", "stress"):
        nav = sum(line[scenario] for line in lines) - sum(cost[scenario] for cost in costs.values())
        result[scenario + "_nav"] = nav
        result[scenario + "_discount"] = discount(cap, nav)
    def meets(scenario):
        nav = result[scenario + "_nav"]
        return nav > 0 and cap <= (ONE - minimum) * nav
    result["status"] = "numerical_match" if meets("stress") else "base_only" if meets("base") else "no_match"


def evaluate(issuer, as_of, max_age, minimum):
    output = {"issuer": issuer.get("id") if isinstance(issuer, dict) else None,
              "routes": {}, "review": "not_human_verified"}
    try:
        nonblank(required(issuer, "id"), "issuer id")
        modes = required(issuer, "routes")
        if not isinstance(modes, dict) or not modes or set(modes) - set(ROUTES):
            raise Gap("routes must name at least one of ncav, asset, holdco")
        book = Ledger(issuer, as_of, max_age)
        output.update(currency=book.currency, period_end=str(book.period),
                      audit=book.trail, sources=book.sources)
    except Gap as exc:
        output.update(status="incomplete", reason=str(exc))
        return output
    cap = None
    try:
        cap = book.market_cap(issuer)
        output["market_cap"] = cap
        share_dates = [book.sources[row["shares"]["src"]]["observed"] for row in issuer["equity"]]
        output["market_cap_basis"] = ("same_date_share_counts" if all(day(d) == as_of for d in share_dates)
                                      else "estimated_from_prior_disclosed_share_counts")
    except Gap as exc:
        output.update(market_cap=None, market_data_gap=str(exc))
    for route, data in modes.items():
        result = {}
        try:
            open_items = data.get("open_items", []) if isinstance(data, dict) else []
            if not isinstance(open_items, list) or not all(isinstance(x, str) and x.strip() for x in open_items):
                raise Gap("open_items must be a list of unresolved material questions")
            result["open_items"] = open_items
            if isinstance(data, dict) and "post_period_mna" in data:
                events = distinct_rows(data, "post_period_mna")
                for event in events:
                    filed = day(required(event, "filed"))
                    link = urlsplit(nonblank(required(event, "url"), "8-K URL"))
                    if not book.period < filed <= as_of or link.scheme != "https" or link.hostname != "www.sec.gov":
                        raise Gap("M&A hold requires an in-cutoff post-period SEC filing")
                result.update(status="post_period_mna_pending", post_period_mna=events,
                              reason="Update affected statement balances before using a liquidation estimate.")
            elif route == "ncav":
                ncav(data, book, cap, result)
            else:
                if cap is None:
                    raise Gap(output["market_data_gap"])
                net_asset_value(data, book, cap, result, route, minimum)
        except Gap as exc:
            state = "gross_lead_only" if result.get("gross_exceeds_cap") else "incomplete"
            result.update(status=state, reason=str(exc))
        if result.get("open_items") and result["status"] in {"numerical_match", "base_only"}:
            result["disposition"] = "hold_for_material_questions"
        output["routes"][route] = result
    if cap is None and any(r["status"] == "incomplete" for r in output["routes"].values()):
        output.update(status="incomplete", reason=output["market_data_gap"])
    return output


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Gap(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def run(raw):
    doc = json.loads(raw, parse_float=Decimal, object_pairs_hook=unique_object)
    if required(doc, "version") != 1:
        raise Gap("expected input version 1")
    as_of = day(required(doc, "as_of"))
    minimum = number(doc.get("min_discount", "0.30"))
    age = doc.get("max_age_days", 180)
    if minimum >= 1 or type(age) is not int or age < 0:
        raise Gap("min_discount must be in [0,1); max_age_days a nonnegative integer")
    rows = distinct_rows(doc, "issuers", allow_empty=True)
    results = [evaluate(row, as_of, age, minimum) for row in rows]
    counts = Counter(result["status"] for row in results for result in row["routes"].values())
    return {"version": 1, "as_of": str(as_of), "cutoff": "local market end of day",
            "input_sha256": hashlib.sha256(raw).hexdigest(), "min_discount": minimum,
            "max_age_days": age, "issuer_count": len(rows), "route_counts": counts,
            "incomplete_issuer_count": sum(r.get("status") == "incomplete" for r in results),
            "results": results}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", type=Path)
    args = ap.parse_args()
    try:
        out = run(args.input.read_bytes())
        print(json.dumps(out, default=str, indent=2, ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as exc:
        sys.exit(f"Invalid input: {exc}")


if __name__ == "__main__":
    main()
