"""Point-in-time SEC event passages and balance-sheet comparisons for the daily report."""
import os
import re
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import book_value_screen
import find_disclosures
import sec_facts

ITEMS = {"2.01": "收购或处置", "2.02": "业绩更新", "3.01": "上市资格", "3.02": "未注册股权出售", "5.02": "高管／董事变动"}
ITEM_CODE = re.compile(r"(?<![\d.])\d\.\d\d(?![\d.])")
HEADING = re.compile(r"^Item\s+(\d\.\d{2})\.?(?!\d)\s*", re.I | re.M)
DISPOSITION = re.compile(
    r"\b(?:we|the company|the registrant)\s+(?:has\s+)?sold\b|"
    r"\b(?:completed|closed|consummated) (?:(?:the|its|our) )?(?:previously announced )?(?:sale|disposition)\b|"
    r"\b(?:liquidating distribution|liquidation distribution|plan of (?:complete )?liquidation)\b", re.I)
ACQUISITION = re.compile(r"\b(?:completed|closed|consummated) (?:(?:its|the|our) )?(?:previously announced )?acquisition\b"
                         r"|\b(?:we|the company|the registrant)\s+(?:has\s+)?acquired\b", re.I)
SIGNAL = {
    "2.02": re.compile(r"\b(?:issued|announced|reported|released)\b", re.I),
    "3.01": re.compile(r"\b(?:received|determined|delist\w*|deficien\w*)\b", re.I),
    "3.02": re.compile(r"\b(?:issued|agreed|sold|entered)\b", re.I),
    "5.02": re.compile(r"\b(?:appointed|resigned|retiring|retired|elected|terminated|effective)\b", re.I),
}
DOC_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.(?:htm|html|txt)\Z", re.I)
MAX_BYTES = 12 * 1024 * 1024


def filings(submissions, as_of, days=180):
    if not submissions:
        return []
    data = submissions.get("filings", {})
    blocks = [data.get("recent", {})] + list(submissions.get("_archives", {}).values())
    floor = (date.fromisoformat(as_of) - timedelta(days=days - 1)).isoformat()
    result = {}
    for block in filter(None, blocks):
        for i, form in enumerate(block["form"]):
            filed = sec_facts.iso_date(block["filingDate"][i])
            acc = block["accessionNumber"][i]
            if not floor <= filed <= as_of or not sec_facts.ACCESSION.fullmatch(acc):
                continue
            tags = block.get("items", [])
            names = block.get("primaryDocument", [])
            result.setdefault(acc, dict(form=form, filed=filed, accession=acc,
                                        items=set(ITEM_CODE.findall(tags[i] or "")) if i < len(tags) else set(),
                                        primary=names[i] if i < len(names) else ""))
    return sorted(result.values(), key=lambda r: (r["filed"], r["accession"]), reverse=True)


def sections(raw):
    parser = find_disclosures.FilingText()
    parser.feed(raw.decode("utf-8-sig", errors="replace"))
    parser.close()
    lines = [re.sub(r"[\s\u200b]+", " ", part).strip() for part in "".join(parser.parts).splitlines() if part.strip()]
    body = "\n".join(lines)
    matches = list(HEADING.finditer(body))
    found = {}
    for i, match in enumerate(matches):
        text = re.sub(r"\s+", " ", body[match.end():matches[i+1].start() if i+1 < len(matches) else len(body)]).strip()
        key = match.group(1)
        if len(text) > len(found.get(key, "")):
            found[key] = text
    return found


class Originals:
    def __init__(self, cache, user_agent=None):
        if user_agent and not re.fullmatch(r"[^\r\n]+\s+[^\s@]+@[^\s@]+\.[^\s@]+", user_agent):
            raise ValueError("SEC_USER_AGENT requires a name and contact email")
        self.cache = cache
        self.user_agent = user_agent
        self.last_request = 0.0
        self.blocked = False

    def read(self, folder, name, url):
        path = self.cache / folder / name
        if path.is_file():
            return path.read_bytes()
        if not self.user_agent or self.blocked:
            return None
        try:
            time.sleep(max(0, 0.3 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            req = Request(url, headers={"User-Agent": self.user_agent, "Accept": "text/html,text/plain"})
            with urlopen(req, timeout=12) as response:
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES or b"Your Request Originates from an Undeclared Automated Tool" in raw:
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            # A second scan may populate the same cache concurrently.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                tmp = Path(out.name)
                try:
                    out.write(raw)
                    out.flush()
                    os.replace(tmp, path)
                finally:
                    tmp.unlink(missing_ok=True)
            return raw
        except HTTPError as exc:
            self.blocked = exc.code in {403, 429}
        except OSError:
            return None
        return None

    def event(self, cik, row):
        acc, name = row["accession"], row["primary"]
        base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
        valid = bool(name and DOC_NAME.fullmatch(name))
        raw = self.read(acc, name, base + name) if valid else None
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
            sale = bool(paragraph and item == "2.01" and DISPOSITION.search(paragraph))
            buy = bool(paragraph and item == "2.01" and ACQUISITION.search(paragraph) and not sale)
            signal = (DISPOSITION if sale else ACQUISITION) if item == "2.01" else SIGNAL[item]
            match = signal.search(paragraph or "")
            start = len(paragraph[:match.start()].split()) if match else 0
            excerpt = " ".join(paragraph.split()[start:start + word_limit]) if paragraph else None
            entries.append(dict(item=item, filed=row["filed"], text=excerpt,
                                disposition=sale, acquisition=buy, url=base + (name if valid else acc + "-index.htm"),
                                accession=acc))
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
    old, _ = book_value_screen.usd_balances(facts, prior)
    current, _ = book_value_screen.usd_balances(facts, now)
    fields = (("现金", "CashAndCashEquivalentsAtCarryingValue"), ("流动资产", "AssetsCurrent"),
              ("总负债", "Liabilities"), ("股东权益", "StockholdersEquity"))
    changes = [(label, old[key], current[key]) for label, key in fields if key in old and key in current]
    acc = prior[2]
    link = f"https://www.sec.gov/Archives/edgar/data/{int(row['cik'])}/{acc.replace('-', '')}/{acc}-index.htm"
    return (prior[0], link, changes)
