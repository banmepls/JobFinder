"""The company search: Swiss companies from the commercial register, their own
websites, and what the user decides about them. No network.

What is guarded is what can hide or destroy something. A re-run must not undo
a decision the user made about a company; a website must not be credited to the
wrong company; a failed ranking must not bury a company at zero; and a search
term must reach the register query as words and nothing else.
"""

from __future__ import annotations

import httpx
import pytest

from matcher import companies as ai
from scheduler import companies as cs
from scrapers import company_language as cl
from scrapers import company_profile as prof
from scrapers import osm_offices as osm
from scrapers import swiss_register as reg
from scrapers import wikidata_companies as wdc


@pytest.fixture(autouse=True)
def _no_profile_calls(monkeypatch):
    """A run reads each company's profile from the model and Wikidata; no test
    may reach either. A test about profiles sets its own. {} is a reading that
    found nothing; None would be a failed call, which makes the check due again."""
    async def no_read(*a, **kw):
        return {}

    async def no_facts(companies):
        return {}

    monkeypatch.setattr(ai, "read_profile", no_read)
    monkeypatch.setattr(wdc, "facts", no_facts)

_ACME = {"uid": "CHE111222333", "name": "Acme Robotics AG", "legal_form": "AG",
         "town": "Zug", "canton": "ZG", "purpose": "Entwicklung von Software."}


# --------------------------------------------------------------------------- #
# The register query                                                           #
# --------------------------------------------------------------------------- #

def test_a_search_term_reaches_the_register_as_words_only():
    """Terms come from a model and a form, and go into a SPARQL string used as a
    regex. A quote or a bracket must never reach the query."""
    got = reg.clean_terms(['Künstliche Intelligenz', 'ki" } } INSERT DATA {', 'soft\\ware',
                           'fintech', 'fintech', 'ab', 'x' * 60, 'prozess-automatisierung'])

    assert got == ['künstliche intelligenz', 'fintech', 'prozess-automatisierung']
    query = reg.company_query(['fintech', 'ki" } }'], 10, 0)
    assert 'FILTER(REGEX(?purpose, "fintech", "i"))' in query


def test_the_register_query_leaves_out_companies_being_wound_up():
    """They stay in the register as "... in Liquidation" and hire no one."""
    query = reg.company_query(["software"], 10, 0)

    assert 'FILTER(!REGEX(?name, "liquidation|liquidazione", "i"))' in query
    assert "legalforms/0106" in query and "legalforms/0107" in query     # AG/SA, GmbH/Sàrl


# --------------------------------------------------------------------------- #
# Websites                                                                     #
# --------------------------------------------------------------------------- #

class _Page:
    status_code = 200
    headers = {"content-type": "text/html; charset=utf-8"}

    def __init__(self, url: str, text: str):
        self.url, self.text = url, text


class _Web:
    """Stands in for httpx: the pages that exist, and nothing else."""

    def __init__(self, pages: dict[str, str]):
        self.pages = pages

    async def get(self, url):
        if url not in self.pages:
            raise httpx.ConnectError("no such site")
        return _Page(url, self.pages[url])


async def test_a_website_counts_only_when_it_proves_it_is_theirs():
    """A guessed domain that merely answers could be any Acme. Measured: half of
    the companies have no findable site - and none is better than a wrong one."""
    stranger = _Web({"https://acmerobotics.ch": "<h1>Acme Robotics - toys and games</h1>"})
    assert await reg.find_website(stranger, "Acme Robotics AG", "CHE111222333") is None

    theirs = _Web({"https://acmerobotics.ch": "<h1>Acme Robotics</h1>",
                   "https://acmerobotics.ch/impressum": "Acme Robotics AG · CHE-111.222.333"})
    found = await reg.find_website(theirs, "Acme Robotics AG", "CHE111222333")
    assert (found["site"], found["proof"]) == ("https://acmerobotics.ch", "UID")


async def test_a_namesake_abroad_is_not_taken_for_the_swiss_company():
    """Legal names are unique only inside Switzerland: a German "Acme Robotics
    AG" can sit on acmerobotics.com. Its name alone proves nothing there."""
    german = _Web({"https://acmerobotics.com": "Acme Robotics AG, Hauptstraße 1, Stuttgart"})
    assert await reg.find_website(german, "Acme Robotics AG", "CHE111222333", "Zug") is None

    swiss = _Web({"https://acmerobotics.com": "Acme Robotics AG, Baarerstrasse 2, Zug"})
    found = await reg.find_website(swiss, "Acme Robotics AG", "CHE111222333", "Zug")
    assert found["proof"] == "name"


# --------------------------------------------------------------------------- #
# What the user decided                                                        #
# --------------------------------------------------------------------------- #

async def test_a_rerun_never_undoes_what_the_user_decided(db):
    await db.add_companies([_ACME])
    await db.save_company_fit(_ACME["uid"], 85, "Builds software")
    await db.set_company_status(_ACME["uid"], "dismissed")

    assert await db.add_companies([{**_ACME, "purpose": "Something else"}]) == 0

    company = await db.get_company(_ACME["uid"])
    assert (company["status"], company["fit"], company["purpose"]) == (
        "dismissed", 85, "Entwicklung von Software.")
    assert await db.list_companies() == [], "a dismissed company came back"


async def _ready(db, monkeypatch, rows):
    """A CV, a scanning key, a register that answers with `rows`, no waiting."""
    await db.save_profile(resume_text="CTO | Northwind Traders | 2024 – Present", instructions="",
                          case_bank="")
    await db.save_ai_provider("openai", "sk-test")

    async def register(terms, limit, offset):
        return rows

    monkeypatch.setattr(reg, "find_companies", register)
    monkeypatch.setattr(cs, "_PACE", 0)


async def test_a_failed_ranking_leaves_companies_unranked_not_zero(db, monkeypatch):
    """A zero nobody decided on buries the company; unranked, the next run asks again."""
    await _ready(db, monkeypatch, [_ACME])

    async def failing(*a, **kw):
        raise RuntimeError("429 rate limit")

    monkeypatch.setattr(ai, "rank_companies", failing)
    await cs.run("software")

    assert (await db.get_company(_ACME["uid"]))["fit"] is None
    assert [c["uid"] for c in await db.unranked_companies()] == [_ACME["uid"]]


async def test_openings_on_a_careers_page_become_scored_jobs(db, monkeypatch):
    """The hidden market in one company: a careers page no job board lists."""
    await _ready(db, monkeypatch, [_ACME])

    async def rank(batch, cv_text, **kw):
        return {c["uid"]: (90, "Builds what the CV shows") for c in batch}

    async def website(client, name, uid, town=None):
        return {"site": "https://acmerobotics.ch", "proof": "UID",
                "home": '<a href="/karriere">Karriere</a>'}

    async def page(client, url):
        return ("<h1>Offene Stellen</h1>", url)

    order = []

    async def read(text, links, company, **kw):
        order.append("read")
        return {"openings": [{"title": "Platform Engineer", "url": ""},
                             {"title": "Head of Automation", "url": ""}],
                "open_applications": True}

    async def turn():
        order.append("turn")

    monkeypatch.setattr(cs, "_model_turn", turn)
    scored = []

    async def process_new_jobs(force=False):
        scored.append(force)

    from scheduler import jobs as sched
    monkeypatch.setattr(ai, "rank_companies", rank)
    monkeypatch.setattr(reg, "find_website", website)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(ai, "read_careers_page", read)
    monkeypatch.setattr(sched, "process_new_jobs", process_new_jobs)

    await cs.run("software")

    jobs = await db.get_new_jobs()
    assert sorted(j["title"] for j in jobs) == ["Head of Automation", "Platform Engineer"]
    assert {(j["source"], j["company"], j["location"]) for j in jobs} == {
        ("company_site", "Acme Robotics AG", "Zug, Switzerland")}
    assert scored == [True], "the openings were stored but never scored"
    assert order[:2] == ["turn", "read"], "the careers page went to the model without waiting its turn"
    company = await db.get_company(_ACME["uid"])
    assert (company["careers_url"], company["openings"], company["open_applications"]) == (
        "https://acmerobotics.ch/karriere", 2, 1)


async def test_approaching_a_company_makes_one_speculative_application(db):
    """So the letter, the people finder and the pipeline all work for a company
    that posts nothing - and a second click does not make a second one."""
    from fastapi.testclient import TestClient

    import main

    await db.add_companies([_ACME])
    await db.save_company_fit(_ACME["uid"], 82, "Builds what the CV shows")
    with TestClient(main.app) as client:
        first = client.post(f"/companies/{_ACME['uid']}/approach", follow_redirects=False)
        second = client.post(f"/companies/{_ACME['uid']}/approach", follow_redirects=False)

    assert first.headers["location"] == second.headers["location"]
    job = await db.get_job(int(first.headers["location"].rsplit("/", 1)[-1]))
    assert (job["title"], job["company"], job["score"], job["source"]) == (
        "Speculative application", "Acme Robotics AG", 82, "direct_approach")
    assert (await db.get_company(_ACME["uid"]))["status"] == "approached"


# --------------------------------------------------------------------------- #
# Languages: only companies that work in one of the user's                     #
# --------------------------------------------------------------------------- #
#
# What is guarded is what the filter hides. A company must not be hidden for a
# language nobody knows, nor shown on the strength of an English homepage when
# its careers page hires in German - and the user's languages must come from
# the CV's languages section, not from every language the CV happens to name.

_GENEVA = {**_ACME, "uid": "CHE444555666", "name": "Léman Logiciels SA", "town": "Genève",
           "canton": "GE",
           "purpose": "La société a pour but le développement et la vente de logiciels pour des entreprises."}
