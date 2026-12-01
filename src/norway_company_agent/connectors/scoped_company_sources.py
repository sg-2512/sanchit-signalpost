"""Verify candidate Norwegian customer pages and company-issued press releases."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from urllib.parse import urlsplit

from ..evidence import utc_now
from ..verified_items import cision_release_channel, name_in_text, registered_domain, validate_news_item
from ..website import fetch_source_page, normalize_homepage, norwegian_presence_path


def _company_name_match(name: str, text: str) -> re.Match | None:
    tokens = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name))
    if len(tokens) < 2:
        return None
    return re.search(r"(?<!\w)" + r"[\W_]+".join(map(re.escape, tokens)) + r"(?!\w)", text, re.I)


def fetch_norwegian_presence(url: str, *, org: str, company: str, budget) -> dict | None:
    if not norwegian_presence_path(url) or not re.fullmatch(r"[0-9]{9}", org):
        return None
    page, error = fetch_source_page(url, budget=budget)
    if not page:
        return {"status": "blocked" if error and any(x in error for x in ("403", "robots_disallowed", "robots_access_denied")) else "source_error",
                "source_url": url, "note": error}
    if urlsplit(page["url"]).hostname != urlsplit(url).hostname:
        return None
    return assess_norwegian_presence(page, org=org, company=company)


def assess_norwegian_presence(page: dict, *, org: str, company: str) -> dict | None:
    scope = norwegian_presence_path(str(page.get("url") or ""))
    if not scope or not re.fullmatch(r"[0-9]{9}", org) or not re.fullmatch(r"[0-9a-f]{64}", str(page.get("content_sha256") or "")):
        return None
    text = unicodedata.normalize("NFKC", str(page.get("visible_text_excerpt") or page.get("main_text_excerpt") or ""))
    org_label = r"\b(?:organisasjons(?:nummer|nr\.?)|org\.?\s*nr\.?|reg\.?\s*nr\.?|trade register number)\s*[:.]?\s*"
    org_pattern = org_label + r"((?:\d[\s.\u00a0-]*){8}\d)(?!\d)"
    for match in re.finditer(org_pattern, text, re.I):
        if re.sub(r"\D", "", match[1]) != org:
            continue
        excerpt = text[max(0, match.start() - 240):match.end() + 240]
        company_match = _company_name_match(company, excerpt)
        if company_match:
            offset = max(0, match.start() - 240)
            between = text[min(offset + company_match.end(), match.end()):max(offset + company_match.start(), match.start())]
            if re.search(org_pattern, between, re.I):
                continue
            return {"status": "available", "source_url": page["url"], "content_sha256": page["content_sha256"],
                    "source_class": "company_site", "retrieved_at": page.get("retrieved_at") or utc_now(),
                    "literal_excerpt": excerpt[:500],
                    "newsroom_links": page.get("newsroom_links") or [],
                    "value": {"url": scope, "relationship": "norwegian_company_presence", "organisation_number": org}}
    return {"status": "ambiguous", "source_url": page["url"], "note": "Exact local legal name and number not captured together"}


def _registered_address_pattern(address: Mapping) -> re.Pattern | None:
    lines = address.get("adresse")
    post = str(address.get("postnummer") or "")
    if not isinstance(lines, list) or not lines or not re.fullmatch(r"\d{4}", post):
        return None
    street = unicodedata.normalize("NFKC", str(lines[0]))
    street_tokens = re.findall(r"[^\W_]+", street)
    if not any(token.isdigit() for token in street_tokens):
        return None
    street_patterns = [
        re.sub(r"(?:slien|slia)$", r"(?:slien|slia)",
               re.sub(r"(?:veien|vegen)$", r"(?:veien|vegen)", re.escape(token), flags=re.I), flags=re.I)
        for token in street_tokens
    ]
    street_pattern = r"[\W_]+".join(street_patterns)
    return re.compile(rf"(?<!\w){street_pattern}(?!\w)[\s,;·-]+{post}(?!\d)", re.I)


def _scoped_address_excerpt(page: dict, *, company: str, address: Mapping) -> str:
    """Find a company listing with its full registered street and postcode."""
    parts = urlsplit(page["url"]).path.strip("/").split("/")
    address_pattern = _registered_address_pattern(address)
    if not parts[0] or address_pattern is None:
        return ""
    forms = r"(?:AS|ASA|SA|DA|ANS|NUF|ENK|LTD|AB)"
    trading_name = re.sub(rf"\s+{forms}\s*$", "", company, flags=re.I)
    if trading_name == company:
        return ""

    def compact(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text.casefold()))

    name_words = re.findall(r"[^\W_]+", trading_name)
    labels = " ".join(str(page.get(key) or "") for key in ("title", "heading"))
    slug = compact(parts[-1])
    transliterated = trading_name.casefold().translate(str.maketrans({"å": "aa", "ø": "oe", "æ": "ae"}))
    # A trading name requires a dedicated page. A locality-only URL also
    # requires that locality in the page heading or title.
    dedicated = bool(len(name_words) >= 2 and slug and (
        slug in {compact(trading_name), compact(transliterated)}
        or (len(slug) >= 4 and slug == compact(name_words[-1]) and slug in compact(labels))
    ))
    merged_brand = "".join(name_words[:-1]) + " " + name_words[-1] if len(name_words) > 2 else trading_name

    def trading_match(text: str) -> re.Match | None:
        return _company_name_match(trading_name, text) or _company_name_match(merged_brand, text)

    def between_name_and_street(text: str) -> bool:
        return bool(re.fullmatch(r"[\s:;,.–—-]*(?:(?:besøksadresse|adresse|address)\s*:?\s*)?", text, re.I))

    for raw in (page.get("main_text_excerpt"), page.get("visible_text_excerpt")):
        text = unicodedata.normalize("NFKC", str(raw or ""))
        for found in address_pattern.finditer(text):
            preceding = text[max(0, found.start() - 120):found.start()]
            legal_match = _company_name_match(company, preceding)
            name_match = legal_match or (trading_match(preceding) if dedicated else None)
            if name_match and between_name_and_street(preceding[name_match.end():]):
                return preceding[name_match.start():] + found[0]
            if dedicated and not re.search(rf"\b{forms}\b", preceding):
                following = text[found.end():found.end() + 180]
                if match := trading_match(following):
                    return found[0] + following[:match.end()]
    return ""


def _registered_listing_excerpt(page: dict, *, declared: str, address: Mapping, registry: Mapping) -> str:
    """Corroborate an exact registry-listed listing URL using its business contacts."""
    declared_url = urlsplit(declared)
    page_url = urlsplit(page["url"])
    if (not declared_url.path.strip("/") or declared_url.path.rstrip("/") != page_url.path.rstrip("/")
            or declared_url.query != page_url.query or declared_url.hostname != page_url.hostname):
        return ""
    email = str(registry.get("epostadresse") or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return ""
    phones = [re.sub(r"\D", "", str(registry.get(key) or "")) for key in ("telefon", "mobil")]
    phones = [phone[-8:] for phone in phones if len(phone) == 8 or re.fullmatch(r"(?:00)?47\d{8}", phone)]
    pattern = _registered_address_pattern(address)
    if not phones or not pattern:
        return ""
    text = unicodedata.normalize("NFKC", str(page.get("visible_text_excerpt") or ""))
    for address_match in pattern.finditer(text):
        block = text[max(0, address_match.start() - 240):address_match.end() + 120]
        email_match = re.search(rf"(?<![\w.+-]){re.escape(email)}(?![\w+-]|\.[\w-])", block, re.I)
        phone_match = next((match for phone in phones if (match := re.search(
            r"(?<!\d)" + r"[\s.\-]*".join(phone) + r"(?!\d)", block,
        ))), None)
        if email_match and phone_match:
            return f"{phone_match[0]} … {email_match[0]} … {address_match[0]}"
    return ""


def _registered_branch_phone_excerpt(page: dict, *, company: str, registry: Mapping) -> str:
    """Corroborate a local company page with the branch name and registered phone."""
    from urllib.parse import unquote

    def tokens(text: str) -> list[str]:
        return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text.casefold()))

    name_words = tokens(company)
    if name_words and name_words[-1] in {"as", "asa", "sa", "ans", "da", "enk", "nuf"}:
        name_words.pop()
    if len(name_words) < 2 or len(name_words[-1]) < 5:
        return ""
    locality = name_words[-1]
    leaf = unquote(urlsplit(page["url"]).path.strip("/").rsplit("/", 1)[-1])
    if locality not in tokens(leaf) or locality not in tokens(str(page.get("heading") or page.get("title") or "")):
        return ""
    if len("".join(name_words[:-1])) < 5:
        return ""
    text = unicodedata.normalize("NFKC", str(page.get("visible_text_excerpt") or ""))
    brand_pattern = r"(?<!\w)" + r"[\s'’\-]*".join(map(re.escape, name_words[:-1])) + r"(?!\w)"
    named = re.search(rf"{brand_pattern}(?:[\W_]+\w+){{0,2}}[\W_]+{re.escape(locality)}(?!\w)", text, re.I)
    if not named:
        return ""
    for field in ("telefon", "mobil"):
        phone = re.sub(r"\D", "", str(registry.get(field) or ""))
        if len(phone) != 8 and not re.fullmatch(r"(?:00)?47\d{8}", phone):
            continue
        if match := re.search(r"(?<!\d)" + r"[\s.\-]*".join(phone[-8:]) + r"(?!\d)", text):
            return f"{named[0]} … {match[0]}"
    return ""


def assess_group_site_presence(
    page: dict, *, declared_url: str, org: str, company: str, address: Mapping | None = None,
    registry: Mapping | None = None,
) -> dict | None:
    """Recognize an exact legal entity on a page of its declared domain."""
    url = str(page.get("url") or "")
    digest = str(page.get("content_sha256") or "")
    try:
        declared = normalize_homepage(declared_url)
        declared_domain = registered_domain(declared)
    except (ValueError, TypeError):
        return None
    if (not declared_domain or not url.startswith("https://") or registered_domain(url) != declared_domain
            or not re.fullmatch(r"[0-9]{9}", org) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        return None
    text = unicodedata.normalize("NFKC", str(page.get("visible_text_excerpt") or page.get("main_text_excerpt") or ""))
    for heading in re.finditer(r"\b(?:our group companies|group companies|våre konsernselskaper|konsernets selskaper)\b", text, re.I):
        entry = text[heading.end():heading.end() + 700]
        name = _company_name_match(company, entry)
        if not name:
            continue
        digits = r"[\s.\-]*".join(org)
        number = re.match(rf"\s*(?:registration(?:\s+number)?|organisasjonsnummer|org\.?\s*nr\.?)\s*[:.]?\s*{digits}(?!\d)", entry[name.end():], re.I)
        if number:
            return {"status": "available", "source_url": url, "content_sha256": digest,
                    "source_class": "company_site", "retrieved_at": page.get("retrieved_at"),
                    "literal_excerpt": entry[name.start():name.end() + number.end()],
                    "value": {"url": url, "relationship": "legal_entity_on_group_domain", "organisation_number": org}}
    # A shared-domain billing section can identify several separate entities.
    # Match the short name attached to the exact number, not the first number in the block.
    short_name = re.sub(r"\s+(?:AS|ASA|SA|AB|LTD|NUF)$", "", company, flags=re.I).strip()
    if registry and str(registry.get("organisation_number") or registry.get("organisasjonsnummer")) == org and short_name != company:
        words = re.findall(r"[^\W_]+", short_name)
        if len(words) >= 2:
            short_pattern = r"[\W_]+".join(map(re.escape, words))
            digits = r"[\s.\-]*".join(org)
            for heading in re.finditer(r"\b(?:fakturaadresser?|fakturainformasjon|billing address|invoicing details)\b", text, re.I):
                block = text[heading.end():heading.end() + 300]
                number = re.search(rf"\b(?:org\.?\s*(?:nr\.?|nummer)|organisasjonsnummer)\s*{short_pattern}\s*[:.]?\s*{digits}(?!\d)", block, re.I)
                other_number = re.search(r"\b(?:org\.?\s*(?:nr\.?|nummer)|organisasjonsnummer)\s+[^\d]{1,38}(?:\d[\s.\-]*){8}\d", block[:number.start()], re.I) if number else None
                if number and other_number and _company_name_match(company, block[:number.end()]):
                    return {"status": "available", "source_url": url, "content_sha256": digest,
                            "source_class": "company_site", "retrieved_at": page.get("retrieved_at"),
                            "shared_billing": True,
                            "literal_excerpt": block[:number.end()].strip(),
                            "value": {"url": url, "relationship": "legal_entity_on_group_domain", "organisation_number": org}}
    excerpt = _scoped_address_excerpt(page, company=company, address=address or {})
    registry_org = str((registry or {}).get("organisation_number") or (registry or {}).get("organisasjonsnummer") or "")
    if not excerpt and registry and declared and registry_org == org:
        excerpt = (_registered_listing_excerpt(page, declared=declared, address=address or {}, registry=registry)
                   or _registered_branch_phone_excerpt(page, company=company, registry=registry))
    if excerpt:
        return {"status": "available", "source_url": url, "content_sha256": digest,
                "source_class": "company_site", "retrieved_at": page.get("retrieved_at"),
                "literal_excerpt": excerpt, "value": {
                    "url": url, "relationship": "local_company_listing_on_shared_domain", "organisation_number": org,
                }}
    return None


def fetch_scoped_newsroom(url: str, *, scope: str, org: str, company: str, budget) -> list[dict]:
    def in_scope(candidate: str) -> bool:
        parsed = urlsplit(candidate)
        anchor = urlsplit(scope)
        return parsed.scheme == "https" and parsed.netloc == anchor.netloc and parsed.path.startswith(anchor.path)

    if not in_scope(url):
        return []
    hub, _ = fetch_source_page(url, budget=budget)
    if not hub or not in_scope(hub["url"]):
        return []
    observations = []
    checked = set()
    ordered = sorted(hub.get("news_items") or [], key=lambda item: bool(
        _company_name_match(company, str(item.get("excerpt") or item.get("title") or ""))), reverse=True)
    for item in ordered:
        link = str(item.get("url") or "")
        if link in checked or link.rstrip("/") == hub["url"].rstrip("/") or not in_scope(link):
            continue
        if len(checked) >= 3:
            break
        checked.add(link)
        page, _ = fetch_source_page(link, budget=budget)
        if not page or not in_scope(page["url"]):
            continue
        body = str(page.get("main_text_excerpt") or "")
        exact = _company_name_match(company, body)
        title = str(page.get("heading") or page.get("title") or "")
        digest = page.get("content_sha256")
        published = page.get("article_publication_date")
        article = {"url": page["url"], "title": title, "published_at": published, "content_sha256": digest,
                   "verification": "article_fetched", "name_in_article": bool(exact)}
        if not exact or not validate_news_item(article, company_name=company, site_url=scope)[0]:
            continue
        excerpt = body[max(0, exact.start() - 100):exact.end() + 180]
        observations.append({
            "id": f"scoped-news-{org}-{digest[:16]}", "organisation_number": org,
            "platform": "news", "signal_type": "dated_news", "source_url": page["url"], "article_url": page["url"],
            "retrieved_at": utc_now(), "published_at": published, "content_sha256": digest,
            "exact_entity": True, "identity_proof": [{"type": "exact_legal_name_in_first_party_article", "name": exact[0]}],
            "name_in_article": True, "verification": "article_fetched", "rights_status": "approved",
            "acquisition_mode": "permitted_public_page", "source_class": "company_site",
            "strategy": "scoped_first_party_news", "text": title, "literal_excerpt": excerpt, "evidence_span": excerpt,
            "metrics": {"title": title, "url": page["url"]},
        })
    return observations


def fetch_company_press_release(url: str, *, org: str, company: str, budget) -> dict | None:
    channel = cision_release_channel(url)
    channel_tokens = channel.split("-") if channel else []
    company_tokens = re.findall(r"[^\W_]+", company.casefold())
    if len(channel_tokens) < 2 or not set(channel_tokens[:2]).issubset(company_tokens):
        return None
    page, _ = fetch_source_page(url, budget=budget)
    if not page or cision_release_channel(page["url"]) != channel:
        return None
    body = unicodedata.normalize("NFKC", str(page.get("main_text_excerpt") or ""))
    visible = unicodedata.normalize("NFKC", str(page.get("visible_text_excerpt") or ""))
    exact_name = _company_name_match(company, body) or _company_name_match(company, visible)
    if not exact_name or not name_in_text(company, body[:1500]):
        return None
    canonical = page["url"].rstrip("/")
    editorial = next((item for item in (page.get("news_items") or [])
                      if item.get("published_at") and str(item.get("source_url") or "").rstrip("/") == canonical), None)
    if not editorial:
        return None
    published = str(editorial["published_at"])[:10]
    digest = page["content_sha256"]
    title = editorial["title"]
    excerpt = body[:280]
    item = {"url": canonical, "source_url": canonical, "title": title, "published_at": published,
            "content_sha256": digest, "verification": "article_fetched", "name_in_article": True}
    if not validate_news_item(item, company_name=company)[0]:
        return None
    return {"id": f"press-cision-{org}-{canonical.rsplit(',c', 1)[-1]}", "organisation_number": org,
            "platform": "news", "signal_type": "dated_news", "source_url": canonical, "article_url": canonical,
            "retrieved_at": utc_now(), "published_at": published, "content_sha256": digest,
            "exact_entity": True, "identity_proof": [{"type": "company_issued_release", "name": exact_name.group(),
                "publisher_channel": channel}], "name_in_article": True, "verification": "article_fetched",
            "rights_status": "approved", "acquisition_mode": "permitted_public_page",
            "source_class": "company_press_release", "strategy": "cision_company_press_release",
            "text": title, "evidence_span": excerpt, "literal_excerpt": excerpt,
            "metrics": {"title": title, "url": canonical, "content_class": "press_release_distribution"}}
