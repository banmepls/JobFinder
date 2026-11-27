"""Companies from Wikidata, for countries where the map holds too few.

Israel and Cyprus have no free register that can be searched by what a company
does, and few of their offices are mapped: OpenStreetMap had 95 Israeli and 125
Cypriot offices with a website on 17 Nov 2026. Wikidata had 1,560 Israeli and
about 180 Cypriot companies with an English name and a website the same day
(public SPARQL, CC0 - free to use, no attribution required, named anyway). It
skews to companies notable enough to have an entry - fewer small firms, more
established ones - and its entries outlive companies, so every one is checked
against its own homepage before it is kept.

The two lists are merged, one company per website, Wikidata first: its entry
says what the company does ("Israeli cybersecurity company"), the map's does
not.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx

from scrapers import osm_offices

ENDPOINT = "https://query.wikidata.org/sparql"
SOURCE_NOTE = "Wikidata (CC0)"
# Monaco and Malta are small enough that the map alone finds next to nothing:
# 39 and 105 companies on Wikidata on 17 Nov 2026 (Malta's mostly online
# gaming and games studios).
COUNTRIES = {"IL": "Q801", "CY": "Q229", "MC": "Q235", "MT": "Q233", "CA": "Q16",
             "DK": "Q35", "SE": "Q34", "DE": "Q183"}
# Too big for the full query: measured 19 and 27 Nov 2026, it timed out (504
# after 65 s) for Canada, Sweden and Germany and took 45 s for Denmark. Read
# item kind first, with the optimiser told to keep that order, they come back
# in 14-39 s: Canada 3,808, Sweden 2,209, Germany 10,714. No industry labels or
# head-office town: they cost the time.
LIGHT = {"CA", "DK", "SE", "DE"}
# Not asked of the map either: the whole country failed there (Canada), or is
# far too big for it (Germany) - Wikidata alone holds thousands.
NO_MAP = {"CA", "DE"}
# What makes an item a company: business, company, enterprise, public company,
# private company, software company, video game developer, technology company,
# and two more kinds of firm - or simply having an industry.
_KINDS = ("Q4830453", "Q783794", "Q6881511", "Q891723", "Q1589009", "Q1058914",
          "Q210167", "Q18388277", "Q2085381", "Q1137109")
# Read first: a run takes 100 companies, and these are the ones the user is
# after. The ranking still decides; this only sets the order.
_TECH = re.compile(
    r"software|technolog|internet|cyber|security|artificial intelligence|\bai\b|fintech|"
    r"video game|game|mobile app|\bapps?\b|data|cloud|semiconductor|telecom|saas|platform|"
    r"e-commerce|online|digital|computer|information", re.I)
_UID = re.compile(r"wd-(Q\d{1,12})")


def company_query(country: str) -> str:
    kinds = " ".join(f"wd:{k}" for k in _KINDS)
    if country in LIGHT:
        return f"""
SELECT ?c ?name ?site ?desc WHERE {{
  hint:Query hint:optimizer "None" .
  VALUES ?kind {{ {kinds} }}
  ?c wdt:P31 ?kind .
  ?c wdt:P17 wd:{COUNTRIES[country]} .
  ?c wdt:P856 ?site .
  ?c rdfs:label ?name . FILTER(LANG(?name) = "en")
  FILTER NOT EXISTS {{ ?c wdt:P576 ?end }}
  OPTIONAL {{ ?c schema:description ?desc . FILTER(LANG(?desc) = "en") }}
}}
"""
    return f"""
SELECT ?c ?name ?site ?desc ?town (GROUP_CONCAT(DISTINCT ?indName; separator=", ") AS ?inds) WHERE {{
  {{ ?c wdt:P31 ?kind . VALUES ?kind {{ {kinds} }} }} UNION {{ ?c wdt:P452 ?anyInd . }}
  ?c wdt:P17 wd:{COUNTRIES[country]} ; wdt:P856 ?site ; rdfs:label ?name . FILTER(LANG(?name) = "en")
  FILTER NOT EXISTS {{ ?c wdt:P576 ?end }}
  OPTIONAL {{ ?c schema:description ?desc . FILTER(LANG(?desc) = "en") }}
  OPTIONAL {{ ?c wdt:P452 ?ind . ?ind rdfs:label ?indName . FILTER(LANG(?indName) = "en") }}
  OPTIONAL {{ ?c wdt:P159 ?hq . ?hq rdfs:label ?town . FILTER(LANG(?town) = "en") }}
}} GROUP BY ?c ?name ?site ?desc ?town
"""


def companies(bindings: list[dict], country: str) -> list[dict]:
    """Rows from the query's answer: one per company and per website, tech
    first, then in item order - fixed, so an offset walks the same list."""
    rows: dict[str, dict] = {}
    for b in bindings:
        qid = b["c"]["value"].rsplit("/", 1)[-1]
        site = osm_offices.normalise_url(b.get("site", {}).get("value"))
        if not site or qid in rows:
            continue
        what = "; ".join(x for x in (b.get("desc", {}).get("value"),
                                     b.get("inds", {}).get("value")) if x)
        rows[qid] = {"uid": f"wd-{qid}", "name": " ".join(b["name"]["value"].split()),
                     "country": country, "town": b.get("town", {}).get("value") or None,
                     "postcode": None, "office": None, "website": site, "purpose": what or None}
    ordered = sorted(rows.values(), key=lambda r: (not _TECH.search(r["purpose"] or ""),
                                                    int(r["uid"][4:])))
    return merge([ordered])


def merge(lists: list[list[dict]]) -> list[dict]:
    """The lists in order, one company per website host."""
    out: list[dict] = []
    seen: set[str] = set()
    for rows in lists:
        for row in rows:
            host = (urlparse(row["website"]).hostname or "").lower().removeprefix("www.")
            if host and host not in seen:
                seen.add(host)
                out.append(row)
    return out


async def find_companies(country: str, limit: int, offset: int) -> list[dict]:
    """The next `limit` companies of a country from Wikidata and the map
    together. A map failure leaves Wikidata's list; a Wikidata failure raises,
    so the run keeps this country's place for the next run."""
    async with httpx.AsyncClient(timeout=240.0, headers={
            "User-Agent": "JobFinder/1.0 (personal job search; company lookup)"}) as client:
        r = await client.get(ENDPOINT, params={"query": company_query(country), "format": "json"})
        r.raise_for_status()
        found = companies(r.json()["results"]["bindings"], country)
        try:
            mapped = [] if country in NO_MAP else await osm_offices.all_offices(country)
        except Exception:  # noqa: BLE001 - the map is the smaller half; Wikidata alone will do
            mapped = []
    return merge([found, mapped])[offset:offset + limit]