_ZURICH = {**_ACME, "uid": "CHE777888999", "name": "Limmat Software AG", "town": "Zürich",
           "canton": "ZH", "purpose": "Die Gesellschaft bezweckt die Entwicklung von Software und die Beratung."}

_EN = ("We are a small team in Zug and we are hiring. Join us if you want to work with people who care "
       "about their craft. You will build the products our customers use every day, and your ideas "
       "will shape what we do next. We offer flexible hours, a modern office, and a team that is "
       "happy to help you grow. Apply now with your CV and a few lines about you.")
_DE = ("Wir suchen eine engagierte Persönlichkeit für unser Team in Zürich. Du bist verantwortlich für "
       "die Entwicklung und den Betrieb unserer Plattform und arbeitest eng mit dem Produktteam "
       "zusammen. Wir bieten dir ein spannendes Umfeld, flexible Arbeitszeiten sowie eine "
       "moderne Infrastruktur. Sehr gute Deutschkenntnisse sind für diese Stelle von Vorteil, "
       "und wir freuen uns auf deine Bewerbung mit Lebenslauf.")


def test_a_company_is_listed_only_when_it_works_in_your_languages():
    me = {"en", "fr"}

    assert cl.works_in(_GENEVA, me), "a French-speaking company was hidden"
    assert not cl.works_in(_ZURICH, me), "a company seen only in German was listed"

    english_site = {**_ZURICH, "site_languages": "de,en"}
    assert cl.works_in(english_site, me), "a site offered in English did not count"
    assert not cl.works_in({**english_site, "careers_language": "de"}, me), (
        "an English homepage outweighed a careers page that hires in German")

    assert cl.works_in(_ZURICH, set()), "with no languages of the user's, a company was hidden"
    assert cl.works_in({**_ZURICH, "canton": None, "purpose": "Software"}, me), (
        "a company whose language nobody knows was hidden")


def test_the_register_language_is_read_from_the_purpose_before_the_canton():
    """Bern registers in German and French: its canton alone would say German."""
    assert cl.region_languages({**_GENEVA, "canton": "BE"}) == ["fr"]
    assert cl.region_languages({**_ZURICH, "canton": "GE"}) == ["de"]
    # Too short to read: the canton's language.
    assert cl.region_languages({**_ACME, "purpose": "Software", "canton": "TI"}) == ["it"]


def test_your_languages_come_from_the_cvs_languages_section_only():
    """Not "the German market" in a job line, not a beginner's "German (A2)",
    and not the interests section that follows."""
    from matcher import language

    cv = ("EXPERIENCE\n- Sold software across the German market.\n\n"
          "LANGUAGES\n- Portuguese (Native) | English (C1, Advanced) | French (B2) | German (A2)\n\n"
          "INTERESTS\nItalian cooking\n")

    assert language.cv_languages(cv) == {"pt", "en", "fr"}
    assert language.cv_languages("Languages: English (C1), German (A2), French: fluent") == {"en", "fr"}


async def test_a_careers_page_or_advert_in_a_language_you_lack_adds_nothing(db, monkeypatch):
    """A careers page written in German is not read at all - the model call
    would only find adverts the user cannot answer - and from an English page,
    a German advert is left out."""
    await _ready(db, monkeypatch, [_GENEVA, _ZURICH])
    await db.save_company_languages(["en", "fr"])
    homes = {_GENEVA["uid"]: "https://leman.ch", _ZURICH["uid"]: "https://limmat.ch"}
    pages = {"https://leman.ch/careers": _EN, "https://leman.ch/jobs/1": _EN,
             "https://leman.ch/jobs/2": _DE, "https://limmat.ch/careers": _DE}
    read_for = []

    async def rank(batch, cv_text, **kw):
        return {c["uid"]: (90, "Builds what the CV shows") for c in batch}

    async def website(client, name, uid, town=None):
        return {"site": homes[uid], "proof": "UID", "home": '<a href="/careers">Careers</a>'}

    async def page(client, url):
        return (pages[url], url) if url in pages else None

    async def read(text, links, company, **kw):
        read_for.append(company)
        return {"openings": [{"title": "Platform Engineer", "url": "https://leman.ch/jobs/1"},
                             {"title": "Plattform-Ingenieur", "url": "https://leman.ch/jobs/2"}],
                "open_applications": False}

    async def process_new_jobs(force=False):
        return None

    from scheduler import jobs as sched
    monkeypatch.setattr(ai, "rank_companies", rank)
    monkeypatch.setattr(reg, "find_website", website)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(ai, "read_careers_page", read)
    monkeypatch.setattr(sched, "process_new_jobs", process_new_jobs)

    await cs.run("software")

    assert read_for == [_GENEVA["name"]], "a careers page in German was sent to the model"
    assert [j["title"] for j in await db.get_new_jobs()] == ["Platform Engineer"]
    assert cs.status()["foreign"] == 1
    zurich = await db.get_company(_ZURICH["uid"])
    assert (zurich["careers_language"], zurich["openings"]) == ("de", None)
    assert (await db.get_company(_GENEVA["uid"]))["openings"] == 1


async def test_the_page_hides_companies_in_other_languages_and_one_click_shows_them(db):
    from fastapi.testclient import TestClient

    import main

    await db.add_companies([_GENEVA, _ZURICH])
    with TestClient(main.app) as client:
        before = client.get("/companies").text
        client.post("/companies/languages", data={"languages": ["en", "fr", "xx"]})
        mine = client.get("/companies").text
        everything = client.get("/companies?show=all").text

    assert _ZURICH["name"] in before, "with no CV languages, a company was hidden"
    assert (await db.get_app_settings())["company_languages"] == "en,fr"
    assert _GENEVA["name"] in mine and _ZURICH["name"] not in mine
    assert 'data-hidden="1"' in mine
    assert _ZURICH["name"] in everything, "a hidden company could not be shown"


# --------------------------------------------------------------------------- #
# Automatic runs                                                               #
# --------------------------------------------------------------------------- #
#
# What is guarded is what costs the user without their seeing it, or stops
# without their noticing: a run when they switched it off, a run every half
# hour instead of once a day, a run on top of a job scan (twice the calls a
# free-tier key allows), Settings quietly dropping the schedule, and a search
# that reached the end of the register list running empty from then on.

