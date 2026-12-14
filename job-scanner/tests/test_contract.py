"""Openings that can be taken as a contractor - B2B, freelance, a sole trader's
invoice - and what that changes. No network.

What is guarded: the bare word "B2B" (the business model, in 126 of 128 ads
measured) never counts; a "Poland only" employee requirement does not hide a
role the ad also offers as a contract, unless the contract sentence names a
country itself; and the company filter shows only what an ad shows."""

from __future__ import annotations

from matcher import contract
from matcher import residency
from scrapers import company_profile as prof


def test_only_contract_wording_counts_never_the_bare_word_b2b():
    offered = ["The role is open as full-time employment (FTE) or B2B contract if you are based in Romania",
               "Freelance / Independent Contractor, 2-4 years in software development",
               "This is a contract role, suited for someone comfortable working in consulting",
               "We work on a freelance basis with our moderators",
               "Оформлення через ФОП, віддалено",
               "You will be engaged via Deel as a contractor",
               "Salary: 6 000 - 8 000 EUR net (B2B)"]
    not_offered = ["5-8 years in B2B software marketing",
                   "Our product is delivered as B2B SaaS",
                   "Solid command of US/EU B2B contract structures",
                   "Strong grasp of IP assignment and Independent Contractor engagement models",
                   "uitnodiging om deel te nemen aan een game assessment"]
    assert [t for t in offered if not contract.offered(t)] == []
    assert [t for t in not_offered if contract.offered(t)] == []
    assert contract.offered("We build tools", "Contract") == "Contract"
    assert contract.offered("We build tools", "Full Time") is None


def test_a_contract_offered_beyond_the_named_country_does_not_hide_the_role():
    home = "LOCATION\nGermany\n"
    plain = {"description": "Fully remote. Candidates must be based in Poland."}
    beyond = {"description": "Fully remote. Candidates must be based in Poland. We work on a B2B contract basis."}
    tied = {"description": "Fully remote. Candidates must be based in Poland. "
                           "Employment or B2B contract if you are based in Romania or Malta."}
    assert residency.blocking_countries(plain, home) == {"Poland"}
    assert residency.blocking_countries(beyond, home) == set(), "the contract was ignored"
    assert residency.blocking_countries(tied, home) == {"Poland"}, "a contract tied to a country let it through"
    assert "offers a contract" in residency.signals(beyond)[0]
    assert residency.signals(plain)[0].startswith("Residency required")


async def test_a_company_hires_contractors_when_one_of_its_openings_says_so(db, listing):
    await db.insert_job(listing(title="Platform Lead", company="Fjordkode", source="company_site",
                                description="Remote across Europe. We work on a B2B contract basis."),
                        fetched_via="company_site")
    await db.insert_job(listing(title="Analyst", company="Plainco", source="company_site",
                                description="Delivered as B2B SaaS to banks."), fetched_via="company_site")
    stats = await db.company_openings(60)
    assert stats["Fjordkode"]["contract"] == "B2B contract"
    assert stats["Plainco"]["contract"] is None, "B2B SaaS was taken for a contract"
    only = prof.parse_filters({"only_contract": "1"})
    assert prof.passes({"contract": "B2B contract basis"}, only)
    assert not prof.passes({"contract": None}, only)


async def test_djinni_reads_the_newest_and_the_title_category_and_keeps_matching_titles(monkeypatch):
    from scrapers import api_sources

    def feed(*items):
        body = "".join(f"<item><title>{t}</title><link>{link}</link><guid>{link}</guid>"
                       f"<description>&lt;p&gt;{d}&lt;/p&gt;</description>"
                       f"<pubDate>Mon, 14 Dec 2026 11:14:12 +0200</pubDate></item>" for t, link, d in items)
        return f"<?xml version='1.0'?><rss><channel>{body}</channel></rss>".encode()

    asked = []

    class Response:
        def __init__(self, content):
            self.status_code, self.content = 200, content

    class Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            asked.append(params or {})
            if params:
                return Response(feed(("Product Manager", "https://djinni.co/jobs/1/", "ФОП, remote"),
                                     ("Senior Product Manager", "https://djinni.co/jobs/2/", "Remote")))
            return Response(feed(("Product Manager", "https://djinni.co/jobs/1/", "ФОП, remote"),
                                 ("Media Buyer", "https://djinni.co/jobs/3/", "Office")))

    monkeypatch.setattr(api_sources.httpx, "AsyncClient", Client)
    jobs = [j async for j in api_sources.iter_djinni({"keywords": "Product Manager", "max_jobs": 10})]
    assert asked == [{}, {"primary_keyword": "Product Manager"}]
    assert [j.url for j in jobs] == ["https://djinni.co/jobs/1/", "https://djinni.co/jobs/2/"], (
        "a job twice, or one whose title does not match")
    assert jobs[0].source == "djinni" and contract.offered(jobs[0].description) == "ФОП"
