"""Norwegian companies from the Brønnøysund registers - with their exact staff
count, their website, their age and their accounts.

The Central Coordinating Register for Legal Entities (data.brreg.no/
enhetsregisteret, NLOD open licence, no key) filters by industry and staff
count, and gives each company's website as it registered it; the Register of
Company Accounts (data.brreg.no/regnskapsregisteret) gives its yearly result.
Measured 27 Nov 2026: 252 active companies in software publishing (58.2),
programming and IT consulting (62) and data processing (63.1) with 50-249
staff; 62 of the first 100 had a website on record. Norway moved to SN2025
codes in 2025 - 62.010 finds nothing, 62.100 and 62.200 do - so the filter
names the code's start, which both editions share.

A company whose website is on record keeps it - the register is its proof. One
without is found the French way: its name as a .no or .com domain, kept only
when the site prints its organisation number (alone, or inside its VAT number
"NO 987 493 348 MVA") or its name next to its registered town.
"""

from __future__ import annotations

import asyncio
import re

import httpx

from scrapers import french_register as finder
from scrapers import osm_offices

API = "https://data.brreg.no/enhetsregisteret/api/enheter"
ACCOUNTS = "https://data.brreg.no/regnskapsregisteret/regnskap/{}"
SOURCE_NOTE = "Brønnøysund Register Centre (Enhetsregisteret, Regnskapsregisteret; NLOD)"
HEADERS = {"User-Agent": "JobFinder/1.0 (personal job search; company lookup)", "Accept": "application/json"}
PAGE_SIZE = 50
# Software, IT services and data - the app's scope, as for France.
ACTIVITIES = ("58.2", "62", "63.1")
DEFAULT_SIZE = (50, 249)
_UID = re.compile(r"NO(\d{9})")
_FORMS = re.compile(r"\b(as|asa|ans|da|nuf|sa|ks|norge|norway|norsk|group|gruppen|holding)\b", re.I)


def search_params(sizes: tuple[int | None, int | None], page: int) -> dict:
    low, high = sizes[0] or DEFAULT_SIZE[0], sizes[1] or DEFAULT_SIZE[1]
    return {"naeringskode": ",".join(ACTIVITIES), "fraAntallAnsatte": low, "tilAntallAnsatte": high,
            "konkurs": "false", "underAvvikling": "false",
            "underTvangsavviklingEllerTvangsopplosning": "false", "size": PAGE_SIZE, "page": page}


def accounts_of(records) -> dict:
    """The latest year's result - the company's own accounts before its
    group's: {"year", "net", "revenue", "currency"}, or {}."""
    if not isinstance(records, list):
        return {}
    best = None
    for r in records:
        if not isinstance(r, dict):
            continue
        end = str((r.get("regnskapsperiode") or {}).get("tilDato") or "")
        own = r.get("regnskapstype") != "KONSERN"
        key = (end, own)
        if best is None or key > best[0]:
            best = (key, r)
    if best is None:
        return {}
    r = best[1]
    result = r.get("resultatregnskapResultat") or {}
    revenue = ((result.get("driftsresultat") or {}).get("driftsinntekter") or {}).get("sumDriftsinntekter")
    year = best[0][0][:4]
    return {"year": int(year) if year.isdigit() else None, "net": result.get("aarsresultat"),
            "revenue": revenue, "currency": r.get("valuta") or "NOK"}


def profile_of(entity: dict, accounts: dict | None = None) -> dict:
    """The register's facts in the profile's terms: the staff count it holds
    (a number, not a band), the founding year, profit or loss."""
    out: dict = {}
    staff = entity.get("antallAnsatte")
    if isinstance(staff, int) and staff > 0:
        out.update(headcount=staff, headcount_max=None, headcount_group=0,
                   headcount_note=f"{staff} staff (Norwegian register)")
    founded = str(entity.get("stiftelsesdato") or entity.get("registreringsdatoEnhetsregisteret") or "")[:4]
    if founded.isdigit():
        out.update(founded=int(founded), founded_note="Norwegian register")
    acc = accounts or {}
    net = acc.get("net")
    if isinstance(net, (int, float)) and net:
        cur = acc.get("currency") or "NOK"
        note = f"Accounts {acc.get('year') or ''}: net {'profit' if net > 0 else 'loss'} {cur} {abs(net) / 1e6:.1f}M"
        if isinstance(acc.get("revenue"), (int, float)) and acc["revenue"] > 0:
            note += f" on {cur} {acc['revenue'] / 1e6:.1f}M revenue"
        out.update(funding="profitable" if net > 0 else "loss", funding_note=note)
    return out


