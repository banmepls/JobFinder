"""What kind of company it is - how many people, how old, how it is funded,
how it earns money - and whether it would realistically hire the user.

Measured 19 Nov 2026 on 149 of the app's company sites and 188 stored job ads:

- Size: 40 sites state a number, and many are not this company's: a group's
  worldwide total (3,400; 115,000), a counter drawn by script that reads
  "0 People", a year read as a count. Wikidata has a headcount for 42 of its
  541 companies here, and a founding year for 444.
- Profit: the word was on 11 sites and every one meant the CUSTOMER's profit
  ("Reduce costs to become more profitable"). One said it was self-financed.
  Job ads say it more often, in the company's own voice: "The company is
  founder led, profitable and growing."
- Business model: keywords alone are too loose - monday.com matched
  "gambling" - so the model judges it.

So the model reads the pages and quotes the sentence behind each fact, and
the code keeps a fact only when that sentence is on the page, the number is in
the sentence, and - for profit - the company is speaking of itself. No free
register gives the accounts of a private company in Switzerland, Israel,
Cyprus, Malta, Monaco or Austria: what nobody states stays unknown, and an
unknown never hides a company.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

from scrapers.base import strip_html

# How a company earns money, as the model may name it, and as the page shows it.
BUSINESS = {
    "product": "Own product",
    "apps": "Apps or games",
    "services": "IT services or consulting",
    "staffing": "Staffing or outsourcing",
    "finance": "Bank, payments or insurance",
    "trading": "Trading or brokerage",
    "gambling": "Gambling",
    "other": "Other",
}
FUNDING = {
    "profitable": "Profitable",
    "self-funded": "Self-funded",
    "listed": "Listed on a stock exchange",
    "investors": "Investor-backed",
    "subsidiary": "Part of a group",
    "loss": "Made a loss",           # only from published accounts
}
# The facts a profile holds; each has a "_note" saying what showed it.
# headcount_max: the top of a register's staff band (headcount is its bottom);
# NULL for a number a page states.
FIELDS = ("headcount", "headcount_max", "headcount_group", "headcount_note", "founded", "founded_note",
          "funding", "funding_note", "business", "business_note")

# Per section, so one long page cannot crowd out the job ads.
_LIMITS = {"HOMEPAGE": 3500, "ABOUT PAGE": 3500, "CAREERS PAGE": 2500, "JOB AD": 1500}

# A number a script counts up to: <span data-target="120">0</span>.
_COUNTER = re.compile(
    r'<(\w+)\b[^>]*\bdata-(?:count|target|to|value|number|end|counter|purecounter-end)'
    r'''=["'](\d[\d.,]*)["'][^>]*>[^<]{0,6}</\1>''', re.I)
_ABOUT_PATH = re.compile(r"about|who-we-are|uber-uns|ueber-uns|a-propos|qui-sommes|chi-siamo|"
                         r"over-ons|unternehmen|our-story|/company/?$|/team/?$|/people/?$", re.I)
_ABOUT_TEXT = re.compile(r"\babout\b|über uns|a propos|à propos|qui sommes|chi siamo|over ons|"
                         r"our story|unternehmen|\bcompany\b|\bteam\b|\bpeople\b", re.I)


def page_text(html: str | None) -> str:
    """A page's text, with script-drawn counters at the value they count to."""
    return strip_html(_COUNTER.sub(lambda m: f" {m.group(2)} ", html or ""))


def about_links(html: str | None, site: str, limit: int = 2) -> list[str]:
    """The homepage's links to its own about, company or team pages."""
    host = (urlparse(site).hostname or "").lower().removeprefix("www.")
    out: list[str] = []
    for href, label in re.findall(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', html or "", re.S | re.I):
        url = urljoin(site + "/", href)
        parts = urlparse(url)
        if parts.scheme not in ("http", "https") or \
                (parts.hostname or "").lower().removeprefix("www.") != host:
            continue
        if url.rstrip("/") == site.rstrip("/") or url in out:
            continue
        if _ABOUT_PATH.search(parts.path) or _ABOUT_TEXT.search(strip_html(label)):
            out.append(url)
            if len(out) >= limit:
                break
    return out


def assemble(sections: list[tuple[str, str]]) -> str:
    """The text the model reads - and the text its quotes are checked against."""
    return "\n\n".join(f"=== {name} ===\n{' '.join(text.split())[:_LIMITS.get(name, 2000)]}"
                       for name, text in sections if text and text.strip())


# --------------------------------------------------------------------------- #
# Keeping only what the page bears out                                        #
# --------------------------------------------------------------------------- #

_PLAIN = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
                        "\u2014": "-", "\u00a0": " ", "\u2009": " ", "\u202f": " "})