async def test_an_automatic_run_happens_only_when_on_due_and_nothing_else_runs(db, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from scheduler import jobs as sched

    await _ready(db, monkeypatch, [_ACME])

    async def rank(batch, cv_text, **kw):
        return {}

    monkeypatch.setattr(ai, "rank_companies", rank)
    await db.save_company_search("software", 0)

    assert await cs.run_if_due() is False, "ran while automatic runs were off"

    await db.save_company_auto("daily")
    monkeypatch.setattr(sched, "is_scanning", lambda: True)
    assert await cs.run_if_due() is False, "ran on top of a job scan"

    monkeypatch.setattr(sched, "is_scanning", lambda: False)
    assert await cs.run_if_due() is True
    assert await db.get_company(_ACME["uid"]) is not None
    assert await cs.run_if_due() is False, "ran again straight after a run"

    yesterday = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    await db.save_company_last_run(yesterday)
    assert await cs.run_if_due() is True, "a day later, the daily run did not come"


def test_saving_the_scan_schedule_keeps_the_automatic_company_run():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from scheduler.jobs import configure_scan_jobs

    scheduler = AsyncIOScheduler()
    cs.schedule(scheduler)
    configure_scan_jobs(scheduler, {"scan_times": "09:00", "scan_days": ""})
    configure_scan_jobs(scheduler, {"scan_times": "", "scan_days": ""})

    assert [j.id for j in scheduler.get_jobs()] == ["companies_auto"]


async def test_the_end_of_the_register_list_starts_again_from_the_top(db, monkeypatch):
    """Past the end, a run that found nothing would find nothing forever -
    while new companies keep being registered in between the known ones."""
    await _ready(db, monkeypatch, [])

    async def register(terms, limit, offset):
        return [] if offset else [_ACME]

    async def rank(batch, cv_text, **kw):
        return {}

    monkeypatch.setattr(reg, "find_companies", register)
    monkeypatch.setattr(ai, "rank_companies", rank)
    await db.save_company_search("software", 400)

    await cs.run("software")

    assert await db.get_company(_ACME["uid"]) is not None
    assert (await db.get_app_settings())["company_offset"] == 1


# --------------------------------------------------------------------------- #
# Austria and Benelux: offices from OpenStreetMap                              #
# --------------------------------------------------------------------------- #
#
# What is guarded: a map entry must reach the list as one company with a site
# that can be fetched, the ranking must read the company's own homepage (the
# map says nothing about what it does), a Belgian office must be judged by its
# own language area, an approach must work for a mapped company, and a homepage
# that is down on the day of the check must not wipe what was read before.

_NL_HOME = ("<html lang='nl'><head><title>Datawerk - AI voor de zorg</title>"
            "<meta name='description' content='Wij bouwen AI-producten voor ziekenhuizen.'>"
            "<script>window.dataLayer = window.dataLayer || [];</script></head>"
            "<body><a href='/en/'>English</a><p>Datawerk bouwt software.</p></body></html>")
_MAPPED = {"uid": "osm-n42", "name": "Datawerk B.V.", "country": "NL", "town": "Utrecht",
           "postcode": "3511 AB", "office": "it", "website": "https://datawerk.nl", "purpose": None}


def test_a_map_entry_becomes_one_company_with_a_site_that_can_be_fetched():
    elements = [
        {"type": "way", "id": 7, "tags": {"office": "it", "name": "Late Way", "website": "late.nl"}},
        {"type": "node", "id": 30, "tags": {"office": "it", "name": "Chain Utrecht",
                                            "website": "https://www.chain.nl/utrecht"}},
        {"type": "node", "id": 20, "tags": {"office": "it", "name": "Chain Amsterdam",
                                            "website": "https://chain.nl"}},
        {"type": "node", "id": 10, "tags": {"office": "it", "name": "  Datawerk  B.V.",
                                            "contact:website": "datawerk.nl;https://x.nl"}},
        {"type": "node", "id": 5, "tags": {"office": "it", "website": "https://noname.nl"}},
    ]

    rows = osm.offices(elements, "NL")

    assert [(r["uid"], r["name"], r["website"]) for r in rows] == [
        ("osm-n10", "Datawerk B.V.", "https://datawerk.nl"),
        ("osm-n20", "Chain Amsterdam", "https://chain.nl"),     # one company, not one per branch
        ("osm-w7", "Late Way", "https://late.nl"),
    ]
    assert osm.element_url("osm-w7") == "https://www.openstreetmap.org/way/7"


def test_a_belgian_office_is_judged_by_its_own_language_area():
    me = {"en", "fr"}
    assert cl.belgian_languages("1000") == ["fr", "nl"]           # Brussels is both
    assert cl.belgian_languages("4000") == ["fr"]                 # Liège
    assert cl.belgian_languages("4700") == ["de"]                 # Eupen
    assert cl.belgian_languages("2000") == ["nl"]                 # Antwerp

    antwerp = {"uid": "osm-n1", "country": "BE", "postcode": "2000"}
    assert not cl.works_in(antwerp, me), "a Dutch-speaking office was listed on its postcode alone"
    assert cl.works_in({**antwerp, "site_languages": "nl,en"}, me), "its English site did not count"
    assert cl.works_in({**antwerp, "postcode": "1050"}, me), "a Brussels office was hidden"
    assert cl.region_languages({"country": "AT"}) == ["de"]
    assert cl.region_languages({"country": "LU"}) == ["fr", "de"]


async def test_a_mapped_office_is_ranked_on_its_own_homepage(db, monkeypatch):
    await _ready(db, monkeypatch, [])
    await db.save_company_countries(["NL"])
    await db.save_company_offsets({"NL": 5})        # past the end: the walk starts again
    dead = {**_MAPPED, "uid": "osm-n43", "name": "Gone B.V.", "website": "https://gone.nl"}
    ranked_on = {}

    async def offices(country, limit, offset):
        return [_MAPPED, dead] if offset == 0 else []

    async def register(*a, **kw):
        raise AssertionError("the Swiss register was searched with Switzerland unticked")

    async def page(client, url):
        return (_NL_HOME, "https://datawerk.nl/nl/home") if "datawerk" in url else None

    async def rank(batch, cv_text, **kw):
        ranked_on.update({c["uid"]: c["purpose"] for c in batch})
        return {}

    monkeypatch.setattr(osm, "find_offices", offices)
    monkeypatch.setattr(reg, "find_companies", register)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(ai, "rank_companies", rank)

    await cs.run("")

    company = await db.get_company("osm-n42")
    assert (company["country"], company["website"], company["website_proof"]) == (
        "NL", "https://datawerk.nl", "map")
    assert "AI voor de zorg" in ranked_on["osm-n42"], "the ranking did not read the homepage"
    assert "dataLayer" not in ranked_on["osm-n42"], "the homepage's script was read as its text"
    assert company["site_languages"].split(",")[:2] == ["nl", "en"]
    assert await db.get_company("osm-n43") is None, "an office whose site is gone was stored"
    assert (await db.get_app_settings())["company_offsets"] == '{"NL": 2}'


async def test_a_homepage_down_on_the_day_keeps_what_was_read_before(db, monkeypatch):
    await _ready(db, monkeypatch, [])
    await db.save_company_countries(["NL"])
    await db.add_companies([{**_MAPPED, "website_proof": "map", "site_languages": "en"}])
    await db.save_company_fit("osm-n42", 90, "Builds AI products")

    async def offices(country, limit, offset):
        return []

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(osm, "find_offices", offices)
    monkeypatch.setattr(reg, "fetch_page", nothing)

    await cs.run("")

    company = await db.get_company("osm-n42")
    assert company["checked_at"] is not None
    assert (company["website"], company["site_languages"]) == ("https://datawerk.nl", "en")


async def test_approaching_a_mapped_company_names_its_country_and_site(db):
    from fastapi.testclient import TestClient

    import main

    await db.add_companies([{**_MAPPED, "website_proof": "map",
                             "purpose": "IT company | AI products for hospitals"}])
    await db.save_company_fit("osm-n42", 88, "Builds AI products")
    with TestClient(main.app) as client:
        r = client.post("/companies/osm-n42/approach", follow_redirects=False)

    assert r.status_code == 303 and r.headers["location"].startswith("/jobs/"), (
        "a mapped company could not be approached")
    job = await db.get_job(int(r.headers["location"].rsplit("/", 1)[-1]))
    assert (job["location"], job["url"]) == ("Utrecht, Netherlands", "https://datawerk.nl")
    assert "from their website: IT company" in job["description"]


async def test_a_busy_map_service_is_asked_again_not_given_up_on(monkeypatch):
    """On 12 Nov 2026 three countries in a row got a 502 within a second; the
    same query answered a minute later. Giving up at once skips the country."""
    answers = [502, 429, 200]

    class _Busy:
        async def post(self, url, data=None):
            status = answers.pop(0)
            request = httpx.Request("POST", url)
            body = {"elements": [{"type": "node", "id": 1, "tags": {
                "office": "it", "name": "Datawerk B.V.", "website": "datawerk.nl"}}]}
            return httpx.Response(status, json=body if status == 200 else {}, request=request)

    monkeypatch.setattr(osm, "_ATTEMPTS", (0, 0, 0))

    rows = await osm.find_offices("NL", 10, 0, client=_Busy())

    assert [r["name"] for r in rows] == ["Datawerk B.V."]


# --------------------------------------------------------------------------- #
# Israel and Cyprus: Wikidata with the map, and Comeet boards                  #
# --------------------------------------------------------------------------- #
#
# What is guarded: a Wikidata entry must become one company with the site it
# names and what it says the company does; the map's office for the same site
# must not make it two; and a company whose openings sit on Comeet - loaded by
# a script, so the careers page shows nothing - must still have them read,
# each with its own description, still behind the language gate.

def _wd(qid, name, site, desc="", inds=""):
    b = {"c": {"value": f"http://www.wikidata.org/entity/{qid}"}, "name": {"value": name},
         "site": {"value": site}}
    if desc:
        b["desc"] = {"value": desc}
    if inds:
        b["inds"] = {"value": inds}
    return b


def test_a_wikidata_entry_becomes_one_company_tech_first():
    from scrapers import wikidata_companies as wd

    rows = wd.companies([
        _wd("Q5", "Hummus Ltd", "https://hummus.co.il", "Israeli food company", "food industry"),
        _wd("Q20", "Appwise", "https://appwise.io", "Israeli mobile app company"),
        _wd("Q20", "Appwise", "https://appwise.io/en"),                     # a second website
        _wd("Q10", "Cyberix", "cyberix.com", "", "computer security"),
    ], "IL")

    assert [(r["uid"], r["website"]) for r in rows] == [
        ("wd-Q10", "https://cyberix.com"), ("wd-Q20", "https://appwise.io"),
        ("wd-Q5", "https://hummus.co.il")]   # tech first, though its item is oldest
    assert rows[1]["purpose"] == "Israeli mobile app company"
    mapped = {**_MAPPED, "uid": "osm-n9", "country": "IL", "website": "https://www.appwise.io"}
    assert [r["uid"] for r in wd.merge([rows, [mapped]])] == ["wd-Q10", "wd-Q20", "wd-Q5"], (
        "the map's office for the same site made a second company")
    assert wd.item_url("wd-Q20") == "https://www.wikidata.org/wiki/Q20"
    assert cl.region_languages({"country": "IL"}) == ["he"]
    assert cl.region_languages({"country": "MT"}) == ["mt", "en"]   # Malta works in English too
    assert cl.region_languages({"country": "MC"}) == ["fr"]


_EMBED = ('<script>COMEET.init({&quot;token&quot;: &quot;X&quot;, &quot;company-uid&quot;: '
          '&quot;59.005&quot;, &quot;company-name&quot;: &quot;appwise&quot;});</script>')
_HOSTED = "https://www.comeet.com/jobs/appwise/59.005"


def _position_page(text):
    import json
    data = {"name": "x", "custom_fields": {"details": [{"name": "Description", "value": text}]}}
    return f"<script>window.POSITION_DATA = {json.dumps(data)};\n</script>"


def test_a_comeet_board_is_found_and_read_from_its_public_pages():
    import json

    from scrapers import comeet

    assert comeet.board_of(_EMBED) == ("appwise", "59.005")
    assert comeet.board_of(f'<a href="{_HOSTED}">Jobs</a>') == ("appwise", "59.005")
    assert comeet.board_of("<p>We are hiring</p>") is None

    listing = [{"name": "Technical Product Manager", "workplace_type": "Remote",
                "location": {"name": "Poland", "is_remote": True},
                "url_comeet_hosted_page": _HOSTED + "/tpm/99.D6D",
                "time_updated": "2026-11-10T08:00:00Z"}]
    page = f"<script>var COMPANY_POSITIONS_DATA = {json.dumps(listing)};</script>"
    assert comeet.positions(page) == [{"title": "Technical Product Manager",
                                       "url": _HOSTED + "/tpm/99.D6D", "location": "Poland, Remote",
                                       "posted_at": "2026-11-10T08:00:00Z"}]
    assert "Europe, Full-time, Remote" in comeet.position_text(_position_page("<p>[Europe, Full-time, Remote]</p>"))


async def test_openings_behind_a_comeet_embed_are_stored_without_a_model_call(db, monkeypatch):
    import json

    await _ready(db, monkeypatch, [])
    await db.save_company_countries(["IL"])
    await db.save_company_languages(["en"])
    israeli = {"uid": "wd-Q20", "name": "Appwise", "country": "IL", "town": "Tel Aviv",
               "postcode": None, "website": "https://appwise.io", "website_proof": "map",
               "purpose": "Israeli mobile app company", "site_languages": "en"}
    await db.add_companies([israeli])
    await db.save_company_fit("wd-Q20", 92, "Builds mobile products")
    listing = [{"name": "Technical Product Manager", "workplace_type": "Remote",
                "location": {"name": "Poland"}, "url_comeet_hosted_page": _HOSTED + "/tpm/1"},
               {"name": "Produktmanager", "workplace_type": "Remote",
                "location": {"name": "Germany"}, "url_comeet_hosted_page": _HOSTED + "/pm/2"}]
    pages = {
        "https://appwise.io": '<a href="/careers">Careers</a>',
        "https://appwise.io/careers": '<h1>Join us</h1><a href="./openings">View Openings</a>',
        "https://appwise.io/openings": _EMBED,
        _HOSTED: f"<script>var COMPANY_POSITIONS_DATA = {json.dumps(listing)};</script>",
        _HOSTED + "/tpm/1": _position_page("<p>" + _EN + "</p>"),
        _HOSTED + "/pm/2": _position_page("<p>" + _DE + "</p>"),
    }

    async def offices(country, limit, offset):
        return []

    async def page(client, url):
        return (pages[url], url) if url in pages else None

    async def read(*a, **kw):
        raise AssertionError("a Comeet board was sent to the model")

    from scheduler import jobs as sched

    async def process_new_jobs(force=False):
        return None

    from scrapers import wikidata_companies as wd
    monkeypatch.setattr(wd, "find_companies", offices)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(ai, "read_careers_page", read)
    monkeypatch.setattr(sched, "process_new_jobs", process_new_jobs)

    await cs.run("")

    jobs = await db.get_new_jobs()
    assert [(j["title"], j["location"]) for j in jobs] == [("Technical Product Manager", "Poland, Remote")]
    assert "craft" in jobs[0]["description"], "the opening's own description was not stored"
    assert cs.status()["foreign"] == 1, "the German advert was not left out"
    company = await db.get_company("wd-Q20")
    assert (company["careers_url"], company["openings"]) == (_HOSTED, 1)


def test_a_wikidata_company_can_be_approached():
    import main

    assert main._UID.fullmatch("wd-Q20") and not main._UID.fullmatch("wd-Q20x")
    assert cs.link("wd-Q20") == "https://www.wikidata.org/wiki/Q20"


# --------------------------------------------------------------------------- #
# Finding the website, the careers page, the job board - and remote work       #
# --------------------------------------------------------------------------- #
#
# What is guarded: a Swiss site proven by a UID written any way, or by the
# name a small firm actually uses next to its registered town - and still not
# by a namesake abroad; a careers page found where the homepage does not link
# it, but not a "page not found"; a job board read for what it holds; and a
# company called remote only on evidence, openings before words.

def test_a_swiss_site_is_proven_by_its_uid_written_any_way_or_its_name_and_town():
    uid = "CHE111222333"
    assert reg.proof_of("<p>UID: CHE111.222.333 MWST</p>", "Acme Robotics AG", uid) == "UID"
    assert reg.proof_of("<p>CHE 111 222 333</p>", "Acme Robotics AG", uid) == "UID"
    page = "<footer>Acme Robotics · Baarerstrasse 2 · 6300 Zug</footer>"
    assert reg.proof_of(page, "Acme Robotics AG", uid, swiss=False, town="Zug") == "name and town"
    assert reg.proof_of(page, "Acme Robotics AG", uid, swiss=False, town="Stuttgart") is None, (
        "the name without its town proved a site")
    assert reg.proof_of("<p>Acme Robotics</p>", "Acme Robotics AG", uid, swiss=True, town=None) is None
    assert reg.domain_candidates("Creative Choice Sagl")[0] == "creativechoice.ch"
    assert "zuercherdaten.ch" in reg.domain_candidates("Zürcher Daten GmbH")


async def test_a_swiss_site_is_proven_on_the_legal_page_its_homepage_links_to():
    web = _Web({"https://acmerobotics.ch": '<h1>Acme</h1><a href="/rechtliches">Rechtliches</a>',
                "https://acmerobotics.ch/rechtliches": "Acme Robotics AG, CHE-111.222.333"})
    found = await reg.find_website(web, "Acme Robotics AG", "CHE111222333", "Zug")
    assert (found["site"], found["proof"]) == ("https://acmerobotics.ch", "UID")


def test_a_job_board_is_recognised_on_a_page():
    from scrapers import careers

    assert careers.board_of('<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme">'
                            ) == ("greenhouse", "acme")
    assert careers.board_of('<a href="https://jobs.lever.co/acme-ag">Jobs</a>') == ("lever", "acme-ag")
    assert careers.board_of('<a href="https://apply.workable.com/j/05C4">Apply</a>') is None, (
        "a single Workable posting was taken for a board")
    assert careers.board_of('<a href="https://apply.workable.com/visium/">') == ("workable", "visium")
    assert careers.board_of('<a href="https://www.teamtailor.com">Powered by</a>') is None
    assert careers.board_of('<a href="https://consor-ag.jobs.personio.de/">') == ("personio", "consor-ag")


async def test_a_careers_page_is_found_where_the_homepage_does_not_link_it():
    from scrapers import careers

    async def fetch(client, url):
        pages = {"https://acme.ch/careers": ("<title>Page not found</title><p>Jobs News</p>", url),
                 "https://acme.ch/jobs": ("<nav>Jobs</nav><p>Home</p>", "https://acme.ch"),  # back home
                 "https://acme.ch/karriere": ("<h1>Karriere</h1><p>Offene Stellen</p>", url)}
        return pages.get(url)

    page = await careers.find_careers(None, '<a href="/about">About</a>', "https://acme.ch", fetch)
    assert page[1] == "https://acme.ch/karriere"


def test_remote_work_is_judged_from_the_openings_first_then_the_careers_page():
    from scrapers import careers

    remote = {"title": "Platform PM", "location": "Poland (Remote)", "description": ""}
    hybrid = {"title": "Engineer", "location": "Zug (Hybrid)", "description": ""}
    office = {"title": "Engineer", "location": "Zug", "description": "This role is on-site in Zug."}

    assert careers.remote_policy([hybrid, remote]) == ("remote", "1 remote opening")
    assert careers.remote_policy([office], "We are a remote-first company")[0] == "remote"
    assert careers.remote_policy([hybrid, office]) == ("hybrid", "1 hybrid opening")
    assert careers.remote_policy([office]) == ("on-site", "every opening is on-site")
    unsaid = {"title": "Engineer", "location": "Zug", "description": ""}
    assert careers.remote_policy([office, unsaid]) == (None, None), "one on-site opening made it on-site"
    assert careers.remote_policy([], "") == (None, None)
    assert careers.offers_relocation(["We offer a relocation package"])
    assert not careers.offers_relocation(["We build software"])


async def test_a_job_board_is_read_remote_openings_first_without_a_model_call(db, monkeypatch):
    from scrapers import ats, careers
    from scrapers.base import JobListing

    await _ready(db, monkeypatch, [])
    await db.save_company_countries(["NL"])
    await db.add_companies([{**_MAPPED, "website_proof": "map", "site_languages": "en"}])
    await db.save_company_fit("osm-n42", 90, "Builds AI products")
    # Checked before by an older version of the check: due again, site kept.
    await db.save_company_check("osm-n42", "https://datawerk.nl", "map", None, None, None, version=1)
    monkeypatch.setattr(careers, "LIMIT", 2)

    async def board(client, slug):
        assert slug == "datawerk"
        rows = [("Office Manager", "Utrecht"), ("Data Engineer", "Utrecht"),
                ("Product Manager", "Europe (Remote)")]
        return [JobListing(source="greenhouse", external_id=str(i), title=t, location=loc,
                           description=_EN, url=f"https://job-boards.greenhouse.io/datawerk/{i}",
                           posted_at=f"2026-11-1{i}T09:00:00Z")
                for i, (t, loc) in enumerate(rows)]

    async def offices(country, limit, offset):
        return []

    pages = {"https://datawerk.nl": '<a href="/werken-bij">Werken bij</a>',
             "https://datawerk.nl/werken-bij":
                 '<h1>Werken bij</h1><a href="https://job-boards.greenhouse.io/datawerk">Vacatures</a>'}

    async def page(client, url):
        return (pages[url], url) if url in pages else None

    async def read(*a, **kw):
        raise AssertionError("a job board was sent to the model")

    from scheduler import jobs as sched

    async def process_new_jobs(force=False):
        return None

    monkeypatch.setitem(ats._PARSERS, "greenhouse", board)
    monkeypatch.setattr(osm, "find_offices", offices)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(ai, "read_careers_page", read)
    monkeypatch.setattr(sched, "process_new_jobs", process_new_jobs)

    await cs.run("")

    jobs = await db.get_new_jobs()
    titles = sorted(j["title"] for j in jobs)
    assert titles == ["Office Manager", "Product Manager"], "the remote opening was not stored first"
    assert {j["posted_at"] for j in jobs} == {"2026-11-10T09:00:00Z", "2026-11-12T09:00:00Z"}, (
        "the board's posting dates were lost")
    company = await db.get_company("osm-n42")
    assert (company["remote"], company["remote_note"]) == ("remote", "1 remote opening")
    assert company["website"] == "https://datawerk.nl", "the re-check lost the website"
    assert company["careers_url"] == "https://job-boards.greenhouse.io/datawerk"
    assert await db.companies_to_check(cs.MIN_FIT, 10, cs.CHECK_VERSION) == [], (
        "a company checked by this version is due again")


async def test_the_page_can_show_only_companies_that_hire_remotely(db):
    from fastapi.testclient import TestClient

    import main

    await db.add_companies([_GENEVA, {**_GENEVA, "uid": "CHE999888777", "name": "Office Only SA"}])
    await db.save_company_check(_GENEVA["uid"], "https://leman.ch", "UID", None, 2, None,
                                remote="remote", remote_note="2 remote openings", version=2)
    with TestClient(main.app) as client:
        everyone = client.get("/companies").text
        remote = client.get("/companies?remote=1").text

    assert "Office Only SA" in everyone and 'data-remote="1"' in everyone
    assert _GENEVA["name"] in remote and "Office Only SA" not in remote


# --------------------------------------------------------------------------- #
# What kind of company, and would it hire you                                  #
# --------------------------------------------------------------------------- #
#
# What is guarded is what the profile could make up and what the filters hide.
# The model quotes; the code keeps a fact only when the quote is on the page,
# the number is in the quote, and profit is the company's own. A filter hides a
# company only on what is known about it, and a failed read wipes nothing.

def test_a_profile_fact_is_kept_only_when_its_sentence_is_on_the_page():
    text = prof.assemble([("HOMEPAGE", "Appwise builds subscription apps. A team of 110 people "
                                       "across Europe. Founded in 2015 in Tel Aviv.")])
    read = {"headcount": {"count": 110, "whole_group": False, "quote": "A team of 110 people across Europe"},
            "founded": {"year": 2015, "quote": "Founded in 2015 in Tel Aviv"},
            "business": {"kind": "apps", "quote": "Appwise builds subscription apps"},
            "funding": {"kind": "investors", "quote": "Backed by Sequoia since day one"}}
    got = prof.from_reading(read, text)
    assert (got["headcount"], got["founded"], got["business"]) == (110, 2015, "apps")
    assert got["funding"] is None, "a quote the page does not hold was kept"

    # A number that is not in its own quote; a kind that is not on the list.
    wrong = {"headcount": {"count": 250, "quote": "A team of 110 people across Europe"},
             "founded": {"year": 2016, "quote": "Founded in 2015 in Tel Aviv"},
             "business": {"kind": "crypto", "quote": "Appwise builds subscription apps"}}
    assert prof.from_reading(wrong, text) == dict.fromkeys(prof.FIELDS)
    assert prof.from_reading(None, text) == dict.fromkeys(prof.FIELDS)


def test_a_counter_drawn_by_script_is_read_at_the_number_it_counts_to():
    """Measured: a site read "0 People" - the number is filled in by script."""
    html = '<p>We are <span class="counter" data-target="120">0</span> people</p>'
    assert "We are 120 people" in " ".join(prof.page_text(html).split())


def test_profitable_counts_only_when_the_company_says_it_of_itself():
    """Measured: "profitable" was on 11 of 149 company sites, and all 11 meant
    the customer's profit."""
    customers = ["Reduce costs to become more profitable",
                 "Effiziente Abrechnungsmöglichkeiten machen Ihre Arbeit profitabel",
                 "We are on a mission to help recycle for SME business easy, traceable and profitable",
                 "Anstatt isolierter Codefragmente liefern wir profitable Lösungen",
                 "A funded account for traders who are already crazy profitable",
                 "We help our clients become profitable.",
                 "We make your business profitable, fast."]
    own = ["The company is founder led, profitable and growing.",
           "We have been profitable since 2012 and own all of our shares",
           "Profitable since 2009, we answer to no investors",
           "Wir sind profitabel und wachsen aus eigener Kraft"]
    assert [q for q in customers if prof.says_profitable(q)] == []
    assert [q for q in own if not prof.says_profitable(q)] == []

    page = "HighPots. " + customers[3] + "."
    assert prof.from_reading({"funding": {"kind": "profitable", "quote": customers[3]}},
                             page)["funding"] is None, "the customer's profit was taken for the company's"
    assert prof.from_reading({"funding": {"kind": "self-funded", "quote": "Unabhängig und eigenfinanziert"}},
                             "Dabu Flow. Unabhängig und eigenfinanziert.")["funding"] == "self-funded"
    assert prof.from_reading({"funding": {"kind": "self-funded", "quote": "Backed by leading investors"}},
                             "Backed by leading investors.")["funding"] is None


def test_wikidata_facts_fill_in_where_the_pages_say_nothing():
    query = wdc.facts_query(["Q42", "Q1} DELETE"], ["rounds.com", "evil.com> } DROP <x", "a b.com"])
    assert "wd:Q42" in query and "<https://www.rounds.com/>" in query
    assert "DELETE" not in query and "DROP" not in query and "a b.com" not in query

    entity = "http://www.wikidata.org/entity/"
    bindings = [
        {"c": {"value": entity + "Q42"}, "emp": {"value": "110"},
         "inception": {"value": "2015-01-01T00:00:00Z"}},
        {"c": {"value": entity + "Q42"}, "emp": {"value": "95"}},
        {"c": {"value": entity + "Q7"}, "site": {"value": "https://www.datawerk.nl/"},
         "exchange": {"value": entity + "Q13677"}, "profit": {"value": "-5"},
         "when": {"value": "2022-12-31T00:00:00Z"}},
        {"c": {"value": entity + "Q7"}, "site": {"value": "https://www.datawerk.nl/"},
         "profit": {"value": "12000000"}, "when": {"value": "2024-12-31T00:00:00Z"}},
    ]
    facts = wdc.parse_facts(bindings, {"Q42": "wd-Q42"}, {"datawerk.nl": "osm-n42"})
    assert (facts["wd-Q42"]["employees"], facts["wd-Q42"]["founded"]) == (110, 2015)
    assert (facts["osm-n42"]["listed"], facts["osm-n42"]["profit"], facts["osm-n42"]["profit_year"]) == (
        True, 12000000.0, 2024), "not the latest net profit"

    # Wikidata's own headcount over a group total off the site; recorded
    # profit over "investors" - but never over what the company says itself.
    site = {**dict.fromkeys(prof.FIELDS), "headcount": 3400, "headcount_group": 1,
            "funding": "investors", "funding_note": "Backed by investors"}
    got = prof.merged(site, {**facts["osm-n42"], "employees": 120})
    assert (got["headcount"], got["headcount_group"], got["headcount_note"]) == (120, 0, "Wikidata")
    assert got["funding"] == "profitable" and "2024" in got["funding_note"]
    assert prof.merged({**site, "funding": "self-funded"}, facts["osm-n42"])["funding"] == "self-funded"
    assert prof.merged({}, None) == dict.fromkeys(prof.FIELDS)


def test_the_filters_hide_a_company_only_on_what_is_known():
    f = prof.parse_filters({"size_min": "50", "size_max": "250", "min_age": "5",
                            "business": ["product", "apps"]})
    assert prof.passes({"name": "Not read yet"}, f, year=2026), "an unknown hid a company"
    assert prof.passes({"headcount": 110, "founded": 2015, "business": "apps"}, f, year=2026)
    assert not prof.passes({"headcount": 3400}, f, year=2026)
    assert not prof.passes({"headcount": 12}, f, year=2026)
    assert not prof.passes({"founded": 2024}, f, year=2026)
    assert not prof.passes({"business": "trading"}, f, year=2026)
    # Every kind ticked is no business filter: a kind added later is not lost.
    assert prof.parse_filters({"business": list(prof.BUSINESS)})["business"] is None

    # The two "only" choices ask for evidence, the way "hires remotely" does.
    strict = prof.parse_filters({"only_fitting": "1", "only_profitable": "1"})
    assert not prof.passes({"name": "Not read yet"}, strict)
    assert prof.passes({"fitting": 2, "funding": "self-funded"}, strict)
    assert not prof.passes({"fitting": 2, "funding": "investors"}, strict)

    ranked = sorted([{"name": "A", "fit": 95}, {"name": "B", "fit": 70, "fitting_best": 85},
                     {"name": "C", "fit": 90, "open_applications": 1}], key=prof.hire_order)
    assert [c["name"] for c in ranked] == ["B", "C", "A"]


async def test_a_run_reads_the_profile_and_a_failed_read_wipes_nothing(db, monkeypatch):
    await _ready(db, monkeypatch, [])
    await db.save_company_countries(["NL"])
    await db.add_companies([{**_MAPPED, "website_proof": "map", "site_languages": "en"}])
    await db.save_company_fit("osm-n42", 90, "Builds AI products")
    home = ('<html lang="en"><title>Datawerk</title><a href="/about-us">About us</a>'
            '<p>AI for hospitals, sold by subscription.</p></html>')
    about = '<p>We are a team of <b data-count="140">0</b> people. We are profitable and growing.</p>'
    pages = {"https://datawerk.nl": home, "https://datawerk.nl/about-us": about}

    async def page(client, url):
        return (pages[url], url) if url in pages else None

    sent = []

    async def read(text, company, **kw):
        sent.append(text)
        return {"headcount": {"count": 140, "whole_group": False, "quote": "We are a team of 140 people"},
                "funding": {"kind": "profitable", "quote": "We are profitable and growing"},
                "business": {"kind": "product", "quote": "AI for hospitals, sold by subscription"}}

    async def facts(companies):
        assert companies == [{"uid": "osm-n42", "website": "https://datawerk.nl"}]
        return {"osm-n42": {"employees": None, "founded": 2012, "listed": False,
                            "profit": None, "profit_year": None}}

    async def offices(country, limit, offset):
        return []

    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(osm, "find_offices", offices)
    monkeypatch.setattr(ai, "read_profile", read)
    monkeypatch.setattr(wdc, "facts", facts)

    await cs.run("")

    company = await db.get_company("osm-n42")
    assert "=== ABOUT PAGE ===" in sent[0], "the about page was not read"
    assert (company["headcount"], company["funding"], company["business"], company["founded"]) == (
        140, "profitable", "product", 2012)
    assert company["founded_note"] == "Wikidata"
    assert await db.companies_to_check(cs.MIN_FIT, 10, cs.CHECK_VERSION) == []

    async def failing(*a, **kw):
        return None

    monkeypatch.setattr(ai, "read_profile", failing)
    await cs._profile(None, company, {"site": "https://datawerk.nl", "proof": "map", "home": home},
                      {}, {}, set(), None)
    again = await db.get_company("osm-n42")
    assert (again["headcount"], again["funding"], again["business"], again["founded"]) == (
        140, "profitable", "product", 2012), "a failed read wiped the profile"
    assert [c["uid"] for c in await db.companies_to_check(cs.MIN_FIT, 10, cs.CHECK_VERSION)] == [
        "osm-n42"], "a failed read is never asked again"


async def test_your_own_companies_and_known_websites_are_checked_first(db):
    from datetime import datetime, timedelta, timezone

    no_site = {**_ACME, "uid": "CHE100000001", "name": "Best Fit AG"}
    yours = {"uid": "web-rounds.com", "name": "Rounds", "country": "IL",
             "website": "https://rounds.com", "added": 1}
    await db.add_companies([no_site, {**_MAPPED, "website": "https://datawerk.nl"}, yours])
    await db.save_company_fit(no_site["uid"], 95, "x")
    await db.save_company_fit("osm-n42", 70, "x")          # yours is not ranked at all

    due = await db.companies_to_check(cs.MIN_FIT, 10, cs.CHECK_VERSION)
    assert [c["uid"] for c in due] == ["web-rounds.com", "osm-n42", "CHE100000001"]
    for c in due:
        await db.save_company_check(c["uid"], c["website"], "map", None, None, None,
                                    version=cs.CHECK_VERSION)
    assert await db.companies_to_check(cs.MIN_FIT, 10, cs.CHECK_VERSION) == []
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    again = await db.companies_to_check(cs.MIN_FIT, 10, cs.CHECK_VERSION, recheck_before=tomorrow)
    assert [c["uid"] for c in again] == ["web-rounds.com"], "your company is not checked on every run"


async def test_a_company_you_add_by_its_website_joins_the_list_once(db):
    from fastapi.testclient import TestClient

    import main

    home = ('<html><head><title>Rounds: Turning Mobile Assets Into Businesses</title>'
            '<meta property="og:site_name" content="Rounds"></head><body>We buy and grow apps.</body></html>')

    async def fetch(client, url):
        assert url == "https://rounds.com"
        return (home, "https://rounds.com/")

    assert await cs.add_by_website("rounds.com", "IL", fetch=fetch) == ("web-rounds.com", "added")
    company = await db.get_company("web-rounds.com")
    assert (company["name"], company["country"], company["website"], company["added"]) == (
        "Rounds", "IL", "https://rounds.com", 1)
    assert cs.link("web-rounds.com") == "https://rounds.com"
    assert cs.name_from_page("<title>Rounds: Turning Mobile Assets</title>", "rounds.com") == "Rounds"

    # Typed again, or with www.: the same company, not a second one.
    assert await cs.add_by_website("https://www.rounds.com/careers", "IL", fetch=fetch) == (
        "web-rounds.com", "known")
    # One the search found already is marked as yours - and back if dismissed.
    await db.add_companies([{**_MAPPED, "website": "https://www.datawerk.nl"}])
    await db.set_company_status("osm-n42", "dismissed")
    assert await cs.add_by_website("datawerk.nl", "NL", fetch=fetch) == ("osm-n42", "known")
    company = await db.get_company("osm-n42")
    assert (company["added"], company["status"]) == (1, "found")
    assert await cs.add_by_website("javascript:alert(1)", "IL", fetch=fetch) == (None, "failed")
    assert await cs.add_by_website("https://my_site.example.com", "IL", fetch=fetch) == (None, "failed"), (
        "a host name that is not one became a company")
    assert len(await db.list_companies()) == 2

    with TestClient(main.app) as client:
        approached = client.post("/companies/web-rounds.com/approach", follow_redirects=False)
    assert approached.headers["location"].startswith("/jobs/"), "a company you added cannot be approached"


async def test_openings_that_fit_you_show_and_can_put_the_company_first(db):
    from fastapi.testclient import TestClient

    import main
    from scrapers.base import JobListing

    await db.add_companies([_GENEVA, _ZURICH])
    await db.save_company_fit(_GENEVA["uid"], 95, "x")
    await db.save_company_fit(_ZURICH["uid"], 70, "x")
    await db.save_company_check(_GENEVA["uid"], "https://leman.ch", "UID", None, None, None, version=3)
    await db.save_company_check(_ZURICH["uid"], "https://limmat.ch", "UID", "https://limmat.ch/jobs", 2,
                                None, version=3)
    for i, score in enumerate((90, 40)):
        job_id = await db.insert_job(JobListing(
            source="company_site", external_id=f"z{i}", title=f"Role {i}", company=_ZURICH["name"],
            description=_EN, url=f"https://limmat.ch/jobs/{i}", posted_at="2026-11-01T00:00:00Z"),
            fetched_via="company_site")
        await db.save_quick_score(job_id, score, "", [])

    with TestClient(main.app) as client:
        by_fit = client.get("/companies").text
        client.post("/companies/filters", data={"sort": "hire"})
        by_hire = client.get("/companies").text
        client.post("/companies/filters", data={"sort": "hire", "only_fitting": "1"})
        only = client.get("/companies").text
        client.post("/companies/filters", data={"clear": "1"})
        cleared = client.get("/companies").text

    assert 'data-fitting="1"' in by_fit, "the opening that fits was not shown"
    assert by_fit.index(_GENEVA["name"]) < by_fit.index(_ZURICH["name"])
    assert by_hire.index(_ZURICH["name"]) < by_hire.index(_GENEVA["name"]), (
        "the company with an opening that fits you did not come first")
    assert _ZURICH["name"] in only and _GENEVA["name"] not in only and 'data-filtered="1"' in only
    assert _GENEVA["name"] in cleared and "data-filtered" not in cleared


# --------------------------------------------------------------------------- #
# Companies hiring remotely where you live - Himalayas                         #
# --------------------------------------------------------------------------- #
#
# Rounds is in no register, on no map and not on Wikidata; it is on Himalayas,
# through its remote openings. What is guarded: a website is credited to a
# company only when its ad names it or its homepage carries its name; nothing
# typed reaches the query but a country; a company already listed does not come
# in twice; and the walk keeps its place when the service is busy.

async def test_a_parked_domain_is_not_taken_for_the_company_though_it_carries_the_name():
    """Measured: binance.dev answered from ww38.binance.dev, titled "binance.dev"."""
    from scrapers import remote_hiring as rh

    parked = {"https://binance.io": ("<title>binance.io</title>", "https://binance.io/"),
              "https://binance.ai": ("<title>Binance AI - this domain is for sale</title>", "https://binance.ai/"),
              "https://binance.dev": ("<title>Binance</title>", "https://ww38.binance.dev/")}

    async def fetch(client, url):
        return parked.get(url)

    assert await rh.find_site(None, {"slug": "binance", "name": "Binance", "texts": []}, fetch) is None
    assert not rh.parked("<title>Rounds: Turning Mobile Assets</title>", "https://rounds.com/")


def test_a_remote_employers_website_comes_from_its_ad_or_its_name_and_must_name_it():
    from scrapers import remote_hiring as rh

    texts = ["Questions? Write to hr@rounds.com. Apply on https://www.comeet.com/jobs/rounds/59.005"]
    got = rh.domain_candidates("rounds", texts)
    assert got[0] == ("rounds.com", "ad")
    assert not [d for d, _ in got if "comeet" in d], "a job system was taken for the company's site"
    assert ("rounds.io", "name") in got
    assert rh.domain_candidates("careers-rounds", ["https://careers.rounds.com/jobs"])[0] == ("rounds.com", "ad")

    assert rh.names_company("<title>Rounds: Turning Mobile Assets Into Businesses</title>", "Rounds")
    assert rh.names_company('<meta property="og:site_name" content="Fingerprint">', "Fingerprint Inc")
    assert not rh.names_company("<title>Alpaca Farm Supplies</title>", "Alpaca Markets"), "a namesake"
    assert not rh.names_company("<title>This domain is for sale</title>", "Rounds")

    assert rh.clean_country("Bosnia and Herzegovina") == "Bosnia and Herzegovina"
    assert rh.clean_country("Armenia&worldwide=true") == "" and rh.clean_country(None) == ""


async def test_companies_hiring_remotely_in_your_country_join_the_list(db, monkeypatch):
    from scrapers import remote_hiring as rh

    await db.create_search(name="Leadership", keywords="CTO\nVP of Engineering", location="Remote",
                           tpr_seconds=86400, experience="", job_types="", remote="", max_jobs=50)
    await db.add_companies([{**_MAPPED, "website": "https://www.datawerk.nl"}])    # listed already, by the map

    def ad(slug, name, title, text=""):
        return {"companySlug": slug, "companyName": name, "title": title, "description": text}

    full = [ad(f"filler{i}", f"Filler {i}", "CTO") for i in range(20)]   # a full page: there is a next one
    pages = {(None, 1): [ad("rounds", "Rounds", "Full Stack Developer", "Questions: hr@rounds.com"),
                         ad("datawerk", "Datawerk", "Data Engineer")],
             ("CTO", 1): full,
             ("CTO", 2): [ad("nowhere", "Nowhere Labs", "CTO")],
             (None, 2): [ad("rounds", "Rounds", "Mobile QA Automation Engineer")],
             (None, 3): None}                                  # busy: 429
    calls = []

    async def search(client, country, query=None, page=1):
        assert country == "Armenia"
        calls.append((query, page))
        return pages.get((query, page), [])

    sites = {"https://rounds.com": ("<title>Rounds: Turning Mobile Assets</title><p>We buy and grow apps.</p>",
                                    "https://rounds.com/"),
             "https://datawerk.com": ("<title>Datawerk</title>", "https://www.datawerk.nl/"),
             "https://nowhere.com": ("<title>This domain is for sale</title>", "https://nowhere.com/")}
    fetched = []

    async def page(client, url):
        fetched.append(url)
        return sites.get(url)

    monkeypatch.setattr(rh, "search", search)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(cs, "REMOTE_PACE", 0)

    await cs._remote("Armenia", 0)

    rounds = await db.get_company("web-rounds.com")
    assert rounds is not None, "Rounds was not found"
    assert (rounds["found_via"], rounds["website"], rounds["website_proof"]) == (
        "Himalayas", "https://rounds.com", "named in its job ad")
    assert "Full Stack Developer" in rounds["found_note"] and "Mobile QA" in rounds["found_note"]
    assert ("CTO", 1) in calls, "your saved search's job title was not searched"
    assert ("CTO", 2) in calls, "a title's second page was not read - where Rounds was"
    assert "https://nowhere.com" in fetched
    assert await db.get_company("web-nowhere.com") is None, "a parked domain was taken for the company"
    assert len(await db.list_companies()) == 2, "a company already listed came in twice"
    # No website found: tried again after a while, not never.
    assert await db.remote_seen(["nowhere", "rounds"], retry_after_days=0) == {"rounds"}
    assert (await db.get_app_settings())["company_remote_offset"] == 2, "the walk lost its place"

    # The next run goes on where the busy service stopped it, and looks for no
    # website it looked for before - found or not.
    calls.clear()
    fetched.clear()
    pages[(None, 3)] = []                                      # the end of the list
    await cs._remote("Armenia", 2)
    assert (None, 3) in calls and (None, 2) not in calls
    assert fetched == [], "a company looked at before was looked for again"
    assert (await db.get_app_settings())["company_remote_offset"] == 0, "the end did not start the walk over"

    # Your titles take turns: a run with room for one searches the next one
    # first the time after - and one cut short is searched first again.
    monkeypatch.setattr(cs, "REMOTE_TITLE_BUDGET", 2)
    calls.clear()
    await cs._remote("Armenia", 0)
    assert [q for q, _ in calls if q] == ["CTO", "CTO"]
    assert (await db.get_app_settings())["company_remote_title"] == 1, "the titles do not take turns"
    calls.clear()
    await cs._remote("Armenia", 0, 1)
    assert [q for q, _ in calls if q] == ["VP of Engineering", "CTO"]
    assert (await db.get_app_settings())["company_remote_title"] == 0, "a title cut short was skipped"


# --------------------------------------------------------------------------- #
# France from its register; Canada from Wikidata                               #
# --------------------------------------------------------------------------- #
#
# What is guarded: a website credited to a French company only on its SIREN or
# its name next to its town; accounts outweigh what a page says; a staff band
# hides a company only when it lies wholly outside the size asked for; and the
# walk through the register moves past entries without a website.

_FR = {"siren": "387495799", "nom_complet": "SCALIAN (SCALIAN)", "nom_raison_sociale": "SCALIAN",
       "sigle": None, "activite_principale": "62.01Z", "tranche_effectif_salarie": "22",
       "annee_tranche_effectif_salarie": "2024", "date_creation": "1992-05-04",
       "finances": {"2023": {"ca": 80000000, "resultat_net": 2000000},
                    "2024": {"ca": 84495737, "resultat_net": -3817639}},
       "siege": {"libelle_commune": "CHARBONNIERES-LES-BAINS", "code_postal": "69260"}}


def test_a_french_register_entry_brings_its_staff_band_age_and_latest_accounts():
    from scrapers import french_register as frr

    row = frr.company_of(_FR)
    assert (row["uid"], row["name"], row["town"], row["postcode"]) == (
        "FR387495799", "SCALIAN", "Charbonnieres-Les-Bains", "69260")
    p = row["profile"]
    assert (p["headcount"], p["headcount_max"], p["founded"]) == (100, 199, 1992)
    assert p["funding"] == "loss" and "2024" in p["funding_note"], "not the latest accounts"
    assert frr.bands_for(None, None) == ["21", "22", "31"]
    assert frr.bands_for(80, 150) == ["21", "22"]
    assert frr.register_url("FR387495799").endswith("/entreprise/387495799")


async def test_a_french_site_is_proven_by_its_siren_however_written_or_its_name_and_town():
    from scrapers import french_register as frr

    siren = "387495799"
    assert frr.siren_on("RCS Lyon 387 495 799", siren)
    assert frr.siren_on("SIRET : 387 495 799 00012", siren)
    assert frr.siren_on("N° TVA intracommunautaire FR 12 387495799", siren)
    assert not frr.siren_on("Tél. 04 38 74 95 79", siren)
    assert not frr.siren_on("RCS Paris 387 495 798", siren)
    assert not frr.siren_on("Capital social : 1 387 495 799 €", siren), "a longer number is not the SIREN"
    assert frr.siren_on("SIREN\u00a0: 387\u00a0495\u00a0799", siren)

    theirs = _Web({"https://scalian.fr": '<a href="/mentions-legales">Mentions légales</a><h1>Scalian</h1>',
                   "https://scalian.fr/mentions-legales": "Scalian SAS - RCS Lyon 387 495 799"})
    found = await frr.find_website(theirs, ["SCALIAN"], siren, "Charbonnieres-Les-Bains")
    assert (found["site"], found["proof"]) == ("https://scalian.fr", "SIREN")
    namesake = _Web({"https://scalian.fr": "<h1>Scalian</h1><p>Paris</p>"})
    assert await frr.find_website(namesake, ["SCALIAN"], siren, "Charbonnieres-Les-Bains") is None
    by_town = _Web({"https://scalian.fr": "<h1>Scalian</h1><p>69260 Charbonnières-les-Bains</p>"})
    assert (await frr.find_website(by_town, ["SCALIAN"], siren, "Charbonnieres-Les-Bains"))["proof"] == (
        "name and town")


def test_accounts_outweigh_a_page_and_a_staff_band_hides_only_when_wholly_outside_the_size():
    site = {**dict.fromkeys(prof.FIELDS), "headcount": 140, "funding": "profitable",
            "funding_note": "We are profitable and growing"}
    official = {"headcount": 100, "headcount_max": 199, "funding": "loss",
                "funding_note": "Accounts 2024: net loss €1.2M"}
    got = prof.merged(site, {"profit": 5e6, "profit_year": 2020}, official)
    assert (got["funding"], got["headcount"], got["headcount_max"]) == ("loss", 100, 199), (
        "words outweighed the accounts")

    between = prof.parse_filters({"size_min": "150", "size_max": "250"})
    assert prof.passes({"headcount": 100, "headcount_max": 199}, between), "an overlapping band was hidden"
    assert not prof.passes({"headcount": 20, "headcount_max": 49}, between)
    assert not prof.passes({"headcount": 250, "headcount_max": 499}, prof.parse_filters({"size_max": "200"}))
    assert not prof.passes({"funding": "loss"}, prof.parse_filters({"only_profitable": "1"}))


async def test_french_companies_join_with_their_accounts_and_the_walk_moves_past_those_without_a_site(
        db, monkeypatch):
    import json

    from fastapi.testclient import TestClient

    import main
    from scrapers import french_register as frr

    profile = frr.profile_of({**_FR, "finances": {"2024": {"ca": 84495737, "resultat_net": 3817639}}})
    row = {**frr.company_of(_FR), "profile": profile, "website": "https://scalian.fr", "website_proof": "SIREN",
           "home": "<html lang='fr'><title>Scalian - ingénierie logicielle</title></html>"}

    async def find(limit, offset, sizes=(None, None)):
        assert (limit, offset) == (cs.FR_PAGE, 0)
        return [row], 50                                   # 50 entries read, one with a proven site

    async def page(client, url):
        raise AssertionError(f"{url} was fetched again")

    monkeypatch.setattr(frr, "find_companies", find)
    monkeypatch.setattr(reg, "fetch_page", page)
    monkeypatch.setattr(cs, "_PACE", 0)
    cs._state.clear()
    cs._set(found=0, new=0)
    await cs._mapped(["FR"], await db.get_app_settings())

    company = await db.get_company("FR387495799")
    assert (company["website_proof"], company["headcount"], company["headcount_max"], company["funding"]) == (
        "SIREN", 100, 199, "profitable")
    assert "Programmation informatique" in company["purpose"]
    assert json.loads((await db.get_app_settings())["company_offsets"])["FR"] == 50, (
        "the walk did not move past the entries without a website")

    # A check later: the register's newer accounts outweigh the page.
    async def read(text, name, **kw):
        return {"funding": {"kind": "profitable", "quote": "Nous sommes rentables et en croissance"}}

    monkeypatch.setattr(ai, "read_profile", read)
    loss = {**profile, "funding": "loss", "funding_note": "Accounts 2025: net loss €2.0M"}
    await cs._profile(None, company, {"site": "https://scalian.fr", "proof": "SIREN",
                                      "home": "<p>Nous sommes rentables et en croissance.</p>"},
                      {}, {}, set(), None, loss)
    assert (await db.get_company("FR387495799"))["funding"] == "loss"

    with TestClient(main.app) as client:
        approached = client.post("/companies/FR387495799/approach", follow_redirects=False)
    assert approached.headers["location"].startswith("/jobs/"), "a French company cannot be approached"


def test_canada_is_asked_of_wikidata_the_fast_way_and_quebec_works_in_french():
    query = wdc.company_query("CA")
    assert 'hint:optimizer "None"' in query and "wd:Q16" in query and "P452" not in query
    assert "hint:optimizer" not in wdc.company_query("IL")
    assert cl.region_languages({"country": "CA", "postcode": "H2X 1Y4"}) == ["fr", "en"]
    assert cl.region_languages({"country": "CA", "postcode": "M5V 2T6"}) == ["en"]
    assert cl.region_languages({"country": "FR"}) == ["fr"]
    assert {"FR", "CA"} <= set(cs.COUNTRY_NAMES)


def test_a_swiss_site_is_also_looked_for_on_the_endings_tech_firms_use():
    """Measured: 9 of 100 Swiss sites .ch/.com missed were on .ai, .io, .swiss..."""
    got = reg.domain_candidates("Legartis Technology AG")
    assert got[0] == "legartistechnology.ch"
    assert "legartis.ai" in got and "legartistechnology.swiss" in got
    first_extra = min(i for i, d in enumerate(got) if not d.endswith((".ch", ".com")))
    assert all(d.endswith((".ch", ".com")) for d in got[:first_extra]) and first_extra >= 2, (
        ".ch and .com are no longer tried first")


async def test_companies_are_checked_side_by_side_and_model_calls_take_turns(db, monkeypatch):
    import asyncio

    monkeypatch.setattr(cs, "_PACE", 0.05)
    stamps = []

    async def call():
        await cs._model_turn()
        stamps.append(asyncio.get_running_loop().time())

    await asyncio.gather(*(call() for _ in range(4)))
    assert all(b - a >= 0.045 for a, b in zip(stamps, stamps[1:])), "model calls were not spaced"

    monkeypatch.setattr(cs, "_PACE", 0)
    monkeypatch.setattr(cs, "CHECK_PARALLEL", 3)
    live, peak, done = 0, 0, []

    async def check(client, company, site, ai_kw, mine, seen):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.01)
        live -= 1
        if company["uid"] == "osm-n2":
            raise RuntimeError("a site that breaks the reader")
        done.append(company["uid"])
        return 0

    async def no_profile(*a, **kw):
        return None

    async def page(client, url):
        return ("<p>Hello</p>", url)

    monkeypatch.setattr(cs, "_check", check)
    monkeypatch.setattr(cs, "_profile", no_profile)
    monkeypatch.setattr(reg, "fetch_page", page)
    companies = [{**_MAPPED, "uid": f"osm-n{i}", "website": f"https://c{i}.nl"} for i in range(8)]
    cs._state.clear()
    cs._set(checked=0, sites=0, openings=0, foreign=0)
    await cs._check_many(companies, {}, set())
    assert peak == 3, f"{peak} checks at once, not 3"
    assert len(done) == 7 and cs.status()["checked"] == 8, "one failing company stopped the rest"


