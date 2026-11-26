"""A company's careers page, its job board, and whether it hires remotely -
found on the company's own website.

Measured 17 Nov 2026 on the 170 company sites checked so far: 86 had no
careers link on the homepage, and 11 of those had a careers page all the same
at a usual address (/careers, /karriere, /jobs ...). 15 linked a job system
from the homepage or the careers page, and 11 of those showed no openings to
the app, because the board loads by script and the page text is empty. Those
boards are read here straight from the job system, the way scrapers/ats.py
reads its registry, and comeet.py reads Comeet's.

Whether a company hires remotely is decided in code: first from its openings'
own work-arrangement flags and wording, then from what its careers page says
about itself. The page's word is weaker - "remote work" on a software firm's
careers page can be a product, not a policy - so it is shown with its source.
"""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urljoin, urlparse

from scrapers import ats, comeet
from scrapers.base import strip_html

# Where careers pages usually live when the homepage does not link one.
CAREERS_PATHS = ("/careers", "/jobs", "/karriere", "/career", "/en/careers", "/de/karriere",
                 "/en/jobs", "/carrieres", "/fr/carrieres", "/emplois", "/join-us", "/stellen",
                 "/about/careers", "/company/careers", "/vacancies", "/lavora-con-noi")
_CAREERS_WORDS = re.compile(
    r"career|karriere|\bjobs?\b|\bstellen|stellenangebot|emploi|vacanc|open[- ](?:positions|roles)|"
    r"join[- ](?:us|our[- ]team)|lavora[- ]con[- ]noi|carri[eè]re|werken[- ]bij|vacature", re.I)
# A page that answers 200 but says it is not there.
_NOT_FOUND = re.compile(r"\b404\b|not found|nicht gefunden|introuvable|non trovata|niet gevonden", re.I)

# Job systems whose boards scrapers/ats.py can read, as they appear in a link
# or an embed on a company's own page. Workable's /j/ links are single
# postings, not a board - "j" is in _NOT_A_SLUG.
_BOARDS = (
    ("greenhouse", re.compile(
        r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([\w-]+)", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([\w.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([\w-]+)", re.I)),
    ("recruitee", re.compile(r"(?<![\w.-])([\w-]+)\.recruitee\.com", re.I)),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([\w-]+)", re.I)),
    ("personio", re.compile(r"(?<![\w.-])([\w-]+)\.jobs\.personio\.(?:de|com)", re.I)),
    ("teamtailor", re.compile(r"(?<![\w.-])([\w-]+)\.teamtailor\.com", re.I)),
)
_NOT_A_SLUG = {"www", "app", "api", "career", "careers", "jobs", "embed", "j", "static", "assets",
               "cdn", "widget", "widgets", "js", "support", "help", "status", "go"}
# Openings a company contributes per run. Each becomes a job that is scored.
LIMIT = 15

# What a careers page says about working remotely, in the languages searched.
_REMOTE_WORDS = re.compile(
    r"remote[- ]first|fully[- ]remote|100\s?%\s?remote|remote[- ]friendly|remote company|"
    r"work (?:from )?anywhere|work remotely|distributed (?:team|company)|remote work(?:ing)?|"
    r"t[ée]l[ée]travail|lavoro (?:da )?remoto|smart[- ]working|thuiswerk|mobiles arbeiten|"
    r"home[- ]?office", re.I)
_HYBRID_WORDS = re.compile(r"\bhybrid\b|\bhybride\b|\bibrido\b", re.I)
_RELOCATION_WORDS = re.compile(
    r"relocation|relocate|visa (?:sponsorship|support)|sponsor (?:your |a )?visa|"
    r"umzugs?(?:hilfe|kosten|unterstützung)|aide (?:au|à la) d[ée]m[ée]nagement", re.I)


def board_of(page: str | None) -> tuple[str, object] | None:
    """The job board a page links to or embeds: ("comeet", (name, uid)) or
    (ats, slug) for a system scrapers/ats.py reads. None when there is none."""
    found = comeet.board_of(page)
    if found:
        return "comeet", found
    for name, pattern in _BOARDS:
        for m in pattern.finditer(page or ""):
            slug = m.group(1)
            if slug.lower() not in _NOT_A_SLUG:
                return name, slug
    return None


