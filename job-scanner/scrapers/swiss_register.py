"""Swiss companies from the commercial register, and their own websites.

The hidden job market: companies that hire but never post on a job board. They
are found here by what they DO - the registered purpose (Zweck) every Swiss
company files - rather than by an advert, and then looked up on their own site.

The register is Zefix, the Federal Office of Justice's central business name
index, read through LINDAS: the federal linked-data service, public SPARQL, no
login, the whole register refreshed daily (open data, source must be named).
The REST API next door wants credentials and searches by name only. What the
register does NOT hold is a website, so that is guessed from the name and then
PROVEN: a site counts only when it shows the company's UID or exact legal name,
which Swiss imprints carry and Swiss law keeps unique. Measured 11 Nov 2026 on
40 AI/fintech/software companies: 19 sites found and proven, 8 with a careers
link, 1 using a known job system - the other careers pages exist nowhere else.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from urllib.parse import urljoin, urlparse

import httpx

from scrapers.base import strip_html

logger = logging.getLogger(__name__)

ENDPOINT = "https://ld.admin.ch/query"
GRAPH = "https://lindas.admin.ch/foj/zefix"
SOURCE_NOTE = "Zefix, Federal Office of Justice, via LINDAS (open data)"
# eCH-0097 legal-form codes, the same in every language: AG/SA and GmbH/Sàrl.
# Sole traders and associations do not employ anyone worth a search.
LEGAL_FORMS = {"0106": "AG", "0107": "GmbH"}
_FORM_URI = "https://ld.admin.ch/ech/97/legalforms/{}"

# A search term is letters (any language), digits, spaces and hyphens - nothing
# else. It goes into a SPARQL string used as a regex, and a quote, a backslash
# or a bracket from the model or the form must never reach the query.
_TERM = re.compile(r"^\w[\w \-]{1,38}\w$")


def clean_terms(raw) -> list[str]:
    """The purpose terms safe to search with, lowercased and deduplicated."""
    items = raw.splitlines() if isinstance(raw, str) else list(raw or [])
    out: list[str] = []
    for item in items:
        term = " ".join(str(item).split()).lower()
        if _TERM.match(term) and "_" not in term and term not in out:
            out.append(term)
    return out[:15]


def uid_display(uid: str) -> str:
    """CHE123456789 -> CHE-123.456.789, as the register and imprints write it."""
    d = re.sub(r"\D", "", uid or "")
    return f"CHE-{d[:3]}.{d[3:6]}.{d[6:]}" if len(d) == 9 else uid


def register_url(uid: str) -> str:
    """The company's public entry in the federal UID register."""
    return f"https://www.uid.admin.ch/Detail.aspx?uid_id={uid_display(uid)}"


def company_query(terms: list[str], limit: int, offset: int) -> str:
    """Active AG/GmbH companies whose registered purpose contains a term.

    Ordered by identifier so that `offset` walks the same list run after run.
    Companies being wound up stay in the register as "... in Liquidation" and
    are left out: they hire no one."""
    forms = ", ".join(f"<{_FORM_URI.format(c)}>" for c in LEGAL_FORMS)
    pattern = "|".join(clean_terms(terms))
    return f"""
PREFIX schema: <http://schema.org/>
PREFIX admin: <https://schema.ld.admin.ch/>
SELECT ?id ?name ?form ?purpose ?town ?canton WHERE {{
  GRAPH <{GRAPH}> {{
    ?c a admin:ZefixOrganisation ;
       schema:legalName ?name ;
       schema:description ?purpose ;
       schema:identifier ?id ;
       schema:additionalType ?form ;
       schema:address ?a .
    ?a schema:addressLocality ?town .
    OPTIONAL {{ ?a schema:addressRegion ?canton }}
    FILTER(?form IN ({forms}))
    FILTER(CONTAINS(STR(?id), "/UID/"))
    FILTER(!REGEX(?name, "liquidation|liquidazione", "i"))
    FILTER(REGEX(?purpose, "{pattern}", "i"))
  }}
}} ORDER BY ?id LIMIT {int(limit)} OFFSET {int(offset)}
"""


