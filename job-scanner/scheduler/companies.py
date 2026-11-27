"""The company search: the register, a ranking against the CV, the companies'
own websites and careers pages - run in the background from the Companies page.

One run takes the next page of register matches, ranks every company not ranked
yet, then checks the websites of the best fits. Openings read off a careers page
become jobs and go through the normal scoring; everything else stays on the
Companies page as a target to approach directly. Nothing here deletes or
overwrites what the user decided about a company.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from apscheduler.triggers.interval import IntervalTrigger

import providers
from db import queries
from matcher import companies as ai
from matcher import language
from scrapers import (careers, company_language, french_register, norway_register, osm_offices,
                      remote_hiring, wikidata_companies)
from scrapers import company_profile as profile
from scrapers import swiss_register as register
from scrapers.base import JobListing, strip_html

logger = logging.getLogger(__name__)

# Switzerland from its register; France and Norway from theirs too, with staff
# and accounts; the rest from the map and, where it holds too few - Canada and
# Germany included, too big for the map - Wikidata.
COUNTRY_NAMES = {"CH": "Switzerland", "FR": "France", "NO": "Norway", **osm_offices.COUNTRIES,
                 "CA": "Canada", "DE": "Germany"}
PAGE = 200          # register matches taken per run
# Map offices taken per country per run. Each costs a homepage fetch before it
# can be ranked, so fewer than the register's 200.
OSM_PAGE = 100
# French register entries per run: each costs a website search (up to ~14
# requests) before it can be ranked. Norway's: an accounts lookup each, and a
# website search for those without one on record.
FR_PAGE = 50
NO_PAGE = 50
MIN_FIT = 60        # ranked at least this well before a website is looked for
# Companies checked per run, and how many at a time. Measured 26 Nov 2026: 40
# a run, one at a time, left 1,700 good fits waiting - some 40 days of daily
# runs - and the check is where a website, a careers page, openings and remote
# work are found. Each costs up to ~30 page requests and one or two model calls;
# the calls stay one at a time, _PACE apart, whatever runs side by side.
CHECK_LIMIT = 150
CHECK_PARALLEL = 6
# The version of the website and careers check. Raising it makes every company
# checked by an older one due again, best fit first after the new ones.
# 2 (17 Nov 2026): more ways to prove a Swiss site, careers pages at the usual
# addresses, job boards read directly, remote work and relocation.
# 3 (19 Nov 2026): the company's profile - headcount, founding year, funding,
# business - and the posting dates of its openings.
CHECK_VERSION = 3
# A company added by its website: "web-" and its host.
_WEB_UID = re.compile(r"web-([a-z0-9.-]{3,80})")
# Seconds between model calls. Gemini's free tier allows 15 requests a minute;
# a run makes one per 15 companies ranked and one per careers page read.
_PACE = 4.5
# Remote openings on Himalayas, per run: REMOTE_BUDGET requests, REMOTE_PACE
# seconds apart, under the ~30 that earn a 429. The newest page first; then the
# user's saved-search titles in turn, up to REMOTE_TITLE_PAGES pages each and
# REMOTE_TITLE_BUDGET requests in all - measured, Rounds' Full Stack Developer
# opening was on page 2 for "Full Stack Engineer"; then the walk through every
# opening with what is left. At most REMOTE_NEW new companies a run have their
# website looked for.
REMOTE_BUDGET = 21
REMOTE_TITLE_PAGES = 3
REMOTE_TITLE_BUDGET = 12
REMOTE_NEW = 60
REMOTE_PACE = 2.0

# The model's turn: one call at a time across companies checked side by side,
# _PACE seconds apart. Rebuilt per event loop - a lock belongs to one.
_turn: dict = {"lock": None, "loop": None, "last": 0.0}


async def _model_turn() -> None:
    loop = asyncio.get_running_loop()
    if _turn["loop"] is not loop:
        _turn.update(lock=asyncio.Lock(), loop=loop, last=0.0)
    async with _turn["lock"]:
        wait = _turn["last"] + _PACE - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)
        _turn["last"] = loop.time()

# Automatic runs. A check every half hour rather than a fixed time of day: the
# desktop app is open when the user has it open, and a run due while it was
# closed or asleep happens at the next check instead of being skipped.
AUTO = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}
AUTO_LABELS = {"": "Off", "daily": "Every day", "weekly": "Every week"}
TICK = timedelta(minutes=30)
_JOB_ID = "companies_auto"

_state: dict = {"running": False}


def status() -> dict:
    return dict(_state)


def _set(**kw) -> None:
    _state.update(kw)


def countries_of(settings_row: dict) -> list[str]:
    """The countries the company search covers; Switzerland when none is set."""
    picked = [c for c in (settings_row.get("company_countries") or "").split(",")
              if c in COUNTRY_NAMES]
    return picked or ["CH"]


def link(uid: str) -> str:
    """Where a company's entry can be seen: its OpenStreetMap office, its
    Wikidata item, its own website when the user added it, or its entry in
    the Swiss federal UID register."""
    web = _WEB_UID.fullmatch(uid or "")
    if web:
        return f"https://{web.group(1)}"
    return (osm_offices.element_url(uid) or wikidata_companies.item_url(uid)
            or french_register.register_url(uid) or norway_register.register_url(uid)
            or register.register_url(uid))


def _where(company: dict) -> str:
    """'Zug, Switzerland' - the town and the country, whichever are known."""
    return ", ".join(x for x in (company.get("town"),
                                 COUNTRY_NAMES.get(company.get("country") or "CH")) if x)


async def my_languages(settings_row: dict | None = None) -> tuple[set[str], str]:
    """The languages the user works in, and where they came from: "chosen" on
    the Companies page, else "cv" - the CV's languages section and any named in
    the AI instructions. An empty set means no language filter, and so does a
    CV that lists none of Switzerland's: hiding every company is no answer."""
    row = settings_row if settings_row is not None else await queries.get_app_settings()
    chosen = row.get("company_languages")
    if chosen is not None:
        return {c for c in chosen.split(",") if c}, "chosen"
    profile = await queries.get_profile_full()
    found = (language.cv_languages(profile.get("resume_text"))
             | language.accepted_languages(profile.get("instructions")))
    return (found if found & set(language.OFFERED) else set()), "cv"