def item_url(uid: str) -> str | None:
    """The company's Wikidata page, or None for another kind of id."""
    m = _UID.fullmatch(uid or "")
    return f"https://www.wikidata.org/wiki/{m.group(1)}" if m else None


# --------------------------------------------------------------------------- #
# Facts for a company's profile                                                #
# --------------------------------------------------------------------------- #
# Measured 19 Nov 2026 on the 541 Wikidata companies found so far: a headcount
# (P1128) for 42, a founding date (P571) for 444, a stock exchange (P414) for
# 61, a net profit (P2295) for 6. Found by the item itself, or - for a company
# from the register or the map - by its official website (P856).

_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")


def host_of(website: str | None) -> str | None:
    """The website's host without "www.", or None when it is not a plain host
    name - the only thing allowed into the query."""
    host = (urlparse(website or "").hostname or "").lower().removeprefix("www.")
    return host if _HOST.fullmatch(host) else None


def facts_query(qids: list[str], hosts: list[str]) -> str:
    items = " ".join(f"wd:{q}" for q in qids if re.fullmatch(r"Q\d{1,12}", q))
    sites = " ".join(f"<{scheme}://{www}{h}{end}>" for h in hosts if _HOST.fullmatch(h)
                     for scheme in ("https", "http") for www in ("", "www.") for end in ("", "/"))
    return f"""
SELECT ?c ?site ?emp ?inception ?exchange ?profit ?when WHERE {{
  {{ VALUES ?c {{ {items} }} }} UNION {{ VALUES ?site {{ {sites} }} ?c wdt:P856 ?site . }}
  OPTIONAL {{ ?c wdt:P1128 ?emp }}
  OPTIONAL {{ ?c wdt:P571 ?inception }}
  OPTIONAL {{ ?c wdt:P414 ?exchange }}
  OPTIONAL {{ ?c p:P2295 ?st . ?st ps:P2295 ?profit . OPTIONAL {{ ?st pq:P585 ?when }} }}
}}"""


def parse_facts(bindings: list[dict], by_qid: dict[str, str], by_host: dict[str, str]) -> dict[str, dict]:
    """{uid: {employees, founded, listed, profit, profit_year}} from the
    query's answer. The largest headcount, the earliest founding year, the
    latest net profit."""
    out: dict[str, dict] = {}
    for b in bindings:
        qid = b.get("c", {}).get("value", "").rsplit("/", 1)[-1]
        uid = by_qid.get(qid)
        if uid is None and b.get("site"):
            uid = by_host.get(host_of(b["site"]["value"]) or "")
        if uid is None:
            continue
        f = out.setdefault(uid, {"employees": None, "founded": None, "listed": False,
                                 "profit": None, "profit_year": None, "_when": ""})
        try:
            if b.get("emp"):
                f["employees"] = max(f["employees"] or 0, int(float(b["emp"]["value"]))) or None
            if b.get("inception"):
                year = int(b["inception"]["value"].lstrip("+")[:4])
                f["founded"] = min(f["founded"] or year, year)
            if b.get("profit"):
                when = b.get("when", {}).get("value", "")
                if f["profit"] is None or when > f["_when"]:
                    f.update(profit=float(b["profit"]["value"]), _when=when,
                             profit_year=int(when[:4]) if when[:4].isdigit() else None)
        except (TypeError, ValueError):
            continue
        if b.get("exchange"):
            f["listed"] = True
    for f in out.values():
        f.pop("_when", None)
    return out


async def facts(companies: list[dict]) -> dict[str, dict]:
    """Wikidata's facts for these companies ({uid, website}), by their item
    or their website. Never raises: Wikidata busy or down leaves the profile
    to what the companies' own pages say."""
    by_qid: dict[str, str] = {}
    by_host: dict[str, str] = {}
    for c in companies:
        m = _UID.fullmatch(c.get("uid") or "")
        host = host_of(c.get("website"))
        if m:
            by_qid[m.group(1)] = c["uid"]
        elif host:
            by_host[host] = c["uid"]
    if not by_qid and not by_host:
        return {}
    try:
        async with httpx.AsyncClient(timeout=60.0, headers={
                "User-Agent": "JobFinder/1.0 (personal job search; company lookup)",
                "Accept": "application/sparql-results+json"}) as client:
            r = await client.post(ENDPOINT, data={"query": facts_query(list(by_qid), list(by_host))})
            r.raise_for_status()
            return parse_facts(r.json()["results"]["bindings"], by_qid, by_host)
    except Exception:  # noqa: BLE001 - the pages still say what they say
        return {}
