"""Openings from Comeet, the job system most Israeli tech companies use.

A company's own careers page loads its Comeet openings with a script, so the
page text a model reads is empty - Rounds' careers page on 17 Nov 2026 showed
"View Openings" and nothing else, while six positions were open. Comeet also
hosts a plain public page per company (comeet.com/jobs/<name>/<uid>) for
candidates to browse, with the positions in the page as data, and one per
position with its description. Those public pages are what is read here.
Comeet's careers API is not used: it wants a token, and a token copied out of
someone's website is not ours to use.
"""

from __future__ import annotations

import json
import re

from scrapers.base import strip_html

HOSTED = "https://www.comeet.com/jobs/{name}/{uid}"
_UID = r"[0-9A-F]{2,}\.[0-9A-F]{3,}"
# A link to the hosted page, or the embed's settings (often HTML-escaped).
_LINK = re.compile(rf"comeet\.(?:com|co)/jobs/([\w-]+)/({_UID})", re.I)
_Q = r"(?:&quot;|\"|')"
_INIT_UID = re.compile(rf"company-uid{_Q}\s*:\s*{_Q}({_UID}){_Q}", re.I)
_INIT_NAME = re.compile(rf"company-name{_Q}\s*:\s*{_Q}([\w-]+){_Q}", re.I)
# Most openings a company contributes per run: each needs a page fetch.
LIMIT = 15


def board_of(page: str | None) -> tuple[str, str] | None:
    """(name, uid) of the Comeet board a page links to or embeds, or None."""
    page = page or ""
    m = _LINK.search(page)
    if m:
        return m.group(1).lower(), m.group(2).upper()
    uid, name = _INIT_UID.search(page), _INIT_NAME.search(page)
    if uid and name:
        return name.group(1).lower(), uid.group(1).upper()
    return None


def hosted_url(board: tuple[str, str]) -> str:
    return HOSTED.format(name=board[0], uid=board[1])


def _data(page: str, var: str):
    """The JSON a hosted page assigns to `var`, or None."""
    m = re.search(rf"\b{var}\s*=\s*", page or "")
    if not m:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(page, m.end())
    except ValueError:
        return None
    return value


def positions(page: str | None) -> list[dict]:
    """The open positions on a company's hosted page: title, link, location."""
    out = []
    for p in _data(page or "", "COMPANY_POSITIONS_DATA") or []:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        loc = p.get("location") or {}
        where = ", ".join(x for x in (loc.get("name") or loc.get("country"),
                                      p.get("workplace_type") or ("Remote" if loc.get("is_remote") else None))
                          if x)
        out.append({"title": " ".join(str(p["name"]).split()),
                    "url": p.get("url_comeet_hosted_page") or p.get("url_active_page") or "",
                    "location": where or None,
                    # Comeet gives when a position was last updated, not posted.
                    "posted_at": p.get("time_updated") or None})
    return out


def position_text(page: str | None) -> str:
    """A position's description and requirements, from its hosted page."""
    data = _data(page or "", "POSITION_DATA") or {}
    fields = data.get("custom_fields") if isinstance(data, dict) else None
    details = (fields or {}).get("details") if isinstance(fields, dict) else None
    parts = []
    for d in details or []:
        if isinstance(d, dict) and d.get("value"):
            body = re.sub(r"</(p|li|h\d)>", "\n", str(d["value"]), flags=re.I)
            parts.append(f"{d.get('name') or ''}\n{strip_html(body)}".strip())
    return "\n\n".join(parts)


async def openings(client, board: tuple[str, str], fetch) -> list[dict]:
    """The company's openings, each with its description read off its own
    hosted page. `fetch(client, url)` -> (html, url) or None. [] when the
    hosted page does not answer."""
    page = await fetch(client, hosted_url(board))
    if not page:
        return []
    found = positions(page[0])[:LIMIT]
    for opening in found:
        own = await fetch(client, opening["url"]) if opening["url"] else None
        opening["description"] = position_text(own[0]) if own else ""
    return found