async def run(terms_text: str, automatic: bool = False) -> None:
    """One company search. Never raises: an error ends the run and is shown."""
    if _state.get("running"):
        return
    _state.clear()
    started = datetime.now(timezone.utc).isoformat()
    _set(running=True, stage="Searching the register", found=0, new=0, ranked=0,
         checked=0, sites=0, openings=0, foreign=0, error=None, automatic=automatic,
         started_at=started)
    await queries.save_company_last_run(started)
    try:
        await _run(terms_text)
    except Exception as exc:  # noqa: BLE001 - the page shows it; the next run retries
        logger.exception("Company search failed: %s", exc)
        _set(error=str(exc)[:300])
    finally:
        _set(running=False, stage="Done", finished_at=datetime.now(timezone.utc).isoformat())


async def _run(terms_text: str) -> None:
    settings_row = await queries.get_app_settings()
    countries = countries_of(settings_row)
    terms = register.clean_terms(terms_text)
    remote_country = remote_hiring.clean_country(settings_row.get("company_remote_country"))
    if "CH" in countries:
        if terms:
            await _swiss(terms, settings_row)
        elif countries == ["CH"] and not remote_country:
            _set(error="No usable search terms - one per line, letters only.")
            return
    mapped = [c for c in countries if c != "CH"]
    if mapped:
        await _mapped(mapped, settings_row)
    if remote_country:
        await _remote(remote_country, int(settings_row.get("company_remote_offset") or 0),
                      int(settings_row.get("company_remote_title") or 0))

    ready = await _prepare(settings_row)
    if ready is None:
        return
    cv_text, ai_kw, mine = ready
    await _rank(await queries.unranked_companies(), cv_text, ai_kw)
    # Websites and careers pages of the best fits, and the user's own.
    await _check_many(await queries.companies_to_check(MIN_FIT, CHECK_LIMIT, CHECK_VERSION), ai_kw, mine)


async def _prepare(settings_row: dict) -> tuple[str, dict, set[str]] | None:
    """(CV, scanning model settings, the user's languages), or None with the
    reason shown when a run cannot rank or read anything."""
    from scheduler import jobs as sched     # the scan's helpers: same CV, same client settings

    cv_text = await sched.scan_cv()
    if not cv_text:
        _set(error="Upload your CV on the Profile page first - companies are ranked against it.")
        return None
    ai_kw = dict(model=providers.resolve_model(settings_row, "fast"), **sched._ai(settings_row))
    if not ai_kw.get("api_key"):
        _set(error="No API key for the scanning service - add one in Settings.")
        return None
    mine, _ = await my_languages(settings_row)
    return cv_text, ai_kw, mine