# --------------------------------------------------------------------------- #
# Norway from its registers; Denmark, Sweden and Germany from Wikidata          #
# --------------------------------------------------------------------------- #

_NO = {"organisasjonsnummer": "987493348", "navn": "ABACUS IT AS", "antallAnsatte": 148,
       "hjemmeside": "www.abacus.no", "stiftelsesdato": "2004-11-01",
       "naeringskode1": {"kode": "62.200", "beskrivelse": "Konsulentvirksomhet tilknyttet informasjonsteknologi"},
       "forretningsadresse": {"poststed": "OSLO", "postnummer": "0150"}}


def test_a_norwegian_entry_brings_its_exact_staff_its_website_and_its_own_latest_accounts():
    from scrapers import norway_register as nor

    def record(end, kind, net, revenue=100e6):
        return {"regnskapsperiode": {"tilDato": end}, "regnskapstype": kind, "valuta": "NOK",
                "resultatregnskapResultat": {"aarsresultat": net,
                                             "driftsresultat": {"driftsinntekter": {"sumDriftsinntekter": revenue}}}}

    accounts = nor.accounts_of([record("2023-12-31", "SELSKAP", 5e6), record("2024-12-31", "KONSERN", 9e6),
                                record("2024-12-31", "SELSKAP", -2e6), record("2022-12-31", "SELSKAP", 1e6)])
    assert (accounts["year"], accounts["net"]) == (2024, -2e6), "not the company's own latest accounts"

    row = nor.company_of(_NO)
    assert (row["uid"], row["town"], row["website"], row["website_proof"]) == (
        "NO987493348", "Oslo", "https://www.abacus.no", "Norwegian register")
    p = nor.profile_of(_NO, accounts)
    assert (p["headcount"], p["headcount_max"], p["founded"], p["funding"]) == (148, None, 2004, "loss")
    assert "NOK 2.0M" in p["funding_note"]
    assert nor.register_url("NO987493348").endswith("/enheter/987493348")