def _norm(text: str) -> str:
    return " ".join((text or "").translate(_PLAIN).casefold().split())


def on_page(quote: str | None, text: str) -> bool:
    """Whether the model's quote is really in the text - word for word, give or
    take case, spacing, curly quotes and an ellipsis where it skipped words."""
    parts = [p.strip(" .,;:\"'") for p in re.split(r"\.\.\.|\u2026", _norm(quote or ""))]
    parts = [p for p in parts if p]
    page = _norm(text)
    return sum(map(len, parts)) >= 8 and all(p in page for p in parts)


_NUMBER = re.compile(r"\d{1,3}(?:[,.' \u00a0\u2009\u202f]\d{3})+(?!\d)|\d+")


def numbers_in(quote: str | None) -> set[int]:
    """The numbers written in a sentence: "3,400+ employees" -> {3400}."""
    return {int(re.sub(r"\D", "", m)) for m in _NUMBER.findall(quote or "")}


_PROFIT = re.compile(r"profitab\w*|rentab\w*|b[ée]n[ée]ficiaire|winstgevend|redditizi\w*|"
                     r"in the black|cash[- ]flow[- ]positive", re.I)
# The company speaking of itself.
_SELF = re.compile(r"\b(?:we|we're|we've|wir|nous|noi|wij|our (?:company|business|group)|the company|"
                   r"unser(?:e)? (?:unternehmen|firma)|notre (?:entreprise|soci[ée]t[ée]))\b", re.I)
# ...unless it is about someone else's profit: "we help clients become profitable".
_FOR_OTHERS = re.compile(r"\b(?:you|your|yours|clients?|customers?|partners?|traders?|merchants?|"
                         r"businesses|help\w*|make|making|enabl\w*|driv\w*|boost\w*|turn\w*|"
                         r"increas\w*|maximi[sz]\w*|ihr\w*|kunden|vous|vos|votre|klanten|jullie)\b", re.I)
# "profitable" said OF the company, not of what it sells: "we are profitable
# and growing", "a profitable company" - never "wir liefern profitable Lösungen".
_PREDICATE = re.compile(r"\s*(?:$|[.,;:!)]|(?:and|und|et|e|en|since|seit|depuis|for|from|every|each|"
                        r"year|company|business|unternehmen|firma|entreprise|scale-?up|start-?up|"
                        r"organi[sz]ation|group|family)\b)", re.I)
_SINCE = re.compile(r"\s+(?:since|seit|depuis) (?:19|20)\d\d", re.I)
_SELF_FUNDED = re.compile(
    r"bootstrapp\w*|self[- ]?(?:funded|financed|sustaining)|eigenfinanziert|autofinanc\w*|"
    r"(?:without|no|never (?:raised|took|taken)) (?:any )?(?:external |outside |venture |vc |third[- ]party )?"
    r"(?:investors?|funding|capital|vc)\b|(?:employee|founder|family|management)[- ]owned|"
    r"owner[- ](?:managed|operated|led)|inhabergef[üu]hrt", re.I)


def says_profitable(quote: str | None) -> bool:
    """Whether the sentence has the company calling ITSELF profitable."""
    quote = quote or ""
    for m in _PROFIT.finditer(quote):
        before = quote[max(0, m.start() - 50):m.start()]
        if _FOR_OTHERS.search(before):
            continue
        if _SINCE.match(quote[m.end():]):
            return True
        if _SELF.search(before) and _PREDICATE.match(quote[m.end():]):
            return True
    return False


def says_self_funded(quote: str | None) -> bool:
    return bool(_SELF_FUNDED.search(quote or ""))


def _fact(read: dict | None, key: str) -> dict:
    item = (read or {}).get(key)
    return item if isinstance(item, dict) else {}


def _int(value) -> int | None:
    try:
        return int(str(value).replace(",", "").replace("'", "").strip().rstrip("+"))
    except (TypeError, ValueError):
        return None


def from_reading(read: dict | None, text: str) -> dict:
    """The facts the model read that the text bears out. Anything else is None:
    a quote not on the page, a number not in its quote, profit that is the
    customers', a kind not on the list."""
    out: dict = dict.fromkeys(FIELDS)

    people = _fact(read, "headcount")
    count, quote = _int(people.get("count")), str(people.get("quote") or "")
    if count is not None and 2 <= count <= 5_000_000 and count in numbers_in(quote) and on_page(quote, text):
        out.update(headcount=count, headcount_group=int(bool(people.get("whole_group"))),
                   headcount_note=quote[:200])

    founded = _fact(read, "founded")
    year, quote = _int(founded.get("year")), str(founded.get("quote") or "")
    if year is not None and 1800 <= year <= datetime.now(timezone.utc).year \
            and year in numbers_in(quote) and on_page(quote, text):
        out.update(founded=year, founded_note=quote[:200])

    funding = _fact(read, "funding")
    kind, quote = str(funding.get("kind") or ""), str(funding.get("quote") or "")
    if kind in FUNDING and on_page(quote, text) and (
            (kind != "profitable" or says_profitable(quote))
            and (kind != "self-funded" or says_self_funded(quote))):
        out.update(funding=kind, funding_note=quote[:200])

    business = _fact(read, "business")
    kind, quote = str(business.get("kind") or ""), str(business.get("quote") or "")
    if kind in BUSINESS and on_page(quote, text):
        out.update(business=kind, business_note=quote[:200])
    return out


