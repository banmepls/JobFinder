"""Companies that hire remotely where the user lives - found through their own
openings on Himalayas' public jobs API.

Rounds - about 110 people in Tel Aviv, hiring remotely across Europe through
Comeet - is in no register, on no map and not on Wikidata, so no other source
here could ever find it. It is on Himalayas: its Full Stack Developer opening
lists the countries it is open to. Measured 19 Nov 2026:

- The search answers by country (`country=` a name or ISO code): 2,130
  openings open to Armenia, 114 of them for "product manager". Twenty to a
  page, newest first after a few featured ones. About thirty quick requests and
  it answers 429 - so a run reads a few pages, slowly, and the next run goes on.
- Company pages there sit behind a challenge; the jobs API does not. It gives
  no company website, so one is found: a domain the ad itself names, else the
  company's name with a usual ending. It is kept only when that homepage names
  the company in its title - 25 of 40 companies in a sample.

A company found this way is a company that hires remotely in the user's country
TODAY - the realistic kind. It joins the list like any other: ranked against the
CV, its careers page and board read, its profile taken.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from urllib.parse import urlparse

from scrapers.base import strip_html

API = "https://himalayas.app/jobs/api/search"
PAGE_SIZE = 20          # openings per page: a shorter page is the last one
SOURCE_NOTE = "Himalayas (remote openings, himalayas.app)"
HEADERS = {"User-Agent": "JobFinder/1.0 (personal job search; remote employers)"}

# A domain named in an ad: a link or a mail address. Only one that carries the
# company's own name is tried - which is what keeps out the job system
# (comeet.com, lever.co), the social networks and the mail providers, without a
# list that would also skip greenhouse.io for Greenhouse itself.
_DOMAIN = re.compile(r"(?:https?://|www\.|@)([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})", re.I)
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_ENDINGS = ("com", "io", "ai", "co", "app", "dev")
_LEGAL = {"ltd", "inc", "llc", "gmbh", "corp", "corporation", "limited", "plc", "sa", "bv", "ag", "oy",
          "ab", "srl", "sas", "the", "and"}


def clean_country(raw: str | None) -> str:
    """A country as the user typed it - letters, spaces and a few marks - or
    '' when it is anything else. It goes into a query string, nowhere else."""
    text = " ".join((raw or "").split())
    return text if re.fullmatch(r"[A-Za-z][A-Za-z .'()\-]{1,58}", text) else ""


def clean_query(raw: str | None) -> str:
    return " ".join(re.sub(r"[^\w +#.\-]", " ", raw or "").split())[:60]


async def search(client, country: str, query: str | None = None, page: int = 1) -> list[dict] | None:
    """One page of openings open to people in `country`. None when the service
    is busy (429) or down - the caller stops and the next run goes on."""
    params: dict = {"country": country, "page": page}
    if query:
        params["q"] = query
    try:
        r = await client.get(API, params=params)
    except Exception:  # noqa: BLE001
        return None
    if r.status_code != 200:
        return None
    try:
        jobs = r.json().get("jobs")
    except ValueError:
        return None
    return jobs if isinstance(jobs, list) else None


def companies_from(jobs: list[dict]) -> "OrderedDict[str, dict]":
    """The companies behind the openings, in the order first seen: their
    name, the titles they hire for, and the ads' text."""
    out: OrderedDict[str, dict] = OrderedDict()
    for j in jobs:
        slug = str(j.get("companySlug") or "").strip().lower()
        name = " ".join(str(j.get("companyName") or "").split())
        if not slug or not name:
            continue
        c = out.setdefault(slug, {"slug": slug, "name": name, "titles": [], "texts": []})
        title = " ".join(str(j.get("title") or "").split())
        if title and title not in c["titles"]:
            c["titles"].append(title)
        if len(c["texts"]) < 3:
            c["texts"].append(str(j.get("description") or "")[:20000])
    return out


def _registrable(host: str) -> str:
    """careers.rounds.com -> rounds.com; shop.example.co.uk -> example.co.uk."""
    labels = host.split(".")
    keep = 3 if len(labels) >= 3 and labels[-2] in ("co", "com", "org", "net", "ac") else 2
    return ".".join(labels[-keep:])


def domain_candidates(slug: str, texts: list[str], limit: int = 7) -> list[tuple[str, str]]:
    """[(domain, how)] to try for a company's website: domains its ads name
    that carry its name ("ad"), then its name with the usual endings ("name")."""
    core = re.sub(r"[^a-z0-9]", "", slug.lower())
    out: list[tuple[str, str]] = []
    if len(core) < 2:
        return out
    seen: set[str] = set()
    for text in texts:
        for raw in _DOMAIN.findall(text or ""):
            host = raw.lower().removeprefix("www.")
            if not _HOST.fullmatch(host):
                continue
            domain = _registrable(host)
            flat = re.sub(r"[^a-z0-9]", "", domain.rsplit(".", 1)[0])
            if (core in flat or (len(flat) >= 4 and flat in core)) and domain not in seen:
                seen.add(domain)
                out.append((domain, "ad"))
    for ending in _ENDINGS:
        domain = f"{core}.{ending}"
        if domain not in seen:
            seen.add(domain)
            out.append((domain, "name"))
    return out[:limit]


def names_company(html: str | None, name: str) -> bool:
    """Whether a homepage's title or site name carries the company's name -
    its first two words that are not a legal form. A namesake's site has
    another name in its title; a parked domain has none."""
    words = [w for w in re.findall(r"\w+", name.lower()) if len(w) > 2 and w not in _LEGAL][:2]
    if not words:
        return False
    title = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    site = re.search(r'og:site_name"[^>]*content="([^"]+)"', html or "", re.I)
    head = set(re.findall(r"\w+", " ".join(strip_html(m.group(1)) for m in (title, site) if m).lower()))
    return all(w in head for w in words)


_PARKED_HOST = re.compile(r"ww\d+\.", re.I)
_PARKED_TITLE = re.compile(r"for sale|buy this domain|domain (?:name )?(?:is )?(?:parked|available)|"
                           r"\bparked\b", re.I)


def parked(html: str | None, url: str) -> bool:
    """A parked domain: measured 19 Nov 2026, binance.dev answered from
    ww38.binance.dev with the title "binance.dev" - which carries the name.
    A redirect to a ww<digits> host, a title that is only the domain, or one
    that offers it for sale."""
    host = (urlparse(url).hostname or "").lower()
    bare = host.removeprefix("www.")
    title = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    text = " ".join(strip_html(title.group(1)).split()).lower() if title else ""
    return bool(_PARKED_HOST.match(host) or _PARKED_TITLE.search(text)
                or text in (bare, _registrable(bare), "www." + bare))


async def find_site(client, company: dict, fetch) -> tuple[tuple[str, str], str] | None:
    """((html, url), how) of the company's website, or None. `fetch(client,
    url)` -> (html, url) or None."""
    for domain, how in domain_candidates(company["slug"], company["texts"]):
        page = await fetch(client, f"https://{domain}")
        if page and not parked(page[0], page[1]) and names_company(page[0], company["name"]):
            return page, ("named in its job ad" if how == "ad" else "its name on its homepage")
    return None
