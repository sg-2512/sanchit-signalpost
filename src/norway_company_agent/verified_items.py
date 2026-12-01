"""Strict publication gates for job-ad and news items.

Everything published under ``job_postings`` / ``dated_news`` must pass these gates.
They are pure functions so they can be unit-tested and reused by ``scripts/self_audit.py``.

Definitions
-----------
* Job item: ONE advertisement, at its own URL, posted by this organisation.
  Listing pages, career hubs, search pages and ads of other employers are rejected.
* News item: a real article with its own URL, a publication date read from the article
  (or from an item-level date on the company's own newsroom) and the company named in it.
  Registry notices, redirect links and hub pages are rejected.
"""
from __future__ import annotations

import re
import urllib.parse
from datetime import date, datetime, timezone
from typing import Any, Iterable

# --------------------------------------------------------------------------- shared helpers

_PATH_HUB_TOKENS = {
    "karriere", "career", "careers", "jobb", "jobs", "job", "stilling", "stillinger", "ledige-stillinger",
    "ledig-stilling", "vacancies", "vacancy", "work-with-us", "jobbe-hos-oss", "jobb-hos-oss", "rekruttering",
    "open-positions", "positions", "search", "sok", "nyheter", "nyhende", "aktuelt", "news", "presse", "pressemeldinger",
    "blogg", "blog", "media", "artikler", "articles", "siste-nytt", "innsikt", "om-oss", "about", "about-us",
    "kontakt", "contact", "en", "no", "nb", "nn", "se", "da", "de", "index", "home", "forside",
}

GENERIC_JOB_TITLES = {
    "vacancies", "offene stellen", "jobb hos oss", "jobbe hos oss", "ledige stillinger", "ledig stilling",
    "karriere", "careers", "career", "careers in", "work with us", "join our team", "our purpose",
    "contact us about careers", "åpen søknad", "open application", "stillinger", "jobs", "jobb", "jobber",
    "rekruttering", "open positions", "se alle stillinger", "alle stillinger", "les mer", "søk her",
    "søk stilling", "apply", "apply here", "klikk her", "se stillinger", "ledige jobber",
}
_GENERIC_JOB_TITLE_PARTS = (
    "karriere og rekruttering", "karriere hos", "career at", "careers at", "ledige stillinger", "jobb hos",
    "jobbe hos", "work with us", "join our team", "open positions", "alle stillinger", "ledig stilling (",
    "our purpose", "contact us", "meet the", "discover the stories", "summer internship",
)

GENERIC_NEWS_TITLES = {
    "nyheter", "aktuelt", "news", "presse", "pressemeldinger", "press releases", "siste nytt", "blogg",
    "artikler", "articles", "media", "innsikt", "nyhetsarkiv", "arkiv",
}

WEBSITE_POLICY_SLUGS = {
    "privacy", "privacy-policy", "privacy-notice", "privacy-cookies", "privacy-and-cookies",
    "cookie-policy", "cookies", "cookie-notice",
    "personvern", "personvernerklaering", "personvernerklæring",
    "personvern-cookies", "personvern-og-cookies", "personvern-og-informasjonskapsler",
    "informasjonskapsler", "cookie-policy-og-personvern",
    "terms-and-conditions", "terms-of-use", "brukervilkar", "brukervilkår",
}