def company_of(entity: dict) -> dict:
    """A register entry as a company row; its website, when on record, kept."""
    address = entity.get("forretningsadresse") or entity.get("postadresse") or {}
    code = (entity.get("naeringskode1") or {})
    town = (address.get("poststed") or "").title() or None
    return {"uid": f"NO{entity['organisasjonsnummer']}", "name": " ".join(str(entity.get("navn") or "").split()),
            "country": "NO", "town": town, "postcode": address.get("postnummer") or None,
            "purpose": f"{code.get('beskrivelse') or ''} ({code.get('kode') or ''})".strip(), "office": None,
            "names": [" ".join(str(entity.get("navn") or "").split())],
            "website": osm_offices.normalise_url(entity.get("hjemmeside")),
            "website_proof": "Norwegian register" if entity.get("hjemmeside") else None}


def register_url(uid: str) -> str | None:
    m = _UID.fullmatch(uid or "")
    return f"https://virksomhet.brreg.no/nb/oppslag/enheter/{m.group(1)}" if m else None


async def _accounts(api, orgnr: str) -> dict:
    try:
        r = await api.get(ACCOUNTS.format(orgnr))
        return accounts_of(r.json()) if r.status_code == 200 else {}
    except Exception:  # noqa: BLE001 - no accounts is not an error
        return {}


async def _entities(api, sizes, first: int, count: int) -> list[dict]:
    out: list[dict] = []
    page = first // PAGE_SIZE
    skip = first % PAGE_SIZE
    while len(out) < skip + count:
        r = await api.get(API, params=search_params(sizes, page))
        r.raise_for_status()
        data = r.json()
        out += (data.get("_embedded") or {}).get("enheter") or []
        if page + 1 >= int((data.get("page") or {}).get("totalPages") or 0):
            break
        page += 1
        await asyncio.sleep(0.3)
    return out[skip:skip + count]


async def find_companies(limit: int, offset: int, sizes: tuple[int | None, int | None] = (None, None),
                         find=None) -> tuple[list[dict], int]:
    """(companies with a website, register entries read): the next `limit`
    entries from `offset`, each with its register facts and accounts. One
    whose website is neither on record nor found is left out, and comes back
    when the walk starts over. Raises when the register does not answer."""
    find = find or finder.find_website
    async with httpx.AsyncClient(timeout=30.0, headers=HEADERS) as api:
        entities = await _entities(api, sizes, offset, limit)
        accounts = {}
        for e in entities:
            accounts[e["organisasjonsnummer"]] = await _accounts(api, e["organisasjonsnummer"])
            await asyncio.sleep(0.2)
    gate = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (JobFinder company check)"}) as client:

        async def one(entity: dict):
            row = company_of(entity)
            row["profile"] = profile_of(entity, accounts.get(entity["organisasjonsnummer"]))
            if row["website"]:
                return row
            async with gate:
                site = await find(client, row["names"], entity["organisasjonsnummer"], row["town"],
                                  forms=_FORMS, tlds=("no", "com"), number="org. number",
                                  legal_paths=("/om-oss", "/kontakt", "/personvern", "/about", "/contact"))
            if not site:
                return None
            return {**row, "website": site["site"], "website_proof": site["proof"], "home": site["home"]}

        rows = [r for r in await asyncio.gather(*(one(e) for e in entities)) if r]
    return rows, len(entities)


async def profiles(uids: list[str]) -> dict[str, dict]:
    """{uid: profile} straight from the registers for companies being checked:
    the staff count and accounts may be newer. Never raises."""
    out: dict[str, dict] = {}
    numbers = [m.group(1) for m in (_UID.fullmatch(u or "") for u in uids) if m]
    if not numbers:
        return out
    try:
        async with httpx.AsyncClient(timeout=30.0, headers=HEADERS) as api:
            for orgnr in numbers:
                r = await api.get(f"{API}/{orgnr}")
                if r.status_code == 200:
                    out[f"NO{orgnr}"] = profile_of(r.json(), await _accounts(api, orgnr))
                await asyncio.sleep(0.3)
    except Exception:  # noqa: BLE001 - the profile keeps what it had
        pass
    return out