async def find_companies(terms: list[str], limit: int = 200, offset: int = 0,
                         client: httpx.AsyncClient | None = None) -> list[dict]:
    """Companies from the register whose purpose matches. [] when no term is usable."""
    if not clean_terms(terms):
        return []
    own = client is None
    client = client or httpx.AsyncClient(timeout=180.0, headers={
        "Accept": "application/sparql-results+json", "User-Agent": "JobFinder"})
    try:
        r = await client.post(ENDPOINT, data={"query": company_query(terms, limit, offset)})
        r.raise_for_status()
        rows = r.json()["results"]["bindings"]
    finally:
        if own:
            await client.aclose()
    out, seen = [], set()
    for row in rows:
        uid = row["id"]["value"].rsplit("/", 1)[-1]
        if uid in seen:            # a company with two addresses comes back twice
            continue
        seen.add(uid)
        code = row["form"]["value"].rsplit("/", 1)[-1]
        out.append({
            "uid": uid,
            "name": row["name"]["value"],
            "legal_form": LEGAL_FORMS.get(code, code),
            "purpose": row["purpose"]["value"],
            "town": row["town"]["value"],
            "canton": (row.get("canton") or {}).get("value", "").rsplit("/", 1)[-1] or None,
        })
    return out


# --------------------------------------------------------------------------- #
# The company's own website, proven to be theirs                               #
# --------------------------------------------------------------------------- #

_LEGAL_WORDS = re.compile(
    r"\b(ag|sa|gmbh|sàrl|sarl|sagl|ltd|llc|inc|holding|switzerland|schweiz|suisse|svizzera|"
    r"international|group|gruppe)\b")
# The legal form alone, for the name a small firm actually writes on its site.
_FORMS = re.compile(r"\b(ag|sa|gmbh|sàrl|sarl|sagl|ltd|llc|inc)\b\.?|\bin liquidation\b", re.I)
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "ae", "Ö": "oe", "Ü": "ue"})
# Where an imprint usually lives when the homepage does not carry the UID. The
# homepage's own legal and contact links are tried before these.
_IMPRINT_PATHS = ("/impressum", "/imprint", "/en/imprint", "/de/impressum",
                  "/legal", "/mentions-legales")
_LEGAL_LINK = re.compile(
    r"impressum|imprint|legal|rechtlich|mentions|note[- ]legali|kontakt|contact|datenschutz|privacy|"
    r"disclaimer",
    re.I)
# A UID however an imprint spaces or punctuates it: "CHE-123.456.789",
# "CHE123.456.789", "CHE 123 456 789", "UID: CHE-123456789 MWST".
_UID_ANY = re.compile(r"CHE[\s\u00a0\u2009\-.:]*(\d{3})[\s\u00a0\u2009.\-]*(\d{3})[\s\u00a0\u2009.\-]*(\d{3})",
                      re.I)


def _ascii(text: str, umlauts: bool = False) -> str:
    text = text.lower()
    if umlauts:
        text = text.translate(_UMLAUTS)
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


# Tried after .ch and .com, for the three likeliest names. Measured 26 Nov
# 2026 on 100 Swiss companies whose site .ch/.com did not find: 9 were found,
# with the same proof, on .ai (4), .io (2), .swiss, .digital and .com.
_MORE_ENDINGS = ("swiss", "io", "ai", "tech", "digital", "net")


def domain_candidates(name: str) -> list[str]:
    """Domains a company is likely to own, from its legal name: core.ch first,
    then .com, then the endings tech firms favour. "Zürcher Daten" is tried as
    zurcherdaten and zuercherdaten - Swiss domains write umlauts both ways."""
    cores: list[str] = []
    for umlauts in (False, True):
        base = re.sub(r"\(.*?\)", " ", _ascii(name, umlauts).replace("&", " "))
        words = re.findall(r"[a-z0-9]+", _LEGAL_WORDS.sub(" ", base)) or re.findall(r"[a-z0-9]+", base)[:1]
        if words:
            cores += ["".join(words), "-".join(words), words[0], "".join(words[:2])]
    cores = [c for c in dict.fromkeys(cores) if len(c) >= 3]
    first = [f"{core}.{tld}" for core in cores for tld in ("ch", "com")][:10]
    return first + [f"{core}.{tld}" for core in cores[:3] for tld in _MORE_ENDINGS]


def _town_words(town: str | None) -> list[str]:
    """The word of a registered town a site would write: "Ecublens VD" ->
    ecublens, "Niederwangen b. Bern" -> niederwangen, "St. Gallen" -> gallen."""
    words = [w for w in re.findall(r"[^\W\d_]+", (town or "").split("(")[0]) if len(w) >= 3]
    if not words:
        return []
    return list(dict.fromkeys([_ascii(words[0]), _ascii(words[0], True)]))