# Hosts that are never a news article about the company.
NON_NEWS_HOSTS = (
    "news.google.com", "google.com", "brreg.no", "patentstyret.no", "doffin.no", "mattilsynet.no",
    "miljofyrtarn.no", "rdap.norid.no", "norid.no", "arbeidsplassen.nav.no", "nav.no", "proff.no",
    "1881.no", "gulesider.no", "purehelp.no", "bisnode", "creditsafe", "linkedin.com", "facebook.com",
    "instagram.com", "finn.no", "wikipedia.org", "wikidata.org", "opencorporates.com", "gleif.org",
    "lovdata.no", "regnskapsregisteret", "brreg", "youtube.com",
)

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def registered_domain(url_or_host: str) -> str:
    host = host_of(url_or_host) if "/" in str(url_or_host) else str(url_or_host or "").lower().removeprefix("www.")
    parts = [p for p in host.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    if parts[-2] in {"co", "com", "org", "gov", "ac"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def path_segments(url: str) -> list[str]:
    try:
        path = urllib.parse.urlparse(str(url or "")).path
    except Exception:
        return []
    return [seg for seg in path.split("/") if seg]


def is_website_policy_page(url: str, title: str = "") -> bool:
    """Identify standalone policy pages without rejecting articles about privacy."""
    segments = path_segments(url)
    leaf = urllib.parse.unquote(segments[-1]).casefold() if segments else ""
    leaf = re.sub(r"\.(?:html?|aspx?|php)$", "", leaf)
    title_slug = re.sub(r"[^\w]+", "-", _norm_text(title).casefold()).strip("-")
    return leaf in WEBSITE_POLICY_SLUGS or title_slug in WEBSITE_POLICY_SLUGS


def is_recruitment_page_url(url: str) -> bool:
    return any(urllib.parse.unquote(part).casefold() in {
        "job", "jobs", "career", "careers", "jobb", "karriere", "stilling",
        "stillinger", "ledig-stilling", "ledige-stillinger", "vacancies", "recruitment",
        "jobb-hos-oss", "jobbe-hos-oss", "work-with-us", "ledige-jobber",
    } for part in path_segments(url))


def is_recruitment_index_label(label: str) -> bool:
    return bool(re.fullmatch(
        r"(?:jobs|careers(?: home)?|open (?:jobs|positions)|(?:view|see) (?:all |available )?jobs|"
        r"job vacancies|karriere|(?:se )?(?:våre )?ledige (?:jobber|stillinger)|jobb(?:e)? hos oss)",
        _norm_text(label), re.I,
    ))


def employer_portal_host(url: str) -> bool:
    host = host_of(url)
    return (host.startswith(("career.", "careers.", "jobs.", "jobb.", "karriere."))
            and registered_domain(url) not in {"finn.no", "linkedin.com", "indeed.com", "nav.no"})


_PORTAL_AD = re.compile(r"/(?:jobs/[0-9]+(?:-[^/]+)?|(?:[^/]+/)?job/[A-Za-z]*-?[0-9]{4,}|job/[^/]+-jid-[0-9]+)/?")
_PORTAL_CLOSED = re.compile(r"\b(?:no longer accepting|(?:job|position|vacancy|application) (?:has closed|is closed|is no longer available)|stillingen er (?:besatt|trukket)|søknadsfristen (?:er )?utløpt)\b", re.I)


def _looks_like_leaf(segment: str) -> bool:
    """A leaf is an item slug or id, not a navigation word."""
    seg = segment.casefold().strip()
    if not seg or seg in _PATH_HUB_TOKENS:
        return False
    if _UUID_RE.fullmatch(seg) or (seg.isdigit() and len(seg) >= 4):
        return True
    if re.search(r"\d{4,}", seg):
        return True
    # slug with at least 2 words, e.g. "vi-soker-prosjektleder" or "equinor-investerer"
    return (seg.count("-") >= 2 and len(seg) >= 12) or (seg.count("-") >= 1 and len(seg) >= 16)


def is_hub_url(url: str) -> bool:
    segs = path_segments(url)
    parsed = urllib.parse.urlparse(str(url or ""))
    if not segs:
        return True
    if parsed.query and re.search(r"(^|&)(q|query|search|s|keyword|keywords|sok)=", parsed.query, re.I):
        return True
    # Schibsted / E24 news article pattern (e.g. /category/i/{article_id}/{slug})
    if len(segs) >= 2 and segs[-2] == "i":
        return False
    if cision_release_channel(url):
        return False
    return not _looks_like_leaf(segs[-1])


def cision_release_channel(url: str) -> str | None:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc != "news.cision.com":
        return None
    match = re.fullmatch(r"/(?:[a-z]{2}/)?([a-z0-9-]+)/r/[^/,]+,c[0-9]{5,}/?", urllib.parse.unquote(parsed.path))
    return match.group(1) if match else None


def first_party_news_about_company(company_name: str, title: str, article_text: str, *, site_url: str = "",
                                   registered_phone: str = "") -> bool:
    """An incidental recommendation at the end of an article does not make it company news."""
    def in_story(name: str) -> bool:
        return name_in_text(name, article_text, allow_short_single_token=True) and (
            name_in_text(name, title, allow_short_single_token=True)
            or name_in_text(name, article_text[:1200], allow_short_single_token=True)
        )

    if in_story(company_name):
        return True
    # A verified site can announce its own operational change in the first
    # person. Require a registry-matched contact inside the article body.
    phone = re.sub(r"\D", "", registered_phone)
    if re.fullmatch(r"(?:0047|47)?\d{8}", phone):
        digits = r"[\s.\-]*".join(phone[-8:])
        if (re.search(r"\b(?:vi har|we have)\s+(?:utvida|utvidet|opna|åpna|åpnet|etablert|expanded|opened)\b", article_text[:550], re.I)
                and re.search(rf"(?<!\d){digits}(?!\d)", article_text[:1200])):
            return True
    # BRREG can register the acronym followed by the expanded legal name.
    alias = re.fullmatch(r"([A-ZÆØÅ]{3,8})\s*\(([^()]+)\)", company_name)
    if not alias or registered_domain(site_url).split(".")[0] != alias[1].casefold():
        return False
    initials = "".join(word[0] for word in re.findall(r"[^\W\d_]+", alias[2])).upper()
    return initials == alias[1] and in_story(alias[1])


def registered_news_phone(profile: dict[str, Any]) -> str:
    registry = (profile.get("evidence") or {}).get("registry_live") or {}
    entity = registry.get("value") or {}
    if (registry.get("status") == "available" and registry.get("source_type") == "official_registry_live"
            and str(entity.get("organisasjonsnummer") or entity.get("organisation_number") or "") == profile.get("organisation_number")):
        return str(entity.get("telefon") or entity.get("mobil") or "")
    return ""


def parse_iso_date(value: Any) -> date | None:
    text = _norm_text(value)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# --------------------------------------------------------------------------- brand / identity

LEGAL_SUFFIXES = {"as", "asa", "ba", "da", "ans", "enk", "nuf", "sa", "sti", "iks", "ks", "ltd", "ab"}


def brand_tokens(company_name: str, site_url: str = "") -> set[str]:
    """Distinctive lowercase ascii tokens identifying this company (name words + site SLD)."""
    table = str.maketrans({"ø": "o", "å": "a", "æ": "ae", "Ø": "o", "Å": "a", "Æ": "ae"})
    words = re.findall(r"[a-z0-9]+", str(company_name or "").translate(table).casefold())
    while words and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    tokens = {w for w in words if len(w) >= 4}
    if words:
        joined = "".join(words)
        if len(joined) >= 4:
            tokens.add(joined)
    if site_url:
        sld = registered_domain(site_url).split(".")[0].translate(table).casefold()
        if len(sld) >= 4:
            tokens.add(sld)
    return tokens


def name_in_text(
    company_name: str, text: str, *, min_tokens: int = 1,
    allow_short_single_token: bool = False,
) -> bool:
    """True when the full distinctive company name appears in ``text`` (token-sequence match)."""
    table = str.maketrans({"ø": "o", "å": "a", "æ": "ae", "Ø": "o", "Å": "a", "Æ": "ae"})
    name_words = re.findall(r"[a-z0-9]+", str(company_name or "").translate(table).casefold())
    while name_words and name_words[-1] in LEGAL_SUFFIXES:
        name_words.pop()
    if not name_words:
        return False
    text_words = re.findall(r"[a-z0-9]+", str(text or "").translate(table).casefold())
    n = len(name_words)
    if n == 1 and len(name_words[0]) < 5 and not allow_short_single_token:
        return False
    for i in range(len(text_words) - n + 1):
        if text_words[i:i + n] == name_words:
            return True
    # also accept the concatenated brand ("Nordic Choice" -> "nordicchoice")
    joined = "".join(name_words)
    return len(joined) >= 6 and joined in set(text_words)


# --------------------------------------------------------------------------- jobs

ATS_HOST_SUFFIXES = (
    "webcruiter.no", "webcruiter.com", "jobbnorge.no", "teamtailor.com", "recman.no", "recman.io",
    "easycruit.com", "reachmee.com", "workbuster.com", "varbi.com", "jobylon.com", "homerun.co",
    "talentech.com", "talentech.io", "personio.de", "personio.com", "bamboohr.com", "lever.co",
    "greenhouse.io", "workable.com", "smartrecruiters.com", "hrmanager.no", "hr-manager.net",
    "cvpartner.com", "emply.com", "emply.net", "jobs.dayforce.com",
    "myworkdayjobs.com",
)


def is_ats_host(host: str) -> bool:
    host = host.lower()
    return any(host == suf or host.endswith("." + suf) for suf in ATS_HOST_SUFFIXES)


def ats_tenant_matches(url: str, tokens: Iterable[str]) -> bool:
    """The ATS tenant (subdomain or first path segment) must carry this company's brand."""
    tokens = {t for t in tokens if t}
    if not tokens:
        return False
    host = host_of(url)
    labels = host.split(".")
    tenant_candidates = [lbl for lbl in labels[:-2]] + [seg.casefold() for seg in path_segments(url)[:2]]
    table = str.maketrans({"ø": "o", "å": "a", "æ": "ae"})
    for cand in tenant_candidates:
        cand_n = re.sub(r"[^a-z0-9]", "", cand.translate(table).casefold())
        if len(cand_n) >= 4 and any(tok in cand_n or cand_n in tok for tok in tokens if len(tok) >= 4):
            return True
    return False


def is_generic_job_title(title: str) -> bool:
    t = _norm_text(title).casefold()
    if len(t) < 5:
        return True
    if t in GENERIC_JOB_TITLES:
        return True
    return any(part in t for part in _GENERIC_JOB_TITLE_PARTS)


_NAV_AD_RE = re.compile(r"^https://arbeidsplassen\.nav\.no/stillinger/stilling/[0-9a-f-]{8,}$", re.I)


def is_unexpired_nav_deadline(value: str, as_of: datetime | None = None) -> bool:
    """Check the NAV closing timestamp, retaining its UTC offset."""
    now = as_of or datetime.now(timezone.utc)
    try:
        closing = datetime.fromisoformat(value)
    except ValueError:
        return False
    if closing.tzinfo:
        return now < closing
    return now.date() <= closing.date()


def has_current_registered_nav_evidence(item: dict[str, Any], as_of: datetime | None = None) -> bool:
    verification = item.get("nav_feed") or {}
    now = as_of or datetime.now(timezone.utc)
    try:
        checked = datetime.fromisoformat(str(verification.get("checked_at") or ""))
    except ValueError:
        return False
    return bool(
        verification.get("registered_access") is True
        and verification.get("status") == "ACTIVE"
        and str(verification.get("source_url") or "").startswith("https://pam-stilling-feed.nav.no/api/v1/feedentry/")
        and checked.tzinfo and checked <= now and checked.astimezone(timezone.utc).date() == now.date()
        and is_unexpired_nav_deadline(str(item.get("valid_through") or item.get("expires_at") or ""), now)
    )


def validate_job_item(
    item: dict[str, Any],
    *,
    org: str,
    company_name: str,
    site_url: str = "",
    site_publishable: bool = False,
    subunit_orgs: Any = (),
    registry_record: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return (ok, reason). Applied to every job item right before publication."""
    url = _norm_text(item.get("url"))
    title = _norm_text(item.get("title"))
    if not url.startswith(("http://", "https://")):
        return False, "no_url"
    if is_generic_job_title(title):
        return False, "generic_title"
    if not item.get("content_sha256"):
        return False, "no_evidence_hash"
    host = host_of(url)
    if host in {"rdap.norid.no", "news.google.com"}:
        return False, "disallowed_source"

    kind = str(item.get("kind") or "")
    if kind == "scoped_company_site_ad":
        from .connectors.scoped_company_sources import validate_scoped_career_ad
        return validate_scoped_career_ad(item, org, company_name, registry_record or {}, subunit_orgs)
    if kind == "ats_ad":
        # A tenant match or link on a careers index is a lead, not proof that
        # the individual advert was fetched and remains open.
        return False, "ats_ad_not_individually_verified"
    if kind == "jsonld_job" and str(item.get("source_url") or "").rstrip("/") != url.rstrip("/"):
        return False, "jsonld_job_source_is_not_ad"
    if kind == "company_site_ad":
        site_domain = registered_domain(site_url)
        career_url = str(item.get("career_source_url") or "")
        listing = item.get("active_listing") or {}
        ad_text = str(item.get("ad_text_excerpt") or "")
        today = datetime.now(timezone.utc).date()
        employer_org = str(item.get("employer_org") or "")
        employer_name = str(item.get("employer_name") or "")
        if employer_org and employer_org not in {str(org), *map(str, subunit_orgs or ())}:
            return False, "career_employer_org_mismatch"
        if employer_name and not employer_org:
            name = " ".join(company_name.casefold().split())
            brand = re.sub(r"\s+(?:as|asa)$", "", name)
            if " ".join(employer_name.casefold().split()) not in {name, brand, brand + " norge", brand + " norway"}:
                return False, "career_employer_name_mismatch"
        if (not site_publishable or not site_domain or registered_domain(url) != site_domain
                or registered_domain(career_url) != site_domain):
            return False, "company_site_not_verified"
        if (str(item.get("source_url") or "").rstrip("/") != url.rstrip("/")
                or str(listing.get("source_url") or "").rstrip("/") != career_url.rstrip("/")
                or parse_iso_date(listing.get("retrieved_at")) != today):
            return False, "company_ad_not_currently_linked"
        if not all(re.fullmatch(r"[0-9a-f]{64}", str(value or "")) for value in
                   (item.get("content_sha256"), listing.get("content_sha256"))):
            return False, "invalid_evidence_hash"
        if (len(ad_text) < 180 or not name_in_text(company_name, ad_text, allow_short_single_token=True)
                or not any(term in ad_text.casefold() for term in ("søknad", "soknad", "søk her", "søk nå", "søk på stillingen", "apply", "application"))):
            return False, "company_not_named_in_active_ad"
        posted = parse_iso_date(item.get("published_at"))
        closes = min(filter(None, (parse_iso_date(item.get("valid_through")), parse_iso_date(item.get("application_due")))), default=None)
        if (closes is not None and closes < today) or (posted is not None and posted > today):
            return False, "career_ad_expired"
        return True, "verified_company_site_ad"
    if kind == "verified_career_ad":
        source_domain = registered_domain(str(item.get("career_source_url") or ""))
        site_domain = registered_domain(site_url)
        if not site_publishable or not source_domain or source_domain != site_domain:
            return False, "career_link_not_verified"
        if portal := item.get("employer_portal"):
            from datetime import timedelta

            today = datetime.now(timezone.utc).date()
            listing = item.get("active_listing") or {}
            portal_url = str(item.get("career_link_url") or "")
            index = str(listing.get("source_url") or "")
            posting = parse_iso_date(item.get("published_at"))
            closing = parse_iso_date(item.get("valid_through"))
            valid = (
                all(address.startswith("https://") for address in (url, portal_url, index))
                and employer_portal_host(portal_url)
                and host == host_of(portal_url) == host_of(index)
                and _PORTAL_AD.fullmatch(urllib.parse.urlsplit(url).path)
                and portal.get("source_url") == item.get("career_source_url")
                and portal.get("linked_url") == portal_url
                and listing.get("advert_url") == url
                and item.get("source_url") == url
                and all(parse_iso_date(row.get("retrieved_at")) == today
                        and re.fullmatch(r"[a-f0-9]{64}", str(row.get("content_sha256") or ""))
                        for row in (item, listing, portal))
                and ((item.get("employer_org") in {org, *map(str, subunit_orgs or ())})
                     if item.get("employer_org") else _norm_text(item.get("employer_name")).casefold() == _norm_text(company_name).casefold())
                and posting and posting <= today
                and (closing >= today if closing else today - posting <= timedelta(days=30))
                and not _PORTAL_CLOSED.search(str(item.get("ad_text_excerpt") or ""))
            )
            return (True, "verified_employer_portal_ad") if valid else (False, "employer_portal_ad_unproven")
        public_board_hosts = {"boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com"}
        linked_html_board = host == "job-boards.eu.greenhouse.io" or (host.endswith(".teamtailor.com") and host not in {"app.teamtailor.com", "tt.teamtailor.com", "www.teamtailor.com"})
        if linked_html_board:
            link = str(item.get("career_link_url") or "")
            segments = path_segments(url)
            linked_segments = path_segments(link)
            if host_of(link) != host:
                return False, "career_board_mismatch"
            if host == "job-boards.eu.greenhouse.io":
                valid_path = len(segments) == 3 and segments[:1] == linked_segments[:1] and segments[1] == "jobs" and segments[2].isdigit()
            else:
                valid_path = len(segments) == 2 and segments[0] == "jobs" and bool(re.fullmatch(r"[0-9]+(?:-.+)?", segments[1]))
            if not valid_path:
                return False, "not_supported_career_ad"
        elif is_hub_url(url) or (registered_domain(url) != site_domain and not host.endswith(".myworkdayjobs.com") and host not in public_board_hosts):
            return False, "not_supported_career_ad"
        employer_org = str(item.get("employer_org") or "")
        if employer_org and employer_org not in {str(org), *(str(value) for value in subunit_orgs or ())}:
            return False, "career_employer_org_mismatch"
        employer_name = str(item.get("employer_name") or "")
        if host.endswith(".myworkdayjobs.com"):
            employer_name = re.sub(r"^\d{1,6}\s+", "", employer_name)
        if not employer_org and " ".join(employer_name.casefold().split()) != " ".join(company_name.casefold().split()):
            return False, "career_employer_name_mismatch"
        posted = parse_iso_date(item.get("published_at"))
        closes = parse_iso_date(item.get("valid_through"))
        today = datetime.now(timezone.utc).date()
        from .connectors.job_boards import board_endpoint
        listing = item.get("active_listing") or {}
        linked_endpoint = board_endpoint(str(item.get("career_link_url") or ""))
        live_listing = bool(
            isinstance(listing, dict) and linked_endpoint
            and listing.get("source_url") == linked_endpoint == board_endpoint(url)
            and listing.get("advert_url") == url
            and parse_iso_date(listing.get("retrieved_at")) == today
            and re.fullmatch(r"[0-9a-f]{64}", str(listing.get("content_sha256") or ""))
        )
        expired_or_future = (closes is not None and closes <= today) or (posted is not None and posted > today)
        if expired_or_future or not (live_listing or (posted and closes and posted <= today < closes)):
            return False, "career_ad_not_current"
        if not re.fullmatch(r"[0-9a-f]{64}", str(item.get("content_sha256") or "")):
            return False, "invalid_evidence_hash"
        return True, "verified_individual_career_ad"

    if kind == "nav_ad" or host == "arbeidsplassen.nav.no":
        if not _NAV_AD_RE.match(url.split("?")[0].split("#")[0]):
            return False, "nav_not_single_ad"
        emp_org = str(item.get("employer_org") or "")
        sub_set = {str(s) for s in (subunit_orgs or ()) if s}
        if not emp_org or not has_current_registered_nav_evidence(item):
            return False, "nav_current_registered_check_required"
        if emp_org != str(org) and emp_org not in sub_set:
            return False, "nav_employer_orgnr_mismatch"
        return True, "nav_single_ad_exact_orgnr" if emp_org == str(org) else "nav_single_ad_subunit_orgnr"

    if host == "finn.no" or host.endswith(".finn.no"):
        if "finnkode=" not in url and "/stilling/" not in url:
            return False, "finn_not_single_ad"
        emp_org = str(item.get("employer_org") or "")
        sub_set = {str(s) for s in (subunit_orgs or ()) if s}
        if emp_org:
            if emp_org != str(org) and emp_org not in sub_set:
                return False, "finn_employer_orgnr_mismatch"
            return True, "finn_single_ad_exact_orgnr"
        return False, "finn_employer_unverified"

    if is_hub_url(url):
        segs = path_segments(url)
        last_seg = segs[-1].casefold().strip() if segs else ""
        if kind == "jsonld_job" and len(segs) >= 2 and last_seg not in _PATH_HUB_TOKENS:
            pass
        else:
            return False, "hub_or_search_url"
    if not site_publishable:
        return False, "site_identity_not_verified"

    tokens = brand_tokens(company_name, site_url)
    site_dom = registered_domain(site_url) if site_url else ""
    if is_ats_host(host):
        if kind == "jsonld_job" and item.get("hiring_org_match"):
            return True, "jsonld_job_ats_org_match"
        if not ats_tenant_matches(url, tokens):
            return False, "ats_tenant_not_this_company"
        return True, "ats_single_ad_tenant_match"
    if site_dom and registered_domain(url) == site_dom:
        if kind == "jsonld_job" and item.get("hiring_org_match") is False:
            return False, "jsonld_other_employer"
        return True, "company_site_single_ad"
    return False, "foreign_domain_unverified"


# --------------------------------------------------------------------------- news

def validate_news_item(
    item: dict[str, Any],
    *,
    company_name: str,
    site_url: str = "",
    today: date | None = None,
    max_age_days: int = 3 * 365 + 31,
) -> tuple[bool, str]:
    """Return (ok, reason) for one news item."""
    url = _norm_text(item.get("url"))
    title = _norm_text(item.get("title"))
    if not url.startswith(("http://", "https://")):
        return False, "no_url"
    if is_recruitment_page_url(url) or is_recruitment_page_url(str(item.get("source_url") or "")):
        return False, "recruitment_page_not_news"
    if is_website_policy_page(url, title) or is_website_policy_page(str(item.get("source_url") or "")):
        return False, "website_policy_page_not_news"
    if len(title) < 8 or title.casefold() in GENERIC_NEWS_TITLES:
        return False, "generic_title"
    if re.search(
        r"^(?:hvordan|slik|how\s+(?:to|do\s+(?:i|you)))\s+(?:kan\s+(?:du|jeg)\s+|du\s+)?"
        r"(?:ettergå|sjekk(?:e|er)?|les(?:e|er)?|betal(?:e|er)?|forstå(?:r)?|finn(?:e|er)?|check|read|pay|understand|find)"
        r"\b.{0,38}\b(?:faktura\w*|invoice\w*|bill\b)", title, re.I,
    ):
        return False, "customer_help_article_not_news"
    if not item.get("content_sha256"):
        return False, "no_evidence_hash"
    host = host_of(url)
    site_dom = registered_domain(site_url) if site_url else ""
    is_company_site = bool(site_dom) and registered_domain(url) == site_dom
    if not is_company_site and any(bad in host for bad in NON_NEWS_HOSTS):
        return False, "non_news_host"
    lowered = f"{title} {url}".casefold()
    if any(tok in lowered for tok in ("offisiell registrering", "offisiell kunngj", "innsendt årsregnskap",
                                      "kunngjoring/hent_enhet", "regnskapsregisteret")):
        return False, "registry_notice_not_news"
    pub = parse_iso_date(item.get("published_at"))
    if pub is None:
        return False, "no_publication_date"
    ref = today or datetime.now(timezone.utc).date()
    if pub > ref:
        return False, "future_date"
    if (ref - pub).days > max_age_days:
        return False, "too_old"
    if item.get("verification") == "inline_newsroom":
        path = urllib.parse.urlsplit(url).path.casefold()
        if (is_company_site and item.get("name_in_article")
                and url.rstrip("/") == str(item.get("source_url") or "").rstrip("/")
                and any(token in path for token in ("nyhet", "news", "aktuelt", "pressemelding", "press"))):
            return True, "company_inline_newsroom_item"
        return False, "unverified_inline_newsroom"
    verification = str(item.get("verification") or "")
    if is_hub_url(url):
        return False, "hub_or_listing_url"
    if verification != "article_fetched":
        return False, "article_not_refetched"
    if not item.get("name_in_article"):
        return False, "company_not_named_in_article"
    return True, "article_verified"
