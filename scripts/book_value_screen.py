"""Point-in-time book-value screens against the same filed US GAAP balance sheet."""
from collections import Counter
from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from pathlib import Path

import sec_facts
from issuer_sector import as_of_fields

INTANGIBLE_TAGS = ("Goodwill", "IntangibleAssetsNetExcludingGoodwill", "IntangibleAssetsNetIncludingGoodwill",
                   "FiniteLivedIntangibleAssetsNet", "IndefiniteLivedIntangibleAssetsExcludingGoodwill")
CURRENT_NONINTANGIBLES = ("CashAndCashEquivalentsAtCarryingValue", "ShortTermInvestments", "AccountsReceivableNetCurrent",
                          "InventoryNet")
PPE = "PropertyPlantAndEquipmentNet"
TAGS = ("Assets", "AssetsNoncurrent", "Liabilities", "LiabilitiesCurrent", "LiabilitiesNoncurrent", "AssetsCurrent", "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "PreferredStockLiquidationPreference",
        "PreferredStockValue", "MinorityInterest", "RedeemableNoncontrollingInterestEquityCarryingAmount",
        *INTANGIBLE_TAGS, *CURRENT_NONINTANGIBLES, PPE)


def usd_balances(companyfacts, filing, *, tags=TAGS):
    period, filed, accession, form = filing
    gaap = companyfacts.get("facts", {}).get("us-gaap", {})
    values, conflicting = {}, []
    for tag in tags:
        distinct = {Decimal(str(o["val"])) for o in gaap.get(tag, {}).get("units", {}).get("USD", [])
                    if o.get("start") is None and o.get("end") == period and o.get("filed") == filed
                    and o.get("accn") == accession and o.get("form") == form and o.get("val") is not None}
        if len(distinct) == 1 and next(iter(distinct)).is_finite():
            values[tag] = distinct.pop()
        elif distinct:
            conflicting.append(tag)
    return values, conflicting


def ratio(cap, denominator):
    return str(cap / denominator) if denominator is not None and denominator > 0 else None