async def test_norwegian_companies_without_a_website_on_record_are_found_or_left_out(monkeypatch):
    from scrapers import norway_register as nor

    without = {**_NO, "organisasjonsnummer": "912345678", "navn": "FJORDKODE AS", "hjemmeside": None}
    nowhere = {**_NO, "organisasjonsnummer": "923456789", "navn": "UKJENT AS", "hjemmeside": None}

    async def entities(api, sizes, first, count):
        return [_NO, without, nowhere]

    async def accounts(api, orgnr):
        return {}

    async def find(client, names, orgnr, town, **kw):
        assert kw["number"] == "org. number" and "no" in kw["tlds"]
        if orgnr == "912345678":
            return {"site": "https://fjordkode.no", "proof": "org. number", "home": "<p>Fjordkode</p>"}
        return None

    monkeypatch.setattr(nor, "_entities", entities)
    monkeypatch.setattr(nor, "_accounts", accounts)
    rows, read = await nor.find_companies(50, 0, find=find)
    assert read == 3, "the walk must move past an entry without a website"
    assert [(r["uid"], r["website_proof"]) for r in rows] == [
        ("NO987493348", "Norwegian register"), ("NO912345678", "org. number")]
    assert rows[0]["profile"]["headcount"] == 148


def test_the_new_countries_have_their_languages_and_germany_comes_from_wikidata_only():
    assert cl.region_languages({"country": "NO"}) == ["no"]
    assert cl.region_languages({"country": "DK"}) == ["da"]
    assert cl.region_languages({"country": "SE"}) == ["sv"]
    assert cl.region_languages({"country": "DE"}) == ["de"]
    assert cl.page_language('<html lang="nb"><p>Hei</p></html>') == "no", "Bokmål is Norwegian"
    from matcher import language
    assert {"da", "no", "sv"} <= set(language.OFFERED)
    assert {"NO", "DK", "SE", "DE"} <= set(cs.COUNTRY_NAMES)
    assert 'hint:optimizer "None"' in wdc.company_query("DE")
    assert "DE" in wdc.NO_MAP and "SE" not in wdc.NO_MAP and "DK" not in wdc.NO_MAP