async def _rank(todo: list[dict], cv_text: str, ai_kw: dict) -> None:
    """Rank against the CV. A failed batch stays unranked for the next run;
    never a zero."""
    _set(stage="Ranking companies against your CV", total=len(todo))
    for start in range(0, len(todo), ai.RANK_BATCH):
        batch = todo[start:start + ai.RANK_BATCH]
        try:
            fits = await ai.rank_companies(batch, cv_text, **ai_kw)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ranking batch failed, left for the next run: %s", exc)
            fits = {}
        for uid, (fit, reason) in fits.items():
            await queries.save_company_fit(uid, fit, reason)
        _set(ranked=_state["ranked"] + len(fits))
        await asyncio.sleep(_PACE)


async def _check_many(to_check: list[dict], ai_kw: dict, mine: set[str]) -> None:
    """Website, careers page, openings and profile of each company; then the
    openings found are scored like any job."""
    from scheduler import jobs as sched

    _set(stage="Looking for their websites and careers pages", total=len(to_check))
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (JobFinder company check)"}) as client:
        # Websites six at a time - plain page fetches; the model calls after
        # them stay one at a time and paced.
        gate = asyncio.Semaphore(6)

        async def site_of(company: dict):
            async with gate:
                if company.get("website"):
                    # Given by the map, Wikidata or the user, or proven by an
                    # earlier check: kept. A homepage that does not answer
                    # today leaves it as it is - "" reads as nothing new.
                    page = await register.fetch_page(client, company["website"])
                    return company, {"site": company["website"],
                                     "proof": company.get("website_proof") or "map",
                                     "home": page[0] if page else ""}
                return company, await register.find_website(client, company["name"], company["uid"],
                                                            company.get("town"))

        found = await asyncio.gather(*(site_of(c) for c in to_check))
        # One question to Wikidata for the lot: by item, or by website.
        wd = await wikidata_companies.facts(
            [{"uid": c["uid"], "website": s["site"] if s else c.get("website")} for c, s in found])
        # France and Norway: the register's staff, founding date and latest accounts.
        uids = [c["uid"] for c, _ in found]
        official = {**await french_register.profiles(uids), **await norway_register.profiles(uids)}
        # CHECK_PARALLEL companies at a time: careers pages, boards and job ads
        # are fetched side by side, and the model calls take turns
        # (_model_turn). One company failing does not stop the others.
        checking = asyncio.Semaphore(CHECK_PARALLEL)

        async def check_one(company: dict, site) -> int:
            async with checking:
                try:
                    seen: dict = {}
                    added = await _check(client, company, site, ai_kw, mine, seen)
                    await _profile(client, company, site, seen, ai_kw, mine, wd.get(company["uid"]),
                                   official.get(company["uid"]))
                except Exception as exc:  # noqa: BLE001 - its check stays due for the next run
                    logger.warning("Checking %s failed: %s", company.get("name"), exc)
                    added = 0
                _set(checked=_state["checked"] + 1)
                return added

        stored = sum(await asyncio.gather(*(check_one(c, s) for c, s in found)))
    if stored:
        _set(stage="Scoring the openings found")
        await sched.process_new_jobs(force=True)


async def _swiss(terms: list[str], settings_row: dict) -> None:
    """The next page of Swiss register matches for the terms."""
    joined = "\n".join(terms)
    offset = int(settings_row.get("company_offset") or 0)
    if joined != (settings_row.get("company_terms") or ""):
        offset = 0                          # new terms: start their list from the top
    rows = await register.find_companies(terms, PAGE, offset)
    if not rows and offset:
        # Past the end of the list: start again from the top. Companies
        # registered since sit among the known ones there (the list is in UID
        # order and UIDs are not sequential), and the known ones cost nothing.
        offset = 0
        rows = await register.find_companies(terms, PAGE, offset)
    _set(found=_state["found"] + len(rows), new=_state["new"] + await queries.add_companies(rows))
    await queries.save_company_search(joined, offset + len(rows))


def _offsets(settings_row: dict) -> dict[str, int]:
    try:
        raw = json.loads(settings_row.get("company_offsets") or "{}")
    except ValueError:
        return {}
    return {k: int(v) for k, v in raw.items() if isinstance(v, int)} if isinstance(raw, dict) else {}