def careers_link(html: str, site: str) -> str | None:
    """The homepage's link to its careers page, or None. A link whose ADDRESS
    says careers beats one whose text does - "Jobs" in a menu can be a news
    category, /karriere/ is the careers page."""
    by_text = None
    for href, label in re.findall(r'<a\b[^>]*href="([^"#]+)"[^>]*>(.*?)</a>', html or "", re.S | re.I):
        url = urljoin(site + "/", href)
        if urlparse(url).scheme not in ("http", "https"):
            continue
        if _CAREERS_WORDS.search(urlparse(url).path + " " + (urlparse(url).hostname or "")):
            return url
        if by_text is None and _CAREERS_WORDS.search(strip_html(label)):
            by_text = url
    return by_text


async def find_careers(client, home: str, site: str, fetch) -> tuple[str, str] | None:
    """(html, url) of the careers page: the homepage's link to it, else the
    usual addresses and careers./jobs. subdomains. `fetch(client, url)` ->
    (html, url) or None. A probe counts only when it lands somewhere other
    than the homepage and reads like a careers page."""
    link = careers_link(home, site)
    if link:
        return await fetch(client, link)
    host = urlparse(site).hostname or ""
    bare = host.removeprefix("www.")
    tries = [site.rstrip("/") + p for p in CAREERS_PATHS]
    tries += [f"https://careers.{bare}", f"https://jobs.{bare}"]
    for url in tries:
        page = await fetch(client, url)
        if not page or page[1].rstrip("/") == site.rstrip("/"):
            continue
        head = " ".join(re.findall(r"<(?:title|h1)[^>]*>(.*?)</(?:title|h1)>", page[0], re.S | re.I))
        if _NOT_FOUND.search(strip_html(head)):
            continue
        if _CAREERS_WORDS.search(strip_html(page[0])[:3000]):
            return page
    return None


async def read_board(client, board: tuple[str, object], fetch) -> list[dict]:
    """Every opening on a job board, as {title, url, location, description}."""
    kind, key = board
    if kind == "comeet":
        return await comeet.openings(client, key, fetch)
    parser = ats._PARSERS.get(kind)
    if parser is None:
        return []
    try:
        listings = await parser(client, str(key))
    except Exception:  # noqa: BLE001 - a board that will not answer has no openings today
        return []
    return [{"title": j.title, "url": j.url or "", "location": j.location,
             "description": j.description or "", "posted_at": j.posted_at}
            for j in listings if j.title]


def board_url(board: tuple[str, object]) -> str:
    """Where a person can see the board."""
    kind, key = board
    return {
        "comeet": lambda: comeet.hosted_url(key),
        "greenhouse": lambda: f"https://job-boards.greenhouse.io/{key}",
        "lever": lambda: f"https://jobs.lever.co/{key}",
        "ashby": lambda: f"https://jobs.ashbyhq.com/{key}",
        "workable": lambda: f"https://apply.workable.com/{key}/",
        "recruitee": lambda: f"https://{key}.recruitee.com/",
        "smartrecruiters": lambda: f"https://careers.smartrecruiters.com/{key}",
        "personio": lambda: f"https://{key}.jobs.personio.de/",
        "teamtailor": lambda: f"https://{key}.teamtailor.com/jobs",
    }.get(kind, lambda: "")()


def remote_first(openings: list[dict]) -> list[dict]:
    """Openings with the remote ones first: a company's board can hold a
    hundred, and only `LIMIT` become jobs."""
    from matcher.matcher import detect_workplace

    return sorted(openings, key=lambda o: detect_workplace(o) != "Remote")


def remote_policy(openings: list[dict], careers_text: str = "") -> tuple[str | None, str | None]:
    """("remote" | "hybrid" | "on-site" | None, what showed it).

    The openings first: a remote opening is the company hiring remotely. Then
    the careers page's own words. "On-site" only when every opening says so."""
    from matcher.matcher import detect_workplace

    modes = Counter(detect_workplace(o) for o in openings)
    if modes["Remote"]:
        n = modes["Remote"]
        return "remote", f"{n} remote opening{'s' if n > 1 else ''}"
    said = _REMOTE_WORDS.search(careers_text or "")
    if said:
        return "remote", f'careers page: "{said.group(0)}"'
    if modes["Hybrid"]:
        return "hybrid", f"{modes['Hybrid']} hybrid opening{'s' if modes['Hybrid'] > 1 else ''}"
    said = _HYBRID_WORDS.search(careers_text or "")
    if said:
        return "hybrid", f'careers page: "{said.group(0)}"'
    if openings and modes["On-site"] == len(openings):
        return "on-site", "every opening is on-site"
    return None, None


def offers_relocation(texts: list[str]) -> bool:
    """Whether the careers page or an opening mentions relocation or visa help."""
    return any(_RELOCATION_WORDS.search(t or "") for t in texts)
