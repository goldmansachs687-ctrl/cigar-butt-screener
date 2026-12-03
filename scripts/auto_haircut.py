"""Build an explicitly assumed recovery scenario from one filed balance sheet."""
from decimal import Decimal
from pathlib import Path

import book_value_screen
import sec_facts

CASH = "CashAndCashEquivalentsAtCarryingValue"
INVESTMENTS = ("ShortTermInvestments", "ShortTermInvestmentsAvailableForSale", "MarketableSecuritiesCurrent")
RECEIVABLES = ("AccountsReceivableNetCurrent", "AccountsNotesAndOtherReceivablesNetCurrent", "ReceivablesNetCurrent")
INVENTORY = "InventoryNet"
PPE = book_value_screen.PPE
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


def values_for(book, root, as_of):
    values = {k: Decimal(v) for k, v in book["value_inputs_usd"].items()}
    if root is not None:
        cik = sec_facts.cik_number(book["cik"])
        path = root / "companyfacts" / f"CIK{cik}.json"
        if path.is_file():
            facts = sec_facts.Sources(None).read("", path)
            if sec_facts.cik_number(facts["cik"]) != cik or book["filed"] > as_of:
                raise ValueError(f"{book['symbol']}: companyfacts identity or cutoff mismatch")
            filing = tuple(book[k] for k in ("period_end", "filed", "accession", "form"))
            extra, _ = book_value_screen.usd_balances(facts, filing, tags=(*INVESTMENTS, *RECEIVABLES))
            values.update((k, v) for k, v in extra.items() if k not in values and v >= 0)
    return values


def preferred_and_nci(values):
    preferred = max(values.get(tag, ZERO) for tag in ("PreferredStockValue", "PreferredStockLiquidationPreference"))
    nci = max(values.get(tag, ZERO) for tag in ("MinorityInterest", "RedeemableNoncontrollingInterestEquityCarryingAmount"))
    return preferred, nci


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
    _, intangible, tags = book_value_screen.intangible_deduction(values, set(), [])
    intangible = intangible or ZERO
    fixed_groups = [("property_plant_equipment", ppe, ppe_tag), ("intangibles", intangible, tags)]
    if ppe + intangible > noncurrent:
        fixed_groups = []
        notes.append("非流动明细无法与报表总额勾稽。全部非流动资产按零回收。")
    rest = noncurrent - sum(amount for _, amount, _ in fixed_groups)
    fixed_groups.append(("other_noncurrent_assets", rest, "Assets 减 AssetsCurrent 及已单列非流动项目"))
    return [row for row in current_groups + fixed_groups if row[1] > 0], notes


def fill(issuer, book, tier, as_of, snapshots, *, source, fact):
    routes = issuer["routes"]
    asset, ncav = routes["asset"], routes["ncav"]
    values = values_for(book, snapshots, as_of)
    total, basis = book_value_screen.reconciled_total(values, set(), "Assets", "AssetsCurrent", "AssetsNoncurrent", [])
    current = values.get("AssetsCurrent")
    if current is None or total is None or not basis or current > total or not ncav["total_liabilities"]:
        asset["open_items"].append("缺少可勾稽的资产或负债总额，自动模板无法计算。")
        return
    liabilities = ncav["total_liabilities"]
    sources = issuer["sources"]
    lines, notes = split_assets(values, current, total)
    recovered = [ZERO, ZERO]

    def assumption(key, explanation):
        link = Path(__file__).resolve().as_uri()
        sources[key] = {**source(link, "assumption", as_of, as_of, key), "rationale": explanation}

    assets = []
    for name, amount, locator in lines or [("other_current_assets", ZERO, "AssetsCurrent")]:
        sid = "reported-" + name
        sources[sid] = {**sources["current-assets"], "locator": f"{book['accession']} 合并资产负债表。{locator}，单位 USD。"}
        aid = "recovery-" + name
        rates = RATES[name]
        assumption(aid, f"标准资产类别回收假设，基准／压力分别为 {Decimal(rates[0]):.0%}／{Decimal(rates[1]):.0%}。"
                        "需核实权属、受限现金、账龄及变现渠道。")
        for i, rate in enumerate(rates):
            recovered[i] += amount * Decimal(rate)
        assets.append({"id": name, "amount": fact(amount, "USD", sid),
                       "base": fact(rates[0], "ratio", aid), "stress": fact(rates[1], "ratio", aid)})

    preferred, nci = preferred_and_nci(values)
    fcf = (tier or {}).get("cash_runway", {}).get("annualized_fcf_usd")
    if fcf is None:
        burn = (total * Decimal(".01"), total * Decimal(".03"))
        burn_note = "无可用年化 FCF。以总资产的 1%／3% 作观察期现金消耗准备。"
    else:
        annual_burn = max(ZERO, -Decimal(fcf))
        burn = (annual_burn / 4, annual_burn / 2)
        burn_note = "取负自由现金流的年化消耗乘 3／6 个月。正自由现金流不抵减其他扣款，现金消耗在此情景取零。"
    base_recovery = recovered[0]
    estimated = {
        "preferred": (preferred, preferred, "采用可见优先股账面值和清算优先额中较高者。无标签时场景暂计零，需确认负债内外及实际清偿额。"),
        "outside_interests": (nci, nci, "采用可见少数权益或可赎回少数权益中较高的账面值。无标签时暂计零，需核对两类是否重叠及实际索偿。"),
        "incremental_tax": (base_recovery * Decimal(".01"), base_recovery * Decimal(".02"), "按基准回收总额的 1%／2% 计增量税准备，需核实税基和递延税。"),
        "disposal_cost": (base_recovery * Decimal(".02"), base_recovery * Decimal(".05"), "按基准回收总额的 2%／5% 计处置费用准备，需核实费用是否已计入负债。"),
        "cash_burn": (*burn, burn_note),
        "other_claims": (total * Decimal(".01"), total * Decimal(".03"), "以总资产 1%／3% 为诉讼、担保、关厂及未入账索偿的通用准备。"),
    }
    deductions = {"liabilities": {"base": liabilities, "stress": liabilities}}
    for key, (base, stress, reason) in estimated.items():
        sid = "deduction-" + key
        assumption(sid, reason)
        deductions[key] = {"base": fact(base, "USD", sid), "stress": fact(stress, "USD", sid)}
    asset.update(assets=assets, deductions=deductions,
                 scope_note="模板估算，待人工复核原件。合并资产按同份报表账面金额拆分，负债全额扣除。",
                 open_items=issuer["open_items"] + notes + ["回收率及表外扣减均为情景假设，需以原件、资产回款和处置证据重估。"])
    issuer["review"] = "not_human_verified"