def merged(site: dict, wd: dict | None, official: dict | None = None) -> dict:
    """The site's facts, with Wikidata's where the site says nothing - and
    Wikidata's own headcount over a group total off the site. Profit stated by
    the company or recorded on Wikidata beats "listed" or "investors", which
    say how it is owned, not whether it earns its keep. A register's facts
    (`official`: staff band, founding date, published accounts) beat them all:
    accounts showing a loss outweigh a page that says "profitable"."""
    out = {**dict.fromkeys(FIELDS), **site}
    wd = wd or {}
    if wd.get("employees") and (out["headcount"] is None or out["headcount_group"]):
        out.update(headcount=wd["employees"], headcount_group=0, headcount_note="Wikidata")
    if out["founded"] is None and wd.get("founded"):
        out.update(founded=wd["founded"], founded_note="Wikidata")
    if out["funding"] not in ("profitable", "self-funded"):
        if (wd.get("profit") or 0) > 0:
            year = f" ({wd['profit_year']})" if wd.get("profit_year") else ""
            out.update(funding="profitable", funding_note=f"Wikidata: net profit{year}")
        elif out["funding"] is None and wd.get("listed"):
            out.update(funding="listed", funding_note="Wikidata")
    official = official or {}
    if official.get("headcount") is not None:
        out.update(headcount_max=None, headcount_group=0)
    out.update({k: v for k, v in official.items() if k in FIELDS and v is not None})
    return out


# --------------------------------------------------------------------------- #
# The page: what hides a company, and what comes first                         #
# --------------------------------------------------------------------------- #

def parse_filters(raw: dict | None) -> dict:
    """The user's company filters, cleaned: numbers or None, a list of known
    business kinds or None (every kind), and two yes/no choices."""
    raw = raw if isinstance(raw, dict) else {}

    def number(key, low, high):
        value = _int(raw.get(key))
        return value if value is not None and low <= value <= high else None

    kinds = raw.get("business")
    kinds = [k for k in BUSINESS if k in kinds] if isinstance(kinds, list) else None
    return {"size_min": number("size_min", 1, 1_000_000),
            "size_max": number("size_max", 1, 1_000_000),
            "min_age": number("min_age", 1, 200),
            "business": None if kinds is None or len(kinds) == len(BUSINESS) else kinds,
            "only_fitting": bool(raw.get("only_fitting")),
            "only_profitable": bool(raw.get("only_profitable")),
            "only_contract": bool(raw.get("only_contract")),
            "sort": "hire" if raw.get("sort") == "hire" else "fit"}


def passes(company: dict, filters: dict, year: int | None = None) -> bool:
    """Whether a company stays on the page. A KNOWN value outside the filters
    hides it; an unknown one never does. The two "only" choices are the
    exception: they ask for evidence, the way "hires remotely" does."""
    year = year or datetime.now(timezone.utc).year
    low = company.get("headcount")
    if low is not None:
        # A register's band (100-199) is hidden only when it lies wholly
        # outside the size asked for; a stated number is its own band.
        high = company.get("headcount_max") or low
        if filters.get("size_min") is not None and high < filters["size_min"]:
            return False
        if filters.get("size_max") is not None and low > filters["size_max"]:
            return False
    kinds = filters.get("business")
    if kinds is not None and company.get("business") and company["business"] not in kinds:
        return False
    if filters.get("min_age") and company.get("founded") and year - company["founded"] < filters["min_age"]:
        return False
    if filters.get("only_fitting") and not company.get("fitting"):
        return False
    if filters.get("only_profitable") and company.get("funding") not in ("profitable", "self-funded"):
        return False
    if filters.get("only_contract") and not company.get("contract"):
        return False
    return True


def hire_order(company: dict) -> tuple:
    """Most likely to hire the user first: an opening that fits them, best
    score first; then a door open some other way - unsolicited applications,
    remote work, relocation help; then the fit of the business."""
    door = bool(company.get("open_applications") or company.get("remote") == "remote"
                or company.get("relocation"))
    return (-(company.get("fitting_best") or 0), not door, -(company.get("fit") or 0))