async def _mapped(countries: list[str], settings_row: dict) -> None:
    """The next map offices of each country, each described by its own
    homepage - the map says nothing about what a company does, and the ranking
    needs something to read. One country failing (the map service is shared
    and busy) does not stop the others."""
    offsets = _offsets(settings_row)
    filters = profile.parse_filters(_json(settings_row.get("company_filters")))
    sizes = (filters["size_min"], filters["size_max"])
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (JobFinder company check)"}) as client:
        for i, country in enumerate(countries):
            if i:
                await asyncio.sleep(_PACE * 4)  # the map service is shared: one country at a time
            _set(stage=f"Finding companies: {COUNTRY_NAMES[country]}")
            offset = offsets.get(country, 0)
            try:
                rows, read = await _find(country, offset, sizes)
                if not read and offset:
                    offset = 0              # past the end: from the top, as for the register
                    rows, read = await _find(country, offset, sizes)
            except Exception as exc:  # noqa: BLE001 - the next run retries the same page
                logger.warning("Companies for %s not found: %s", country, exc)
                _set(map_errors=[*_state.get("map_errors", []), COUNTRY_NAMES[country]])
                continue
            # By entries READ, not kept: a French entry without a website is
            # left out, and the walk must still move past it.
            offsets[country] = offset + read
            known = await queries.known_company_uids([r["uid"] for r in rows])
            described = await _describe(client, [r for r in rows if r["uid"] not in known])
            _set(found=_state["found"] + len(rows),
                 new=_state["new"] + await queries.add_companies(described))
            for row in described:           # France: staff band, founding date, accounts
                if row.get("profile"):
                    await queries.save_company_profile(row["uid"], row["profile"])
            await queries.save_company_offsets(offsets)


