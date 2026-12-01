"""Project the research state into the evidence-backed evaluator output."""
from __future__ import annotations

import re
from urllib.parse import urlsplit


_URL = re.compile(r"https?://[^\s<>\x22\x27]+", re.IGNORECASE)
_DOMAIN_VALUE = re.compile(r"(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:[/#?][^\s]*)?", re.IGNORECASE)
_DOMAIN_IN_TEXT = re.compile(r"(?<![@\w./])(?:[\w-]+\.)+[a-z]{2,}(?![\w.-])", re.IGNORECASE)
_INTERNAL_FIELDS = {
    "website_attempts", "discovered_social_links", "social_link_assessments",
    "news_discovery_diagnostics", "candidate_job_ads", "pages", "distinct_registry_contacts",
    "verified_site_cache", "source_leads", "ip_registry_observations", "regulatory_observations",
    "registry_website_declaration", "scoped_career_adverts", "employer_career_links",
}
_SITE_FIELDS = {
    "registry_declared_website", "registry_website_redirect",
}


def _page_key(url: str) -> tuple[str, str, str, str] | None:
    try:
        parsed = urlsplit(url if "://" in url else f"https://{url}")
        host = (parsed.hostname or "").casefold().removeprefix("www.")
    except ValueError:
        return None
    if not host or not re.fullmatch(r"[a-z0-9.\-]+", host):
        return None
    return host, parsed.path.rstrip("/"), parsed.query, parsed.fragment


def _urls(value):
    if isinstance(value, str):
        yield from (m.group().rstrip(".,;)") for m in _URL.finditer(value))
        if _DOMAIN_VALUE.fullmatch(value) and "@" not in value:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _urls(item)


def remove_unverified_site_claims(claims):
    """Keep a registry URL or redirect only when the destination is verified."""
    official = next((c for c in claims if c["field"] == "official_website"
                     and c["availability"] == "available"), None)
    if official is None:
        return [c for c in claims if c["field"] not in _SITE_FIELDS]
    verified = _page_key(official["value"])
    redirect = next((c for c in claims if c["field"] == "registry_website_redirect"
                     and _page_key(c["value"]["destination_url"]) == verified), None)
    linked = {verified}
    if redirect:
        linked.add(_page_key(redirect["value"]["declared_url"]))
    return [c for c in claims if c["field"] not in _SITE_FIELDS
            or c is redirect
            or (c["field"] == "registry_declared_website" and _page_key(c["value"]) in linked)]


def project_envelope(envelope: dict) -> dict:
    available = [c for c in envelope["claims"] if c["availability"] == "available"]
    ids = {eid for c in available for eid in c["evidence_ids"]}
    evidence = envelope["evidence"]
    pages = {_page_key(item["source_url"]) for item in evidence
             if item["id"] in ids and item.get("source_url")}
    for claim in available:
        pages.update(_page_key(url) for url in _urls(claim.get("value")))
    pages.discard(None)
    attempts = envelope["profile"].get("website_attempts") or []
    proposed = {_page_key(url) for attempt in attempts for url in _urls(attempt)}
    declaration = envelope["profile"].get("registry_website_declaration") or {}
    if declaration.get("value"):
        proposed.add(_page_key(declaration["value"]))
    proposed.discard(None)
    rejected_hosts = {page[0] for page in proposed} - {page[0] for page in pages}

    def scrub(value):
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items() if key not in _INTERNAL_FIELDS}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if not isinstance(value, str):
            return value
        direct = list(_urls(value))
        if len(direct) == 1 and value == direct[0]:
            key = _page_key(value)
            if key not in pages and (key in proposed or _URL.match(value)):
                return None
        value = _URL.sub(lambda m: m.group() if _page_key(m.group().rstrip(".,;)")) in pages
                         else "[unverified link]", value)
        return _DOMAIN_IN_TEXT.sub(lambda m: "[unverified site]" if m.group().casefold().removeprefix("www.")
                                   in rejected_hosts else m.group(), value)

    public = scrub(envelope)
    social = next((c["value"] for c in available if c["field"] == "social_profiles"), [])
    public["profile"]["social_profiles"] = scrub(social)
    website = (public["profile"].get("evidence") or {}).get("website") or {}
    if website.get("status") == "available" and not any(c["field"] == "official_website" for c in available):
        website["status"] = "ambiguous"
        website["value"] = {}
    elif isinstance(website.get("value"), dict):
        website["value"]["social_links"] = scrub(social)
    published_ip = next((c["value"] for c in available if c["field"] == "intellectual_property_cases"), None)
    if published_ip:
        public["profile"]["patents"] = scrub(published_ip)
    else:
        public["profile"].pop("patents", None)
    public["evidence"] = [item for item in public["evidence"] if item.get("source_url")]
    retained = {item["id"] for item in public["evidence"]}
    for claim in public["claims"]:
        claim["evidence_ids"] = [eid for eid in claim["evidence_ids"] if eid in retained]
    return public