def _name_and_town(text: str, name: str, town: str | None) -> bool:
    """The company's name without its legal form, and its registered town, on
    the same page. Small firms write "klarITy Solutions, 6312 Steinhausen" and
    never "klarITy Solutions AG": measured 17 Nov 2026 on 60 Swiss companies
    whose site was not found, the full legal name was the missing piece on the
    sites that were theirs."""
    towns = _town_words(town)
    if not towns:
        return False
    visible = strip_html(text)
    for umlauts in (False, True):
        brand = re.sub(r"[^a-z0-9]", "", _ascii(_FORMS.sub(" ", name), umlauts))
        page = _ascii(visible, umlauts)
        if len(brand) >= 3 and brand in re.sub(r"[^a-z0-9]", "", page) and any(
                re.search(rf"(?<![a-z]){re.escape(t)}(?![a-z])", page) for t in towns):
            return True
    return False


def proof_of(text: str, name: str, uid: str, swiss: bool = True, town: str | None = None) -> str | None:
    """'UID', 'name' or 'name and town' when the page shows it belongs to this
    company, else None.

    The UID is proof anywhere. The legal name is unique only inside
    Switzerland - a German "Markant AG" can sit on markant.com - so it counts
    only when `swiss` says the site is Swiss (a .ch domain, or the page names
    the company's registered town). Without the legal form, the name counts
    only next to the registered town."""
    digits = re.sub(r"\D", "", uid or "")
    if len(digits) == 9 and any("".join(m.groups()) == digits for m in _UID_ANY.finditer(text or "")):
        return "UID"
    if swiss and " ".join(name.lower().split()) in " ".join((text or "").lower().split()):
        return "name"
    if _name_and_town(text or "", name, town):
        return "name and town"
    return None


async def _html(client, url: str):
    try:
        r = await client.get(url)
    except Exception:  # noqa: BLE001 - an unreachable guess is just a wrong guess
        return None
    if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
        return None
    return r


def _is_swiss(site: str, page_text: str, town: str | None) -> bool:
    host = urlparse(site).hostname or ""
    return host.endswith((".ch", ".swiss")) or any(t in _ascii(page_text) for t in _town_words(town))


async def find_website(client, name: str, uid: str, town: str | None = None) -> dict | None:
    """The company's site, only when a page on it proves it is theirs.

    {"site", "proof", "home"} or None. A guessed domain that merely answers is
    not enough: "markant.ch" may be any Markant. Each domain is tried bare and
    with www., and proof is looked for on the homepage, then on the legal and
    contact pages it links to, then where imprints usually live."""
    for domain in domain_candidates(name):
        home = await _html(client, f"https://{domain}") or await _html(client, f"https://www.{domain}")
        if home is None:
            continue
        site = str(home.url).rstrip("/")
        legal = [u for t, u in page_links(home.text, str(home.url), limit=200)
                 if _LEGAL_LINK.search(t) or _LEGAL_LINK.search(u)]
        tried: set[str] = set()
        for url in [None, *legal[:3], *(site + p for p in _IMPRINT_PATHS)]:
            if url is not None and (url in tried or urlparse(url).hostname != urlparse(site).hostname):
                continue
            if url is not None:
                tried.add(url)
            page = home if url is None else await _html(client, url)
            if page is None:
                continue
            proof = proof_of(page.text, name, uid, _is_swiss(site, page.text, town), town)
            if proof:
                return {"site": site, "proof": proof, "home": home.text}
    return None


def page_links(html: str, base: str, limit: int = 80) -> list[tuple[str, str]]:
    """(link text, absolute URL) pairs, so a model reading the page can cite a
    posting's own link instead of inventing one."""
    out: list[tuple[str, str]] = []
    for href, label in re.findall(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', html or "", re.S | re.I):
        text = " ".join(strip_html(label).split())
        url = urljoin(base, href)
        if text and urlparse(url).scheme in ("http", "https") and (text, url) not in out:
            out.append((text[:80], url))
        if len(out) >= limit:
            break
    return out


async def fetch_page(client, url: str) -> tuple[str, str] | None:
    """(html, final url) of a page, or None."""
    page = await _html(client, url)
    return (page.text, str(page.url)) if page is not None else None
