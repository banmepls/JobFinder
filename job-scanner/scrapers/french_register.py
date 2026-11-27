"""French companies from the government's company register - with their size,
their age and their accounts.

"Recherche d'entreprises" (recherche-entreprises.api.gouv.fr: INSEE's Sirene
and the national companies register, Licence Ouverte - free to reuse with
attribution - 7 requests a second, no key). Measured 19 Nov 2026: France is too
big for the map service and for Wikidata - both timed out on the whole country,
and the map answered for one region in 102 s and not at all for another - while
the register answers in a second, filtered by activity and staff band: 1,286
active companies in software and IT services with 50-249 staff. Each comes with
its staff band, its founding date and, for most, its latest published accounts
- revenue and net result. That is profit as a fact, not as a sentence on a
website; and a loss is as useful to know.

The register gives no website. One is found the Swiss way - the names tried as
.fr and .com domains - and kept only when the site proves it is theirs: the
SIREN on a page (a French site must print it in its legal notice, often inside
the SIRET or the VAT number), or the name next to the registered town. 19 of 40
in a sample (6 SIREN, 13 name and town); most misses were French branches of
large groups whose site is the group's.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from urllib.parse import urlparse

import httpx

from scrapers import swiss_register as register
from scrapers.base import strip_html

API = "https://recherche-entreprises.api.gouv.fr/search"
SOURCE_NOTE = "Recherche d'entreprises (INSEE Sirene and RNE, Licence Ouverte)"
HEADERS = {"User-Agent": "JobFinder/1.0 (personal job search; company lookup)"}
PAGE_SIZE = 25
# Software and IT services - the activities of the people this app is for, as
# osm_offices.OFFICE_TYPES is for the map. NAF rev. 2 codes and labels.
ACTIVITIES = {
    "58.21Z": "Édition de jeux électroniques",
    "58.29A": "Édition de logiciels système et de réseau",
    "58.29B": "Édition de logiciels outils de développement et de langages",
    "58.29C": "Édition de logiciels applicatifs",
    "62.01Z": "Programmation informatique",
    "62.02A": "Conseil en systèmes et logiciels informatiques",
    "62.02B": "Tierce maintenance de systèmes et d'applications informatiques",
    "62.03Z": "Gestion d'installations informatiques",
    "62.09Z": "Autres activités informatiques",
    "63.11Z": "Traitement de données, hébergement et activités connexes",
    "63.12Z": "Portails Internet",
}
# INSEE staff bands: code -> (from, to); None = no upper bound.
BANDS = {"01": (1, 2), "02": (3, 5), "03": (6, 9), "11": (10, 19), "12": (20, 49), "21": (50, 99),
         "22": (100, 199), "31": (200, 249), "32": (250, 499), "41": (500, 999), "42": (1000, 1999),
         "51": (2000, 4999), "52": (5000, 9999), "53": (10000, None)}
# Searched when the user has set no size on the Companies page.
DEFAULT_SIZE = (50, 249)
_UID = re.compile(r"FR(\d{9})")


def bands_for(size_min: int | None, size_max: int | None) -> list[str]:
    """The staff bands that overlap the size the user asked for."""
    low = size_min or DEFAULT_SIZE[0]
    high = size_max or DEFAULT_SIZE[1]
    return [code for code, (a, b) in BANDS.items() if a <= high and (b is None or b >= low)]


def search_params(bands: list[str], page: int) -> dict:
    return {"activite_principale": ",".join(ACTIVITIES), "tranche_effectif_salarie": ",".join(bands),
            "etat_administratif": "A", "per_page": PAGE_SIZE, "page": page}


def profile_of(result: dict) -> dict:
    """What the register says about the company, in the profile's terms: the
    staff band, the founding year, and profit or loss from the latest accounts."""
    out: dict = {}
    band = BANDS.get(result.get("tranche_effectif_salarie") or "")
    if band:
        low, high = band
        year = result.get("annee_tranche_effectif_salarie")
        span = f"{low}-{high}" if high else f"{low}+"
        out.update(headcount=low, headcount_max=high, headcount_group=0,
                   headcount_note=f"{span} staff (French register{', ' + str(year) if year else ''})")
    created = str(result.get("date_creation") or "")[:4]
    if created.isdigit():
        out.update(founded=int(created), founded_note="French register")
    finances = result.get("finances") if isinstance(result.get("finances"), dict) else {}
    years = sorted(y for y, v in finances.items() if str(y).isdigit() and isinstance(v, dict))
    if years:
        last = finances[years[-1]]
        net, revenue = last.get("resultat_net"), last.get("ca")
        if isinstance(net, (int, float)) and net:
            what = "profit" if net > 0 else "loss"
            note = f"Accounts {years[-1]}: net {what} €{abs(net) / 1e6:.1f}M"
            if isinstance(revenue, (int, float)) and revenue > 0:
                note += f" on €{revenue / 1e6:.1f}M revenue"
            out.update(funding="profitable" if net > 0 else "loss", funding_note=note)
    return out


def _clean_name(result: dict) -> str:
    """"SCALIAN (SCALIAN)" -> "SCALIAN"; "SYSOCO (TELAM - EASYPHONE)" keeps the
    trade names, they are what the company is known by."""
    name = " ".join(str(result.get("nom_complet") or result.get("nom_raison_sociale") or "").split())
    m = re.fullmatch(r"(.+?) \((.+)\)", name)
    if m and m.group(1).strip().lower() == m.group(2).strip().lower():
        return m.group(1).strip()
    return name


def names_of(result: dict) -> list[str]:
    """Every name the company goes by: acronym, trade names, legal name."""
    siege = result.get("siege") or {}
    names = [result.get("sigle"), *(siege.get("liste_enseignes") or []), result.get("nom_raison_sociale")]
    return [n for n in dict.fromkeys(" ".join(str(n).split()) for n in names if n) if n]


def company_of(result: dict) -> dict:
    """A register entry as a company row, before its website is found."""
    siege = result.get("siege") or {}
    code = result.get("activite_principale") or ""
    town = siege.get("libelle_commune") or ""
    return {"uid": f"FR{result['siren']}", "name": _clean_name(result), "country": "FR",
            "town": town.title() or None, "postcode": siege.get("code_postal") or None,
            "purpose": f"{ACTIVITIES.get(code, code)} ({code})", "office": None,
            "names": names_of(result), "profile": profile_of(result)}


def register_url(uid: str) -> str | None:
    m = _UID.fullmatch(uid or "")
    return f"https://annuaire-entreprises.data.gouv.fr/entreprise/{m.group(1)}" if m else None


# --------------------------------------------------------------------------- #
# The company's own website, proven to be theirs                               #
# --------------------------------------------------------------------------- #

_FORMS = re.compile(r"\b(sas|sasu|sarl|eurl|sa|sca|snc|selarl|scop|societe|groupe|group|france|holding|"
                    r"international)\b", re.I)
_LEGAL_PATHS = ("/mentions-legales", "/mentions-legales/", "/fr/mentions-legales", "/informations-legales",
                "/legal", "/legal-notice")


def _ascii(text: str | None) -> str:
    return unicodedata.normalize("NFKD", (text or "").lower()).encode("ascii", "ignore").decode()


def domain_candidates(names: list[str], forms: re.Pattern = _FORMS,
                      tlds: tuple[str, ...] = ("fr", "com")) -> list[str]:
    """Domains a company is likely to own, from each of its names: the
    country's own ending first (.fr by default)."""
    cores: list[str] = []
    for name in names:
        base = re.sub(r"\(.*?\)", " ", _ascii(name).replace("&", " "))
        words = re.findall(r"[a-z0-9]+", forms.sub(" ", base)) or re.findall(r"[a-z0-9]+", base)[:1]
        if words:
            cores += ["".join(words), "-".join(words), words[0], "".join(words[:2])]
    cores = [c for c in dict.fromkeys(cores) if len(c) >= 3]
    return [f"{core}.{tld}" for core in cores for tld in tlds][:10]