def _json(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def _search_phrases() -> list[str]:
    """The job titles of the user's own saved searches, one per line, in the
    order saved - the roles a remote opening is most worth looking for."""
    phrases: list[str] = []
    for search in await queries.list_enabled_searches():
        for line in (search.get("keywords") or "").splitlines():
            phrase = remote_hiring.clean_query(line)
            if phrase and phrase.lower() not in {p.lower() for p in phrases}:
                phrases.append(phrase)
    return phrases


async def _remote(country: str, offset: int, title_at: int = 0) -> None:
    """Companies with remote openings open to people in `country`, found on
    Himalayas: the newest openings, the user's own job titles - a few each
    run, taking turns - and a walk through the rest that the next run
    continues. Each new company has its website found and proven, and joins
    the list to be ranked and checked. The service busy or down ends this part
    of the run, not the run; the next one goes on from where it stopped."""
    _set(stage=f"Finding companies hiring remotely in {country}")
    titles = await _search_phrases()
    jobs: list[dict] = []
    used, busy = 0, False
    walk_start = max(2, offset + 1)
    walked, ended = 0, False
    next_title = title_at % len(titles) if titles else 0
    async with httpx.AsyncClient(timeout=30.0, headers=remote_hiring.HEADERS) as api:

        async def ask(query, page):
            nonlocal used, busy
            if used:
                await asyncio.sleep(REMOTE_PACE)
            used += 1
            got = await remote_hiring.search(api, country, query, page)
            busy = got is None
            return got

        jobs += await ask(None, 1) or []                    # the newest
        for k in range(len(titles)):
            title = titles[(title_at + k) % len(titles)]
            finished = False
            for page in range(1, REMOTE_TITLE_PAGES + 1):
                if busy or used >= 1 + REMOTE_TITLE_BUDGET:
                    break
                got = await ask(title, page)
                if got is None:
                    break
                jobs += got
                finished = len(got) < remote_hiring.PAGE_SIZE or page == REMOTE_TITLE_PAGES
                if finished:
                    break
            if not finished:
                break                                       # cut short: this title first next time
            next_title = (title_at + k + 1) % len(titles)
        while not busy and used < REMOTE_BUDGET:            # the walk
            got = await ask(None, walk_start + walked)
            if got is None:
                break
            walked += 1
            jobs += got
            if not got:
                ended = True                                # past the end: next run from the top
                break
    if busy:
        _set(remote_busy=True)
    await queries.save_company_remote(offset=0 if ended else walk_start - 1 + walked, title=next_title)

    found = remote_hiring.companies_from(jobs)
    seen = await queries.remote_seen(list(found))
    todo = [c for slug, c in found.items() if slug not in seen][:REMOTE_NEW]
    gate = asyncio.Semaphore(6)
    added = 0
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (JobFinder company check)"}) as client:

        async def one(company: dict) -> int:
            async with gate:
                hit = await remote_hiring.find_site(client, company, register.fetch_page)
            if not hit:
                await queries.save_remote_seen(company["slug"], None)
                return 0
            (html, url), how = hit
            host = wikidata_companies.host_of(url)
            known = await queries.company_with_host(host) if host else None
            if known or not host:
                await queries.save_remote_seen(company["slug"], known["uid"] if known else None)
                return 0
            titles = company["titles"][:3]
            parts = urlparse(url)
            uid = f"web-{host}"
            await queries.add_companies([{
                "uid": uid, "name": company["name"], "country": "",
                "website": f"{parts.scheme}://{parts.netloc}", "website_proof": how,
                "purpose": (osm_offices.describe(html) + " | Hiring remotely: " + "; ".join(titles))[:900],
                "site_languages": ",".join(company_language.site_languages(html)) or None,
                "found_via": "Himalayas",
                "found_note": f"Remote openings open to {country}: {'; '.join(titles)}"[:300]}])
            await queries.save_remote_seen(company["slug"], uid)
            return 1

        added = sum(await asyncio.gather(*(one(c) for c in todo)))
    _set(found=_state.get("found", 0) + len(found), new=_state.get("new", 0) + added, remote_new=added)


async def _find(country: str, offset: int, sizes=(None, None)) -> tuple[list[dict], int]:
    """(the next companies of a country, how many entries were read): France
    from its register, websites found and proven; Wikidata's and the map's
    together where the map alone holds too few; the map's elsewhere."""
    if country == "FR":
        return await french_register.find_companies(FR_PAGE, offset, sizes)
    if country == "NO":
        return await norway_register.find_companies(NO_PAGE, offset, sizes)
    if country in wikidata_companies.COUNTRIES:
        rows = await wikidata_companies.find_companies(country, OSM_PAGE, offset)
    else:
        rows = await osm_offices.find_offices(country, OSM_PAGE, offset)
    return rows, len(rows)


async def _describe(client, rows: list[dict]) -> list[dict]:
    """Each office with its homepage read: what it does, and the languages its
    site is in. An office whose site does not answer is left out - a map entry
    can outlive the company - and comes back when the walk passes it again.
    A homepage read already (France's, while proving the site) is not fetched
    again, and what proved the site is kept."""
    gate = asyncio.Semaphore(6)

    async def one(row: dict):
        if row.get("home"):
            page = (row["home"], row["website"])
        else:
            async with gate:
                page = await register.fetch_page(client, row["website"])
        if not page:
            return None
        html, url = page
        parts = urlparse(url)
        return {**row, "website": f"{parts.scheme}://{parts.netloc}",
                "website_proof": row.get("website_proof") or "map",
                "purpose": osm_offices.describe(html, row.get("office"), row.get("purpose")),
                "site_languages": ",".join(company_language.site_languages(html)) or None}

    return [r for r in await asyncio.gather(*(one(r) for r in rows)) if r]


def next_auto_run(settings_row: dict) -> datetime | None:
    """When the next automatic run is due (UTC), or None: automatic runs are
    off, or there is nothing to search yet - Switzerland alone needs saved
    terms, a mapped country needs none."""
    every = AUTO.get(settings_row.get("company_auto") or "")
    countries = countries_of(settings_row)
    searchable = (any(c != "CH" for c in countries)
                  or bool(register.clean_terms(settings_row.get("company_terms") or ""))
                  or bool(remote_hiring.clean_country(settings_row.get("company_remote_country"))))
    if every is None or not searchable:
        return None
    try:
        last = datetime.fromisoformat(settings_row.get("company_last_run") or "")
    except ValueError:
        return datetime.now(timezone.utc)
    return (last if last.tzinfo else last.replace(tzinfo=timezone.utc)) + every


async def run_if_due() -> bool:
    """The half-hourly check. Starts a run when one is due and nothing else is
    using the scanning model - a job scan and a company run together would
    double the calls a free-tier key is allowed. Returns whether it ran."""
    from scheduler import jobs as sched

    row = await queries.get_app_settings()
    due = next_auto_run(row)
    if due is None or due > datetime.now(timezone.utc):
        return False
    if _state.get("running") or sched.is_scanning():
        return False                        # the next check tries again
    await run(row["company_terms"], automatic=True)
    return True


def schedule(scheduler) -> None:
    """Register the half-hourly check. It reads the setting each time, so
    turning automatic runs on or off needs no rescheduling. The first check is
    two minutes after start: a laptop opened for ten minutes still gets its run."""
    if scheduler is None:
        return
    scheduler.add_job(run_if_due, trigger=IntervalTrigger(seconds=TICK.total_seconds()),
                      id=_JOB_ID, max_instances=1, coalesce=True, replace_existing=True,
                      next_run_time=datetime.now(timezone.utc) + timedelta(minutes=2))


async def _check(client, company: dict, site: dict | None, ai_kw: dict,
                 mine: set[str] = frozenset(), seen: dict | None = None) -> int:
    """Careers page, job board, openings and remote work of one company, given
    its proven site (or None). Returns how many jobs were stored.

    A job board the careers page links to or embeds - Greenhouse, Lever,
    Comeet and the rest - is read straight from the job system: every opening,
    with its own description and work arrangement, and no model call. Only a
    careers page without one goes to the model. `mine` are the user's
    languages: a careers page written in none of them is not sent to the
    model, and its language is saved, which is what hides the company.
    `seen` collects the careers page and job ads for the profile."""
    seen = {} if seen is None else seen
    if not site:
        await queries.save_company_check(company["uid"], None, None, None, None, None,
                                         version=CHECK_VERSION)
        return 0
    _set(sites=_state["sites"] + 1)
    # Nothing read from the homepage today keeps what was read before.
    site_langs = (",".join(company_language.site_languages(site["home"]))
                  or company.get("site_languages") or None)
    page = await careers.find_careers(client, site["home"], site["site"], register.fetch_page)
    board = careers.board_of(site["home"]) or (careers.board_of(page[0]) if page else None)
    if not board and page:
        board = await _board_behind(client, page)
    careers_text = strip_html(page[0]) if page else ""
    seen["careers"] = profile.page_text(page[0]) if page else ""
    if board:
        return await _check_board(client, company, site, site_langs, board, careers_text, mine, seen)
    if not page:
        await queries.save_company_check(company["uid"], site["site"], site["proof"], None, None, None,
                                         site_languages=site_langs, version=CHECK_VERSION)
        return 0
    html, url = page
    careers_lang = company_language.page_language(html)
    read = None
    if not mine or careers_lang is None or careers_lang in mine:
        await _model_turn()
        read = await ai.read_careers_page(careers_text, register.page_links(html, url),
                                          company["name"], **ai_kw)
    openings = list(read["openings"]) if read else []
    stored, kept = await _store_all(client, company, openings, url, html, mine)
    seen["ads"] = [o.get("description") or "" for o in openings[:3]]
    remote, note = careers.remote_policy(openings, careers_text)
    await queries.save_company_check(
        company["uid"], site["site"], site["proof"], url,
        None if read is None else kept,
        None if read is None else read["open_applications"],
        site_languages=site_langs, careers_language=careers_lang, remote=remote, remote_note=note,
        relocation=careers.offers_relocation([careers_text, *(o.get("description") or "" for o in openings)]),
        version=CHECK_VERSION)
    return stored


# A link on a careers page that leads on to the list of openings.
_OPENINGS = re.compile(r"opening|position|vacanc|open roles|all jobs|see jobs|view jobs|join", re.I)


async def _board_behind(client, page: tuple[str, str]):
    """A job board one click past the careers page - Rounds' careers page
    links to an "openings" page, and that one embeds the board. Two links
    tried at most."""
    html, url = page
    tried = 0
    for text, link in register.page_links(html, url):
        if link.rstrip("/") == url.rstrip("/") or not (_OPENINGS.search(text) or _OPENINGS.search(link)):
            continue
        sub = await register.fetch_page(client, link)
        tried += 1
        board = careers.board_of(sub[0]) if sub else None
        if board or tried >= 2:
            return board
    return None


async def _check_board(client, company: dict, site: dict, site_langs: str | None, board,
                       careers_text: str, mine: set[str], seen: dict | None = None) -> int:
    """Openings from the company's job board. Whether it hires remotely is
    read off ALL of them; the remote ones are stored first, up to the limit.
    The language they are written in stands for the careers page's."""
    found = await careers.read_board(client, board, register.fetch_page)
    if seen is not None:
        seen["ads"] = [o.get("description") or "" for o in found[:3]]
    remote, note = careers.remote_policy(found, careers_text)
    chosen = careers.remote_first(found)[:careers.LIMIT]
    stored, kept = await _store_all(client, company, chosen, careers.board_url(board), "", mine)
    careers_lang = language.detect(" ".join(o.get("description") or "" for o in found[:20]))
    await queries.save_company_check(
        company["uid"], site["site"], site["proof"], careers.board_url(board), kept, None,
        site_languages=site_langs, careers_language=careers_lang, remote=remote, remote_note=note,
        relocation=careers.offers_relocation([careers_text, *(o.get("description") or "" for o in found)]),
        version=CHECK_VERSION)
    return stored


async def _store_all(client, company: dict, openings: list[dict], careers_url: str,
                     careers_html: str, mine: set[str]) -> tuple[int, int]:
    """(stored, kept): new jobs, and openings in the user's languages."""
    stored = kept = 0
    for opening in openings:
        added = await _store_opening(client, company, opening, careers_url, careers_html, mine)
        if added is None:
            _set(foreign=_state["foreign"] + 1)
            continue
        kept += 1
        stored += added
    _set(openings=_state["openings"] + kept)
    return stored, kept


async def _store_opening(client, company: dict, opening: dict, careers_url: str,
                         careers_html: str, mine: set[str] = frozenset()) -> int | None:
    """One opening as a job: 1 when stored, 0 when it was already there, None
    when it is left out - written in, or demanding, a language the user does not
    list. Its own page is the description when it has one; otherwise the careers
    page, which is where the title was read."""
    if opening.get("description") is not None:      # read already, e.g. from Comeet
        description = opening["description"][:8000]
    else:
        page = await register.fetch_page(client, opening["url"]) if opening["url"] else None
        description = strip_html(page[0] if page else careers_html)[:8000]
    opening["description"] = description            # for the remote and relocation reading
    if language.blocker(description, set(mine)):
        return None
    listing = JobListing(
        source="company_site",
        external_id=opening["url"] or f"{company['uid']}:{opening['title']}",
        title=opening["title"],
        company=company["name"],
        location=opening.get("location") or _where(company),
        description=description,
        url=opening["url"] or careers_url,
        # When the board says it was posted: an advert months old is a company
        # that hired, not one that is hiring.
        posted_at=opening.get("posted_at"),
    )
    return 1 if await queries.insert_job(listing, fetched_via="company_site") else 0


async def _profile(client, company: dict, site: dict | None, seen: dict, ai_kw: dict,
                   mine: set[str], wd: dict | None, official: dict | None = None) -> None:
    """Headcount, founding year, funding and business, read by the model off
    the homepage, an about page or two, the careers page and up to three job
    ads - kept only where the text bears it out - with Wikidata's facts where
    the pages are silent, and a register's (`official`) over everything. A
    company hidden for its language costs no call."""
    if not site:
        if wd or official:
            await queries.save_company_profile(company["uid"], profile.merged({}, wd, official))
        return
    fresh = await queries.get_company(company["uid"]) or company
    read = text = None
    if not mine or company_language.works_in(fresh, mine):
        sections = [("HOMEPAGE", profile.page_text(site["home"]))]
        for url in profile.about_links(site["home"], site["site"]):
            page = await register.fetch_page(client, url)
            if page:
                sections.append(("ABOUT PAGE", profile.page_text(page[0])))
        sections.append(("CAREERS PAGE", seen.get("careers") or ""))
        sections += [("JOB AD", ad) for ad in seen.get("ads", [])[:3]]
        text = profile.assemble(sections)
        if text:
            await _model_turn()
            read = await ai.read_profile(text, company["name"], **ai_kw)
    facts = profile.merged(profile.from_reading(read, text or ""), wd, official)
    await queries.save_company_profile(company["uid"], facts)
    if text and read is None:
        # The call failed - a connection error, a busy service. What is known
        # stays; the check is due again, or the profile would wait for the
        # next version of the check (measured: 2 of the first 19 on the day).
        await queries.check_again(company["uid"])


async def approach(uid: str) -> int | None:
    """The company as a "Speculative application" in the Jobs list, so the cover
    letter, the people finder and the pipeline all work for it. Returns the job
    id; the same one on a second click."""
    company = await queries.get_company(uid)
    if company is None:
        return None
    if company.get("job_id") and await queries.get_job(company["job_id"]):
        return company["job_id"]
    swiss = (company.get("country") or "CH") == "CH"
    form = f" ({company['legal_form']})" if company.get("legal_form") else ""
    lines = [f"{company['name']}{form}, {_where(company)}.",
             "No open position is posted: this is an unsolicited application.",
             ("Registered purpose: " if swiss else "What they do, from their website: ")
             + (company.get("purpose") or "")]
    if company.get("website"):
        lines.append(f"Website: {company['website']}")
    if company.get("careers_url"):
        lines.append(f"Careers page: {company['careers_url']}")
    listing = JobListing(
        source="direct_approach", external_id=uid, title="Speculative application",
        company=company["name"], location=_where(company),
        description="\n\n".join(lines), url=company.get("website") or link(uid))
    job_id = await queries.insert_job(listing, fetched_via="company_register")
    if job_id is None:                       # stored before, e.g. under an older link
        return None
    await queries.save_quick_score(job_id, int(company.get("fit") or 0),
                                   f"Direct approach: {company.get('fit_reason') or ''}".strip(), [])
    await queries.set_company_status(uid, "approached", job_id)
    return job_id


# --------------------------------------------------------------------------- #
# A company added by hand                                                      #
# --------------------------------------------------------------------------- #
# Rounds - 110 people in Tel Aviv, hiring remotely across Europe through
# Comeet - is in no register, on no map and not on Wikidata: no run could ever
# find it. The user can name it by its website instead.

_SITE_NAME = re.compile(r'<meta[^>]+property="og:site_name"[^>]+content="([^"]{2,80})"', re.I)


def name_from_page(html: str | None, host: str) -> str:
    """The company's name as its homepage gives it: og:site_name, else the
    page title up to its first separator, else the host."""
    m = _SITE_NAME.search(html or "")
    if m:
        return " ".join(strip_html(m.group(1)).split())
    title = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    first = re.split(r"\s+[|\-\u2013\u2014\u00b7]\s+|\s*[|\u00b7]\s*|:\s+",
                     strip_html(title.group(1)))[0] if title else ""
    first = " ".join(first.split())
    return first[:80] if len(first) >= 2 else host


async def add_by_website(raw_url: str, country: str, fetch=None) -> tuple[str | None, str]:
    """(uid, outcome) for a website the user typed: "added", "known" - it was
    in the list already, now marked as theirs - or "failed" when the address
    is not a website or does not answer. Nothing is checked here: the caller
    starts `check_added` in the background."""
    fetch = fetch or register.fetch_page
    site = osm_offices.normalise_url(raw_url)
    host = wikidata_companies.host_of(site)
    if not site or not host:
        return None, "failed"
    known = await queries.company_with_host(host)
    if known:
        await queries.mark_company_added(known["uid"])
        return known["uid"], "known"
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True,
                                 headers={"User-Agent": "Mozilla/5.0 (JobFinder company check)"}) as client:
        page = await fetch(client, site)
    if not page:
        return None, "failed"
    html, url = page
    parts = urlparse(url)
    landed = wikidata_companies.host_of(url) or host
    if landed != host:                      # rounds.co -> rounds.com: listed under where it landed?
        known = await queries.company_with_host(landed)
        if known:
            await queries.mark_company_added(known["uid"])
            return known["uid"], "known"
    uid = f"web-{landed}"
    await queries.add_companies([{
        "uid": uid, "name": name_from_page(html, landed),
        "country": country if country in COUNTRY_NAMES else "",
        "website": f"{parts.scheme}://{parts.netloc}", "website_proof": "added by you",
        "purpose": osm_offices.describe(html),
        "site_languages": ",".join(company_language.site_languages(html)) or None,
        "added": 1}])
    await queries.mark_company_added(uid)
    return uid, "added"


async def check_added(uid: str) -> None:
    """Rank and check one company the user added, now, whatever its fit - they
    chose it. While a run is going it waits for that run instead: the user's
    companies come first in every run's list."""
    if _state.get("running"):
        return
    _state.clear()
    _set(running=True, stage="Checking the company you added", found=0, new=0, ranked=0,
         checked=0, sites=0, openings=0, foreign=0, error=None, automatic=False,
         started_at=datetime.now(timezone.utc).isoformat())
    try:
        company = await queries.get_company(uid)
        ready = await _prepare(await queries.get_app_settings()) if company else None
        if ready:
            cv_text, ai_kw, mine = ready
            if company.get("fit") is None:
                await _rank([company], cv_text, ai_kw)
            await _check_many([await queries.get_company(uid)], ai_kw, mine)
    except Exception as exc:  # noqa: BLE001 - shown on the page; the next run retries
        logger.exception("Checking an added company failed: %s", exc)
        _set(error=str(exc)[:300])
    finally:
        _set(running=False, stage="Done", finished_at=datetime.now(timezone.utc).isoformat())