def reconciled_total(values, unusable, total, first, second, flags):
    """Resolve a reported total or both exhaustive, nonoverlapping components from the selected filing."""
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
    """Return exact deduction, known minimum and its basis, without stacking a subtotal and its children."""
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
    result = {k: row.get(k) for k in ("symbol", "cik", "issuer_name", "size_band", "as_traded_close",
                                      "shares", "shares_date", "split_dates", "cap_calculation_basis", "estimate_note")}
    result.update(as_of_fields(row, as_of))
    result.update(market_cap_usd=row.get("market_cap", row.get("market_cap_usd")), flags=[], valuation_notes=[], hit_routes=[],
                  tier_3_status=None, runway_months=None, f_score=None, dilution_count=None,
                  status="insufficient", period_end=None, filing_url=None, ncav_usd=None, p_to_ncav=None,
                  book_value_usd=None, p_to_b=None, tangible_book_value_usd=None, tangible_book_value_upper_bound_usd=None,
                  intangibles_bound_basis=None, intangibles_upper_bound_basis=None, intangibles_lower_bound_usd=None,
                  intangibles_upper_bound_usd=None, intangibles_lower_to_equity=None, intangibles_upper_to_equity=None,
                  intangibles_to_equity_status="unknown", intangibles_residual_audit=None, p_to_tbv=None,
                  tbv_exact=False, liabilities_to_assets=None, below_book_value=None, below_tangible_book_value=None,
                  ncav_at_two_thirds=None)
    try:
        as_of = sec_facts.iso_date(as_of)
        cik = result["cik"] = sec_facts.cik_number(row["cik"])
        cap = Decimal(str(result["market_cap_usd"]))
        if not cap.is_finite() or cap <= 0 or row.get("currency", "USD") != "USD":
            raise ValueError("market cap must be positive USD")
        if any(row.get(k, as_of) != as_of for k in ("price_date", "universe_date")):
            raise ValueError("market-cap snapshot differs from scan date")
        if not result["size_band"]:
            result["size_band"] = "nano" if cap < 50000000 else "micro" if cap < 300000000 else "small"
        name = f"CIK{cik}.json"
        sources = sec_facts.Sources(None)
        path = Path(snapshots_dir) / "submissions" / name
        filing = sec_facts.select_filing(sources, cik, as_of, None, None, path)
        period, filed, accession, form = filing
        result.update(period_end=period, filed=filed, accession=accession, form=form,
                      filing_url=f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm")
        if (date.fromisoformat(as_of) - date.fromisoformat(period)).days > max_age_days:
            raise ValueError("stale balance sheet")
        facts = sources.read(f"{sec_facts.API}/api/xbrl/companyfacts/{name}", Path(snapshots_dir) / "companyfacts" / name)
        if sec_facts.cik_number(facts["cik"]) != cik:
            raise ValueError("wrong companyfacts CIK")
        if not result["issuer_name"]:
            result["issuer_name"] = facts.get("entityName")
        vals, conflicting = usd_balances(facts, filing)
        flags = result["flags"]
        flags.extend("conflicting_" + tag for tag in conflicting)
        unusable = set(conflicting)
        for tag, val in list(vals.items()):
            if val < 0 and tag not in ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                                       "MinorityInterest"):
                flags.append("invalid_negative_" + tag)
                unusable.add(tag)
                vals.pop(tag)
        result["value_inputs_usd"] = {tag: str(value) for tag, value in vals.items()}
        assets, result["assets_basis"] = reconciled_total(vals, unusable, "Assets", "AssetsCurrent", "AssetsNoncurrent", flags)
        liabilities, result["liabilities_basis"] = reconciled_total(vals, unusable, "Liabilities", "LiabilitiesCurrent",
                                                                    "LiabilitiesNoncurrent", flags)
        current = vals.get("AssetsCurrent")
        equity = vals.get("StockholdersEquity")
        if equity is not None:
            result["book_value_basis"] = "StockholdersEquity"
        elif "StockholdersEquity" not in conflicting and assets is not None and liabilities is not None:
            equity = assets - liabilities
            result["book_value_basis"] = "Assets_minus_Liabilities"
            flags.append("residual_equity_may_include_noncontrolling_interests")
        for tag in ("PreferredStockLiquidationPreference", "PreferredStockValue", "MinorityInterest",
                    "RedeemableNoncontrollingInterestEquityCarryingAmount"):
            if vals.get(tag, 0) > 0:
                flags.append("review_" + tag)
        combined = vals.get("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")
        if combined is not None and "StockholdersEquity" in vals and combined != equity:
            flags.append("parent_and_consolidated_equity_differ")
        ncav = current - liabilities if current is not None and liabilities is not None else None
        intangibles, minimum_intangibles, basis = intangible_deduction(vals, unusable, flags)
        ceiling, ceiling_basis, bounds_status, result["intangibles_residual_audit"] = intangible_ceiling(
            vals, unusable, assets, result["assets_basis"], intangibles, minimum_intangibles, basis, flags)
        if bounds_status == "conflicting_inputs":
            intangibles = minimum_intangibles = basis = None
        ratio_status = bounds_status
        denominator = vals.get("StockholdersEquity")
        if bounds_status != "conflicting_inputs":
            if denominator is None:
                ratio_status = "unverified_equity" if equity is not None else "missing_equity"
            elif denominator <= 0:
                ratio_status = "nonpositive_equity"
        result.update(intangibles_lower_bound_usd=str(minimum_intangibles) if minimum_intangibles is not None else None,
                      intangibles_upper_bound_usd=str(ceiling) if ceiling is not None else None,
                      intangibles_upper_bound_basis=ceiling_basis, intangibles_to_equity_status=ratio_status,
                      intangibles_lower_to_equity=bounded_ratio(minimum_intangibles, denominator, ROUND_FLOOR),
                      intangibles_upper_to_equity=bounded_ratio(ceiling, denominator, ROUND_CEILING))
        result["intangibles_basis"] = basis if intangibles is not None else None
        result["intangibles_bound_basis"] = basis
        tbv_exact = equity is not None and intangibles is not None
        tbv = equity - intangibles if tbv_exact else None
        tbv_upper = equity - minimum_intangibles if equity is not None and minimum_intangibles is not None else None
        if tbv_upper is None and equity is not None and equity <= 0:
            tbv_upper = equity
            result["intangibles_bound_basis"] = "nonnegative_intangible_assets"
        if tbv_upper is not None and tbv_upper <= 0:
            flags.append("nonpositive_tangible_book_value_upper_bound")
        if equity is not None and not tbv_exact:
            result["valuation_notes"].append("intangible_breakdown_incomplete")
        la = liabilities / assets if assets is not None and assets > 0 and liabilities is not None else None
        result.update(book_value_usd=str(equity) if equity is not None else None, p_to_b=ratio(cap, equity),
                      ncav_usd=str(ncav) if ncav is not None else None, p_to_ncav=ratio(cap, ncav),
                      tangible_book_value_usd=str(tbv) if tbv_exact else None, tbv_exact=tbv_exact, p_to_tbv=ratio(cap, tbv),
                      tangible_book_value_upper_bound_usd=str(tbv_upper) if tbv_upper is not None else None,
                      liabilities_to_assets=str(la) if la is not None else None,
                      below_book_value=None if equity is None else cap < equity,
                      below_tangible_book_value=(cap < tbv if tbv_exact else
                                                 False if tbv_upper is not None and cap >= tbv_upper else None),
                      ncav_at_two_thirds=None if ncav is None else 3 * cap <= 2 * ncav)
        book_hit = None
        if equity is not None and 100 * cap >= 85 * equity:
            book_hit = False
        elif equity is not None and la is not None:
            book_hit = 10 * liabilities < 6 * assets
        tbv_hit = None
        if tbv_exact:
            tbv_hit = 100 * cap < 85 * tbv
        elif tbv_upper is not None and 100 * cap >= 85 * tbv_upper:
            tbv_hit = False
        known = {"ncav": None if ncav is None else cap <= ncav, "tbv": tbv_hit, "book_value": book_hit}
        result["route_matches"] = known
        result["hit_routes"] = [name for name, hit in known.items() if hit]
        result["status"] = "hit" if result["hit_routes"] else "insufficient" if None in known.values() else "not_matched"
    except (ValueError, OSError, TypeError, KeyError, ArithmeticError) as exc:
        result["reason"] = str(exc)
    return result


def screen_universe(rows, as_of, snapshots_dir, *, max_age_days=180):
    """Screen the dated rows from build_universe. All financial amounts are USD base units."""
    if max_age_days < 0:
        raise ValueError("max_age_days must be nonnegative")
    results = [evaluate(row, as_of, snapshots_dir, max_age_days) for row in rows]
    return {"schema": "us_book_value_screen_v1", "as_of_eod": as_of, "max_age_days": max_age_days,
            "results": results, "candidates": [row for row in results if row["status"] == "hit"],
            "counts": dict(Counter(row["status"] for row in results))}