def siren_on(text: str | None, siren: str) -> bool:
    """Whether the page prints the SIREN - alone ("387 495 799"), as the start
    of the SIRET ("387 495 799 00012") or inside the VAT number
    ("FR 12 387495799"). Spacing and dots between digits do not matter."""
    if not re.fullmatch(r"\d{9}", siren or ""):
        return False
    collapsed = re.sub(r"(?<=\d)[\s\u00a0\u202f.]+(?=\d)", "", text or "")
    for run in re.findall(r"\d+", collapsed):
        if run == siren or (len(run) == 14 and run.startswith(siren)) or (len(run) == 11 and run.endswith(siren)):
            return True
    return False


def name_and_town(text: str | None, names: list[str], town: str | None,
                  forms: re.Pattern = _FORMS) -> bool:
    """One of the company's names without its legal form, and its registered
    town, on the same page."""
    towns = [w for w in re.findall(r"[a-z]+", _ascii(town)) if len(w) >= 3][:1]
    if not towns:
        return False
    page = _ascii(strip_html(text or ""))
    flat = re.sub(r"[^a-z0-9]", "", page)
    if not re.search(rf"(?<![a-z]){re.escape(towns[0])}(?![a-z])", page):
        return False
    for name in names:
        brand = re.sub(r"[^a-z0-9]", "", forms.sub(" ", _ascii(name)))
        if len(brand) >= 4 and brand in flat:
            return True
    return False


