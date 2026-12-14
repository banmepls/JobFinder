"""Whether an opening can be taken as a contractor - B2B, freelance, a sole
trader's invoice (Ukraine's FOP), or through an employer-of-record platform.

A contract is how many companies hire from countries where they have no
entity: the person invoices from their own registered business. Measured 14
Dec 2026 on the 923 ads stored: the bare word "B2B" was in 128, and nearly
every one meant the business model ("B2B SaaS", "B2B marketing"); a B2B
CONTRACT was offered in 2 ("full-time employment (FTE) or B2B contract if you
are based in Romania or Malta") and a contractor or freelance arrangement in 4
("Freelance / Independent Contractor"). So only contract wording counts, never
the bare word; and "Deel" is matched only as a platform ("via Deel"), because
in Dutch it is an everyday word.
"""

from __future__ import annotations

import re

_PATTERNS = (
    # B2B as the contract, not the market.
    # ...but not "B2B contract structures", a skill a legal counsel is asked for.
    r"\bB2B\b[^.\n]{0,25}?\b(?:contract|agreement|cooperation|invoic\w*|basis|rate|net)\b"
    r"(?! structures| law| templates| drafting| negotiations?)",
    r"\b(?:contract|employment|cooperation|engagement)\b[^.\n]{0,20}?\bB2B\b",
    r"\bUoP\s*/\s*B2B\b|\bB2B\s*/\s*UoP\b",
    # Pay quoted per contract, as Polish boards do: "8 000 EUR net (B2B)".
    r"\b(?:net|gross|EUR|PLN|USD|GBP|CHF|month|hour)\s*[(\[]\s*B2B\s*[)\]]",
    # A sole trader's invoice: Ukraine's FOP, "private entrepreneur".
    r"\bFOP\b|\bФОП\b|\bprivate entrepreneur\b|\bindividual entrepreneur\b|\bsole proprietor\b",
    # Contractor and freelance arrangements - not "independent contractor
    # engagement models", a legal skill an employee is asked to have.
    r"\bindependent contractor\b(?! engagement| models?| agreements? (?:drafting|review))",
    r"\bas an? (?:independent )?contractor\b",
    r"\b(?:contractor|contract|freelance|freelancer) (?:role|position|basis|agreement|engagement)\b(?! models?)",
    r"\bon a (?:freelance|contract|contractor) basis\b",
    # Employer-of-record platforms, named as the way of hiring.
    r"\b(?:via|through|using|with|on) (?:Deel|Remote\.com|Oyster(?:HR)?|Papaya Global|Rippling EOR)\b",
)
_CONTRACT = re.compile("|".join(f"(?:{p})" for p in _PATTERNS), re.I)
_TYPES = re.compile(r"contract|freelance|self[- ]?employed|b2b", re.I)


def match(text: str | None) -> re.Match | None:
    """Where the ad offers a contract, or None."""
    return _CONTRACT.search(text or "")


def offered(text: str | None, employment_type: str | None = None) -> str | None:
    """What shows the opening can be a contract - the ad's own words, or its
    stated employment type - or None."""
    if employment_type and _TYPES.search(employment_type):
        return employment_type.strip()
    m = match(text)
    return " ".join(m.group(0).split()) if m else None