async def test_a_run_takes_norway_from_its_register(monkeypatch):
    from scrapers import norway_register as nor

    async def find(limit, offset, sizes=(None, None)):
        return [{"uid": "NO987493348"}], 50

    monkeypatch.setattr(nor, "find_companies", find)
    assert await cs._find("NO", 0) == ([{"uid": "NO987493348"}], 50)


async def test_a_norwegian_company_can_be_approached(db):
    from fastapi.testclient import TestClient

    import main
    from scrapers import norway_register as nor

    await db.add_companies([{**nor.company_of(_NO), "website": "https://www.abacus.no"}])
    with TestClient(main.app) as client:
        approached = client.post("/companies/NO987493348/approach", follow_redirects=False)
    assert approached.headers["location"].startswith("/jobs/")


async def test_a_remote_country_alone_makes_automatic_runs_due(db):
    await db.save_company_remote(country="Armenia")
    await db.save_company_remote(offset=7)
    row = {**(await db.get_app_settings()), "company_auto": "daily", "company_countries": "CH",
           "company_terms": ""}
    assert cs.next_auto_run(row) is not None
    assert cs.next_auto_run({**row, "company_remote_country": ""}) is None
    await db.save_company_remote(country="Armenia")
    assert (await db.get_app_settings())["company_remote_offset"] == 7
    await db.save_company_remote(country="Georgia")
    assert (await db.get_app_settings())["company_remote_offset"] == 0, "a new country did not start from the top"