async def find_website(client, names: list[str], siren: str, town: str | None, *,
                       forms: re.Pattern = _FORMS, tlds: tuple[str, ...] = ("fr", "com"),
                       number: str = "SIREN", legal_paths: tuple[str, ...] = _LEGAL_PATHS) -> dict | None:
    """{"site", "proof", "home"} - proof `number` ("SIREN") or "name and town"
    - or None. Each domain bare and with www.; the proof looked for on the
    homepage, then on the legal and contact pages it links to, then where legal
    notices usually live. Norway's register uses it too: its organisation
    number is nine digits as well, printed alone or inside the VAT number."""
    for domain in domain_candidates(names, forms, tlds):
        home = await register._html(client, f"https://{domain}") or \
            await register._html(client, f"https://www.{domain}")
        if home is None:
            continue
        site = str(home.url).rstrip("/")
        host = urlparse(site).hostname
        legal = [u for t, u in register.page_links(home.text, str(home.url), limit=200)
                 if register._LEGAL_LINK.search(t) or register._LEGAL_LINK.search(u)]
        tried: set[str] = set()
        for url in [None, *legal[:3], *(f"{urlparse(site).scheme}://{host}{p}" for p in legal_paths)]:
            if url is not None and (url in tried or urlparse(url).hostname != host):
                continue
            if url is not None:
                tried.add(url)
            page = home if url is None else await register._html(client, url)
            if page is None:
                continue
            if siren_on(strip_html(page.text), siren):
                return {"site": site, "proof": number, "home": home.text}
            if name_and_town(page.text, names, town, forms):
                return {"site": site, "proof": "name and town", "home": home.text}
    return None


# --------------------------------------------------------------------------- #
# The register                                                                 #
# --------------------------------------------------------------------------- #

async def _results(api, bands: list[str], first: int, count: int) -> list[dict]:
    """Register entries `first` to `first + count`, in the register's order."""
    out: list[dict] = []
    page = first // PAGE_SIZE + 1
    skip = first % PAGE_SIZE
    while len(out) < skip + count:
        r = await api.get(API, params=search_params(bands, page))
        r.raise_for_status()
        data = r.json()
        out += data.get("results") or []
        if page >= int(data.get("total_pages") or 0):
            break
        page += 1
        await asyncio.sleep(0.3)                # 7 requests a second allowed
    return out[skip:skip + count]


async def find_companies(limit: int, offset: int, sizes: tuple[int | None, int | None] = (None, None),
                         find=None) -> tuple[list[dict], int]:
    """(companies with a proven website, register entries read) - the next
    `limit` entries from `offset`. One without a website is left out and comes
    back when the walk starts over. Raises when the register does not answer,
    so the run keeps France's place for the next one."""
    find = find or find_website
    async with httpx.AsyncClient(timeout=30.0, headers=HEADERS) as api:
        results = await _results(api, bands_for(*sizes), offset, limit)
    gate = asyncio.Semaphore(8)
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (JobFinder company check)"}) as client:

        async def one(result: dict):
            row = company_of(result)
            async with gate:
                site = await find(client, row["names"], result["siren"], row["town"])
            if not site:
                return None
            return {**row, "website": site["site"], "website_proof": site["proof"], "home": site["home"]}

        rows = [r for r in await asyncio.gather(*(one(r) for r in results)) if r]
    return rows, len(results)


async def profiles(uids: list[str]) -> dict[str, dict]:
    """{uid: profile} straight from the register, for companies being checked -
    the accounts may be newer than when the company was found. Never raises."""
    out: dict[str, dict] = {}
    sirens = [m.group(1) for m in (_UID.fullmatch(u or "") for u in uids) if m]
    if not sirens:
        return out
    try:
        async with httpx.AsyncClient(timeout=30.0, headers=HEADERS) as api:
            for siren in sirens:
                r = await api.get(API, params={"q": siren, "per_page": 1})
                if r.status_code == 200:
                    for result in r.json().get("results") or []:
                        if result.get("siren") == siren:
                            out[f"FR{siren}"] = profile_of(result)
                await asyncio.sleep(0.3)
    except Exception:  # noqa: BLE001 - the profile keeps what it had
        pass
    return out
