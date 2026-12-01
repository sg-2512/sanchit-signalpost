from __future__ import annotations

import json
import re
import unicodedata
import urllib.parse
from typing import Any
import tldextract

from .verified_items import name_in_text, registered_domain


_TLD_EXTRACT = tldextract.TLDExtract(cache_dir=False, suffix_list_urls=())


LEGAL_AND_GENERIC = {
    "as", "asa", "ans", "da", "enk", "iks", "sa", "sam", "sti", "stiftelsen",
    "nuf", "ab", "b", "v", "limited", "ltd", "inc", "plc", "the", "og", "and",
}
GEOGRAPHIC_TOKENS = {"norway", "norge", "nordic", "scandinavia", "norden"}
GENERIC_INDUSTRY_WORDS = {
    "forsikring", "holding", "invest", "eiendom", "gruppen", "consulting",
    "drift", "bygg", "service", "regnskap", "advokat", "revisjon", "transport",
    "teknologi", "utvikling", "partner", "handel", "salg", "industri",
}


def _tokens(value: Any) -> list[str]:
    text = str(value or "").translate(str.maketrans({"ø": "o", "Ø": "O", "å": "a", "Å": "A", "æ": "ae", "Æ": "AE"}))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return [token for token in re.findall(r"[a-z0-9]+", text) if token not in LEGAL_AND_GENERIC and len(token) > 1]


def _structured_names(value: Any) -> list[str]:
    names: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"name", "legalName", "alternateName"} and isinstance(child, str):
                names.append(child)
            else:
                names.extend(_structured_names(child))
    elif isinstance(value, list):
        for child in value:
            names.extend(_structured_names(child))
    return names


def assess_website_identity(profile: dict[str, Any]) -> dict[str, Any]:
    website = profile.get("evidence", {}).get("website", {})
    value = website.get("value") or {}
    core = _tokens(profile.get("name"))
    final_url = value.get("final_url") or website.get("source_url") or ""
    hostname = urllib.parse.urlparse(final_url).hostname or ""
    structured_names = _structured_names(value.get("structured_organisations") or [])
    rendered = value.get("js_fallback") or {}
    homepage_identity_parts = [
        value.get("title"), value.get("description"), value.get("identity_text_excerpt"), hostname, *structured_names,
        rendered.get("title"),
    ]
    candidate_parts = [
        *homepage_identity_parts, value.get("main_text_excerpt"),
        *[page.get("title") for page in value.get("pages", [])],
        *[page.get("main_text_excerpt") for page in value.get("pages", [])],
        *[page.get("identity_text_excerpt") for page in value.get("pages", [])],
    ]
    candidate_parts.append(rendered.get("main_text_excerpt"))
    candidate_text = " ".join(str(part or "") for part in candidate_parts)
    homepage_candidate_text = " ".join(str(part or "") for part in [*homepage_identity_parts, value.get("main_text_excerpt"), rendered.get("main_text_excerpt")])
    normalized_candidate_text = " ".join(_tokens(candidate_text))
    candidate_tokens = set(_tokens(candidate_text))
    org_digits = re.sub(r"\D", "", str(profile.get("organisation_number") or ""))
    compact_candidate = re.sub(r"\D", "", candidate_text)
    compact_homepage_candidate = re.sub(r"\D", "", homepage_candidate_text)
    overlap = sorted(set(core) & candidate_tokens)
    ratio = len(overlap) / len(set(core)) if core else 0.0
    reasons = []
    parked_markers = (
        "domain is for sale", "domain for sale", "hugedomains", "parked at", "miss hosting",
        "her flytter snart en ny gjest", "has been informing visitors",
        "find the best information and most relevant links on all topics related to",
        "buy this domain", "kjøp dette domenet", "domenet er til salgs",
        "this domain is parked", "under construction / sedo", "sedo domain parking",
        "domeneshop parkering", "parkert hos domeneshop", "dan.com",
        "the sponsored listings displayed above", "related searches", "is parked free",
        "velkommen til vårt nye nettsted", "siden er under konstruksjon",
    )
    normalized_raw = unicodedata.normalize("NFKD", candidate_text).encode("ascii", "ignore").decode().casefold()
    homepage_token_sets = [set(_tokens(part)) for part in homepage_identity_parts if part]
    combined_homepage_tokens = set(_tokens(" ".join(str(part or "") for part in homepage_identity_parts if part)))
    exact_homepage_name = bool(
        core and (
            any(set(core).issubset(tokens) for tokens in homepage_token_sets)
            or (len(core) >= 2 and set(core).issubset(combined_homepage_tokens))
        )
    )
    # A short legal name can also be a product/brand.  If the captured site
    # identifies a *different* legal company, preserve the useful relationship
    # but do not call the site the exact legal entity's website merely because
    # the brand token appears (for example, a product site hosted by its parent).
    legal_name_norm = " ".join(_tokens(profile.get("name")))
    candidate_legal_entities = {
        " ".join(_tokens(match))
        for match in re.findall(
            r"(?:[A-Za-zÃ†Ã˜Ã…Ã¦Ã¸Ã¥][A-Za-zÃ†Ã˜Ã…Ã¦Ã¸Ã¥&.'’ -]{1,80})\s+(?:AS|ASA|ANS|DA|ENK|NUF)\b",
            candidate_text,
            re.I,
        )
    }
    candidate_legal_entities.discard("")
    mentions_target_legal_entity = bool(legal_name_norm and legal_name_norm in candidate_legal_entities)
    other_legal_entities = sorted(entity for entity in candidate_legal_entities if entity != legal_name_norm)
    substantive_homepage = len(str(value.get("main_text_excerpt") or "").strip()) >= 50 or len(str(value.get("title") or "").strip()) >= 15
    is_business_sports_club = bool(re.search(r"(?:^|\s)B\.?\s*I\.?\s*L\.?(?:\s|$)", str(profile.get("name") or ""), re.I))

    # Sovereign registry official management portal recognition (e.g. housing co-ops c/o BORI BBL -> bori.no)
    reg_val = (profile.get("evidence", {}).get("registry_live") or {}).get("value") or (profile.get("evidence", {}).get("registry") or {}).get("value") or {}
    addr_val = profile.get("address") or reg_val.get("forretningsadresse") or {}
    raw_addr = addr_val.get("adresse") if isinstance(addr_val, dict) else (reg_val.get("forretningsadresse.adresse") or reg_val.get("postadresse.adresse") or "")
    if not raw_addr:
        raw_addr = reg_val.get("forretningsadresse.adresse") or reg_val.get("postadresse.adresse") or ""
    addr_text = " ".join(raw_addr) if isinstance(raw_addr, list) else str(raw_addr or "")
    post_val = reg_val.get("postadresse") or {}
    post_raw = post_val.get("adresse") if isinstance(post_val, dict) else (reg_val.get("postadresse.adresse") or "")
    post_text = " ".join(post_raw) if isinstance(post_raw, list) else str(post_raw or "")
    combined_addr_text = f"{addr_text} {post_text}"
    co_match = re.search(r"\bc/o\s+([a-zA-Z0-9æøåÆØÅ]+)", combined_addr_text, re.I)
    co_manager = co_match.group(1).lower() if co_match else ""
    email_val = str(reg_val.get("epostadresse") or profile.get("email") or "")
    email_domain = email_val.split("@")[1].lower() if "@" in email_val else ""
    org_form = str(profile.get("legal_form") or reg_val.get("organisasjonsform.kode") or (reg_val.get("organisasjonsform") or {}).get("kode") or "").upper()
    is_business_sports_club = is_business_sports_club and org_form not in {"AS", "ASA", "ANS", "DA", "ENK", "NUF"}
    is_co_op = org_form in {"SAM", "BRL", "BOL", "BA", "SA", "ESEK"}

    reg_hjemmeside = str(reg_val.get("hjemmeside") or profile.get("website") or "").lower()
    clean_reg_host = reg_hjemmeside.replace("https://", "").replace("http://", "").split("/")[0].replace("www.", "")
    clean_cand_host = hostname.lower().replace("www.", "")
    is_declared_hjemmeside = bool(clean_reg_host and clean_cand_host and clean_reg_host == clean_cand_host)

    known_bbl_managers = ("bori", "obos", "usbl", "tobb", "vestbo", "bonord", "nobl", "kobbl", "gbl", "sobo", "bbl")
    is_known_bbl = any(bbl in clean_cand_host or bbl in clean_reg_host for bbl in known_bbl_managers)

    is_error_or_login_url = any(
        err in final_url.lower() for err in ("error=true", "login_required", "/login", "/logg-inn")
    )

    domain_sld = clean_cand_host.split(".")[0] if "." in clean_cand_host else clean_cand_host
    domain_sld_alnum = re.sub(r"[^a-z0-9]", "", domain_sld)
    core_compact = "".join(core)
    brand_tokens = [t for t in core if t not in GENERIC_INDUSTRY_WORDS and t not in GEOGRAPHIC_TOKENS]
    non_brand_tokens = [t for t in core if t in GENERIC_INDUSTRY_WORDS or t in GEOGRAPHIC_TOKENS]
    acronym = "".join(t[0] for t in core) if len(core) >= 3 else ""

    # Brand Bridge: Trademark registered with Patentstyret (Route 9 Leader & Brand Bridge)
    patent_brands = []
    for pat in (profile.get("patents") or []):
        p_title = pat.get("title")
        if p_title and len(p_title) >= 3:
            p_toks = _tokens(p_title)
            if p_toks:
                patent_brands.append((p_toks, "".join(p_toks), re.sub(r"[^a-z0-9]", "", "".join(p_toks))))

    trademark_brand_match = False
    for p_toks, p_compact, p_alnum in patent_brands:
        if p_alnum and domain_sld_alnum == p_alnum and any(set(p_toks).issubset(tokens) for tokens in homepage_token_sets):
            trademark_brand_match = True
            break
        elif p_alnum and p_alnum in domain_sld_alnum and len(p_alnum) >= 4:
            if set(p_toks).issubset(combined_homepage_tokens) or (org_digits and org_digits in compact_candidate):
                trademark_brand_match = True
                break

    if any(marker in normalized_raw for marker in parked_markers):
        score = 0.1
        reasons.append("captured page is a parked, for-sale, or generic hosting placeholder")
    elif is_error_or_login_url:
        score = 0.2
        reasons.append("captured URL redirected to an authentication error or login wall")
    elif is_business_sports_club and "bedriftsidrett" not in normalized_candidate_text and "b i l" not in normalized_candidate_text:
        score = 0.3
        reasons.append("business sports-club entity points to the operating company's site without club evidence")
    elif org_digits and (
        org_digits in compact_homepage_candidate
        or (org_digits in compact_candidate and core_compact and domain_sld_alnum == core_compact)
    ):
        score = 1.0
        reasons.append("exact organisation number appears in homepage identity evidence")
    elif trademark_brand_match and substantive_homepage:
        score = 0.95
        reasons.append("verified registered trademark from Patentstyret matches website domain and homepage branding")
    elif len(core) >= 2 and exact_homepage_name:
        score = 0.95
        reasons.append("all normalized legal-name tokens appear together in homepage identity evidence")
    elif is_declared_hjemmeside and substantive_homepage and len(core) >= 2 and ratio >= 0.99:
        score = 0.95
        reasons.append("all normalized legal-name tokens appear on declared registry website")
    elif is_declared_hjemmeside and len(core) == 1 and core_compact and domain_sld_alnum == core_compact and substantive_homepage:
        score = 0.94
        reasons.append("declared registry homepage domain SLD matches single legal-name token")
    elif len(core) == 1 and exact_homepage_name and substantive_homepage and not other_legal_entities:
        score = 0.95
        reasons.append("single distinctive legal-name token appears in homepage identity evidence with substantive content")
    elif len(core) == 1 and exact_homepage_name and substantive_homepage and other_legal_entities:
        score = 0.75
        reasons.append("brand token appears on a site that identifies another legal entity; preserve as related brand, not exact legal website")
    elif is_declared_hjemmeside and len(core) >= 2 and core_compact and domain_sld_alnum == core_compact:
        score = 0.94
        reasons.append("declared registry homepage domain SLD matches concatenated legal-name tokens")
    elif (
        is_declared_hjemmeside
        and substantive_homepage
        and brand_tokens
        and non_brand_tokens
        and domain_sld_alnum == "".join(brand_tokens)
        and any(set(brand_tokens).issubset(tokens) for tokens in homepage_token_sets)
    ):
        score = 0.93
        reasons.append("declared registry homepage domain SLD and homepage match distinctive brand token")
    elif (
        is_declared_hjemmeside
        and substantive_homepage
        and len(core) >= 3
        and domain_sld_alnum == acronym
        and set(core).issubset(candidate_tokens)
    ):
        score = 0.93
        reasons.append("declared registry homepage acronym domain contains all legal-name tokens on site")
    elif (
        is_co_op
        and is_known_bbl
        and is_declared_hjemmeside
        and substantive_homepage
        and not is_error_or_login_url
        and "minside." not in clean_cand_host
    ):
        score = 0.91
        reasons.append("official registry declares verified BBL housing manager portal for co-op entity")
    elif ratio >= 0.75 and len(overlap) >= 2:
        score = 0.85
        reasons.append("most legal-name tokens appear, but exact identity is incomplete")
    elif ratio >= 0.5 and len(overlap) >= 2:
        score = 0.65
        reasons.append("partial legal-name overlap only")
    else:
        score = 0.3
        reasons.append("registry-linked URL lacks strong exact-entity identity evidence")
    is_group_parent = False
    if other_legal_entities:
        for other_ent in other_legal_entities:
            other_toks = set(_tokens(other_ent))
            shared_brand = set(brand_tokens or core) & other_toks
            has_group_word = any(w in other_toks or w in candidate_text.lower() for w in ("holding", "group", "gruppen", "konsern", "morforetak"))
            if shared_brand and has_group_word:
                is_group_parent = True
                break
    if not is_group_parent and any(marker in candidate_text.lower() for marker in ("del av konsernet", "konsernselskap", "et selskap i", "a subsidiary of")):
        is_group_parent = True

    # Zero-tolerance: if a different 9-digit org number is detected in page evidence
    # but does not match the target org number, force not publishable.
    if org_digits and len(org_digits) == 9:
        # Extract any 9-digit org-like numbers from the candidate text
        found_orgs = set(re.findall(r"\b\d{9}\b", candidate_text))
        if found_orgs and org_digits not in found_orgs:
            score = 0.0
            reasons.append(f"different 9-digit organisation number found in page evidence ({sorted(found_orgs)}) but target {org_digits} not present")
            status = "related_or_uncertain"
            relationship = "unrelated_or_confuser"
            return {
                "status": status,
                "score": score,
                "publishable": False,
                "legal_name_tokens": core,
                "matched_tokens": overlap,
                "relationship": relationship,
                "identified_legal_entities": other_legal_entities,
                "target_legal_entity_mentioned": mentions_target_legal_entity,
                "reasons": reasons,
                "method": "deterministic_name_org_evidence_v2",
            }

    if score >= 0.9:
        if is_co_op and is_known_bbl:
            relationship = "housing_management_portal"
        else:
            relationship = "exact_legal_entity"
    elif is_group_parent:
        relationship = "corporate_group_parent"
    elif is_co_op and is_known_bbl:
        relationship = "housing_management_portal"
    elif exact_homepage_name and other_legal_entities:
        relationship = "public_brand_or_related_entity"
    elif other_legal_entities and score < 0.5:
        relationship = "unrelated_or_confuser"
    else:
        relationship = "ambiguous_or_unproven"

    status = "exact" if score >= 0.9 else "review" if score >= 0.8 else "related_or_uncertain"
    return {
        "status": status,
        "score": score,
        "publishable": status == "exact",
        "legal_name_tokens": core,
        "matched_tokens": overlap,
        "relationship": relationship,
        "identified_legal_entities": other_legal_entities,
        "target_legal_entity_mentioned": mentions_target_legal_entity,
        "reasons": reasons,
        "method": "deterministic_name_org_evidence_v2",
    }


def assess_social_identity(profile: dict[str, Any], link: dict[str, str]) -> dict[str, Any]:
    core = _tokens(profile.get("name"))
    parsed = urllib.parse.urlparse(link.get("url") or "")
    path = parsed.path.strip("/")
    handle_text = urllib.parse.unquote(path)
    handle_tokens = _tokens(handle_text)
    handle_compact = "".join(handle_tokens)

    # Generic platform endpoints to reject
    generic_paths = {
        "share", "sharer", "sharer.php", "intent", "tweet", "login", "home",
        "policies", "privacy", "terms", "help", "about", "search", "explore",
        "watch", "feed", "groups", "hashtag", "pages", "events", "jobs",
    }
    first_segment = path.split("/")[0].casefold() if path else ""
    if first_segment in generic_paths or not handle_compact:
        return {
            **link,
            "identity_score": 0.1,
            "publishable": False,
            "matched_tokens": [],
            "reason": "social link points to generic platform page or share dialog",
            "method": "deterministic_social_handle_identity_v2",
        }

    matched = [token for token in core if token in handle_compact]
    core_compact = "".join(core)
    ratio = len(set(matched)) / len(set(core)) if core else 0.0

    has_geo_token = any(token in GEOGRAPHIC_TOKENS for token in core)
    brand_tokens = [t for t in core if t not in GENERIC_INDUSTRY_WORDS and len(t) >= 4]

    # Domain SLD matching (e.g. g3i.no -> g3i in instagram.com/g3i.no)
    website_url = str(profile.get("website") or (profile.get("evidence", {}).get("website", {}).get("value") or {}).get("final_url") or "")
    web_host = urllib.parse.urlparse(website_url).hostname or ""
    web_clean = web_host.lower().removeprefix("www.")
    domain_sld = web_clean.split(".")[0] if "." in web_clean else web_clean
    domain_match = bool(
        domain_sld
        and len(domain_sld) >= 3
        and domain_sld not in GENERIC_INDUSTRY_WORDS
        and domain_sld not in LEGAL_AND_GENERIC
        and domain_sld in handle_compact
    )

    patents_brands = []
    for pat in (profile.get("patents") or []):
        p_title = pat.get("title")
        if p_title and len(p_title) >= 3:
            p_toks = _tokens(p_title)
            if p_toks:
                patents_brands.append(re.sub(r"[^a-z0-9]", "", "".join(p_toks)))

    trademark_social_match = any(tb in handle_compact for tb in patents_brands if len(tb) >= 4)

    if core_compact and core_compact in handle_compact:
        score = 0.98
        reason = "normalized legal-name sequence appears in the social handle"
    elif trademark_social_match:
        score = 0.96
        reason = "verified registered trademark from Patentstyret appears in the social handle"
    elif len(core) == 1 and matched:
        score = 0.95
        reason = "single distinctive legal-name token appears in the social handle"
    elif domain_match:
        score = 0.95
        reason = "verified company website domain SLD appears in the social handle"
    elif not has_geo_token and brand_tokens and all(bt in handle_compact for bt in brand_tokens):
        score = 0.94
        reason = "distinctive brand name appears in social handle for entity with generic industry descriptor"
    elif ratio >= 0.75 and len(set(matched)) >= 2:
        score = 0.9
        reason = "most legal-name tokens appear in the social handle"
    else:
        score = 0.3
        reason = "social handle lacks strong exact-entity name evidence"
    return {
        **link,
        "identity_score": score,
        "publishable": score >= 0.9,
        "matched_tokens": matched,
        "reason": reason,
        "method": "deterministic_social_handle_identity_v2",
    }


def verified_site_social_links(profile: dict[str, Any]) -> list[dict[str, str]]:
    from .website import normalize_social_url

    website = (profile.get("evidence") or {}).get("website") or {}
    value = website.get("value") or {}
    site_url = published_website_url(website)
    if not site_url or not website.get("retrieved_at"):
        return []
    site = urllib.parse.urlsplit(site_url)
    site_host = (site.hostname or "").removeprefix("www.")
    domain = _TLD_EXTRACT(site_host).domain
    name = "".join(_tokens(profile.get("name")))
    handles = {name, "".join(_tokens(domain))}
    handles.discard("")
    snapshots = {(website.get("source_url"), website.get("content_sha256"))}
    snapshots.add((site_url, website.get("content_sha256")))
    snapshots.update((p.get("url"), p.get("content_sha256")) for p in value.get("pages") or [])
    accepted = {}
    for link in value.get("discovered_social_links") or value.get("social_links") or []:
        source_url = str(link.get("source_url") or "")
        digest = str(link.get("content_sha256") or "")
        if (source_url, digest) not in snapshots or not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        source = urllib.parse.urlsplit(source_url)
        if (source.hostname or "").removeprefix("www.") != site_host:
            continue
        raw_url = str(link.get("url") or "")
        normalized = normalize_social_url(raw_url)
        if not normalized:
            continue
        platform, url = normalized["platform"], normalized["url"]
        parts = urllib.parse.urlsplit(url).path.strip("/").split("/")
        if len(parts) != 1 and not (len(parts) == 2 and (
            (platform == "facebook" and parts[0] == "p") or
            (platform == "linkedin" and parts[0] == "company") or
            (platform == "youtube" and parts[0] in {"c", "user"})
        )):
            continue
        handle = urllib.parse.unquote(parts[-1]).removeprefix("@")
        if platform == "facebook":
            if len(parts) == 2:
                handle = re.sub(r"-\d{5,}$", "", handle)
            if handle.removeprefix("www.") == site_host:
                handle = domain
        if len(name) < 3 or "".join(_tokens(handle)) not in handles:
            continue
        accepted[url] = {
            "platform": platform, "url": url, "source_url": source_url,
            "content_sha256": digest, "retrieved_at": website["retrieved_at"],
            "relationship_scope": "verified_company_site_link",
        }
    return list(accepted.values())


def _declared_operator_conflict(profile: dict[str, Any], value: dict[str, Any]) -> dict[str, str] | None:
    """Find a different legal entity explicitly acting as operator on a legal page."""
    target = str(profile.get("name") or "")
    if not target:
        return None
    declaration = re.compile(
        r"^[ \t-]*([^\W\d_][\w.'& -]{0,95}?\s+(?:AS|ASA|AB|LTD|LIMITED|INC\.?))"
        r"\s*\([^\n)]{0,100}\b(?:we|our|us|vi|oss)\b[^\n)]{0,100}\)"
        r"\s+(?:operates|provides|driver|drifter)\b[^\n.]*",
        re.IGNORECASE | re.MULTILINE,
    )
    def normalize(name: str) -> list[str]:
        return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold())

    site_url = str(value.get("final_url") or "")
    site_host = (urllib.parse.urlsplit(site_url).hostname or "").removeprefix("www.")
    for page in (value, *(value.get("pages") or [])):
        url = str(page.get("url") or page.get("final_url") or "")
        parsed = urllib.parse.urlsplit(url)
        if not site_host or (parsed.hostname or "").removeprefix("www.") != site_host:
            continue
        if not re.search(r"(?:^|/)(?:privacy|personvern|terms|vilkår|vilkar|legal)(?:[-./]|$)", parsed.path, re.I):
            continue
        digest = str(page.get("content_sha256") or "")
        if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            continue
        for match in declaration.finditer(str(page.get("main_text_excerpt") or "")):
            operator = match.group(1).strip()
            if normalize(operator) != normalize(target):
                return {"operator": operator, "source_url": url, "content_sha256": digest,
                        "claim_span": match.group(0).strip()[:300]}
    return None


def published_website_url(record: dict[str, Any], fallback: str | None = None) -> str | None:
    value = record.get("value") or {}
    if (record.get("status") != "available" or not (value.get("identity_assessment") or {}).get("publishable")
            or not re.fullmatch(r"[a-fA-F0-9]{64}", str(record.get("content_sha256") or ""))):
        return None
    url = str(value.get("final_url") or record.get("source_url") or fallback or "")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    return url if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password else None


def _registry_site_operator_declaration(profile: dict[str, Any], value: dict[str, Any]) -> dict[str, str] | None:
    """Find an exact controller declaration in a registry-declared site's legal text."""
    org = str(profile.get("organisation_number") or "")
    names = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", str(profile.get("name") or "")))
    registry = (profile.get("evidence") or {}).get("registry_live") or {}
    declared = str((registry.get("value") or {}).get("website") or "")
    domain = registered_domain(str(value.get("final_url") or ""))
    if (len(names) < 2 or not re.fullmatch(r"\d{9}", org) or not domain or registry.get("status") != "available"
            or registered_domain(declared if "://" in declared else "https://" + declared) != domain):
        return None
    legal_name = r"[\W_]+".join(map(re.escape, names))
    org_number = r"[\s.\u00a0-]*".join(org)
    declaration = re.compile(
        rf"\b{legal_name}\s*\(\s*(?:reg(?:istration)?\.?\s*(?:no\.?|nr\.?|number)?|org\.?\s*(?:nr\.?|nummer)|organisasjonsnummer)"
        rf"\s*[:.]?\s*{org_number}\s*\)\s*(?:we|vi|operates|driver|is the data controller|er behandlingsansvarlig)\b",
        re.I,
    )
    for page in value.get("pages") or []:
        url = str(page.get("url") or "")
        digest = str(page.get("content_sha256") or "")
        if (registered_domain(url) != domain or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not re.search(r"/(?:privacy|personvern|terms|legal|vilkar)(?:[-./]|$)", urllib.parse.urlsplit(url).path, re.I)):
            continue
        text = unicodedata.normalize("NFKC", str(page.get("visible_text_excerpt") or page.get("main_text_excerpt") or ""))
        match = declaration.search(text)
        if match:
            return {"source_url": url, "content_sha256": digest, "literal_excerpt": match[0]}
    return None


def _has_legal_operator_proof(profile: dict[str, Any], value: dict[str, Any]) -> bool:
    """Require an on-site operator identifier without dropping legal-name tokens."""
    org = str(profile.get("organisation_number") or "")
    legal_name = str(profile.get("name") or "")

    def words(text: str) -> list[str]:
        return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold())

    legal_words = words(legal_name)
    if not re.fullmatch(r"\d{9}", org) or len(legal_words) < 2:
        return False
    legal_pattern = r"(?<!\w)" + r"[\W_]+".join(re.escape(word) for word in legal_words) + r"(?!\w)"
    landing_path = urllib.parse.urlsplit(str(value.get("final_url") or "")).path.strip("/")
    # A named listing on a shared site can carry the store name in its title.
    operator_title = str(value.get("title") or "") if landing_path.casefold() in {"", "no", "nb", "nn", "en", "en-us", "en-gb"} else ""
    pages = [value, *(value.get("pages") or [])]
    explicit_orgs = set()
    name_match = False
    for index, page in enumerate(pages):
        identity_text = str(page.get("identity_text_excerpt") or "")
        for match in re.finditer(
            r"\b(?:org\.?\s*(?:nr\.?|nummer|no\.?|(?=:))|organisasjonsnummer|foretaks\s*(?:nr\.?|nummer)|organi[sz]ation\s+number|reg(?:istration)?\.?\s*(?:no\.?|number)|VAT\s*(?:no\.?|number)|MVA|EHF[ -]faktura\s*:\s*ELMA)\s*[:.]?\s*(?:NO\s*)?((?:\d[\s.\u00a0-]*){8}\d)(?!\d)",
            identity_text,
            re.I,
        ):
            explicit_orgs.add(re.sub(r"\D", "", match.group(1)))
        for match in re.finditer(r"(?<!\w)(?:NO\s*)?((?:\d[\s.\u00a0-]*){8}\d)\s*MVA\b", identity_text, re.I):
            explicit_orgs.add(re.sub(r"\D", "", match.group(1)))
        for text in (operator_title if index == 0 else "", identity_text):
            normalized = unicodedata.normalize("NFKC", text).casefold()
            name_match |= bool(re.search(legal_pattern, normalized))
        if index == 0:
            for operator in page.get("structured_organisations") or []:
                name_match |= words(str(operator.get("legalName") or operator.get("name") or "")) == legal_words
    if explicit_orgs:
        return explicit_orgs == {org}
    if name_match:
        return True

    # Some sites use a trading name rather than the legal suffix. Accept a
    # registry-declared domain only when independent page content corroborates
    # the registered email domain and the exact street plus postal code.
    live_rec = (profile.get("evidence") or {}).get("registry_live") or {}
    reg = live_rec.get("value") or {}
    if live_rec.get("status") != "available" or not isinstance(reg, dict):
        return False
    final_host = (urllib.parse.urlsplit(str(value.get("final_url") or "")).hostname or "").lower().removeprefix("www.")
    declared_host = (urllib.parse.urlsplit("https://" + str(reg.get("hjemmeside") or reg.get("website") or "").removeprefix("https://").removeprefix("http://")).hostname or "").lower().removeprefix("www.")
    email_host = str(reg.get("epostadresse") or "").rsplit("@", 1)[-1].lower()
    if not final_host or final_host != declared_host or final_host != email_host:
        return False
    # Shared group sites can list a Norwegian office while identifying a
    # different local business as the site's operator in structured data.
    for operator in value.get("structured_organisations") or []:
        operator_host = (urllib.parse.urlsplit(str(operator.get("url") or "")).hostname or "").lower().removeprefix("www.")
        address = operator.get("address")
        country = address.get("addressCountry") if isinstance(address, dict) else None
        if operator_host == final_host and isinstance(country, str) and country.strip().casefold() not in {"", "no", "nor", "norway", "norge", "noreg"}:
            return False
    address = reg.get("forretningsadresse") or reg.get("business_address") or {}
    if not isinstance(address, dict):
        return False
    street_lines = address.get("adresse") or []
    street = " ".join(street_lines) if isinstance(street_lines, list) else str(street_lines)
    postal_code = str(address.get("postnummer") or "")
    if not street or not re.fullmatch(r"\d{4}", postal_code):
        return False
    def compact(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold())
    brand = " ".join(legal_words[:-1] if legal_words[-1] in {"as", "asa", "ans", "da", "enk", "nuf"} else legal_words)
    site_brand = " ".join(str(part or "") for part in (value.get("title"), value.get("description"), value.get("visible_text_excerpt")))
    if not brand or len(compact(brand)) < 6 or compact(brand) not in compact(site_brand):
        return False
    for page in pages:
        page_text = str(page.get("visible_text_excerpt") or "")
        for match in re.finditer(r"\b(?:org\.?\s*nr\.?|organisasjonsnummer|organisation\s+number|VAT)\s*[:.]?\s*(?:NO\s*)?((?:\d[\s.\u00a0-]*){8}\d)(?!\d)", page_text, re.I):
            if re.sub(r"\D", "", match.group(1)) != org:
                return False
        observed = compact(page_text)
        if compact(street) in observed and postal_code in observed:
            return True
    return False


def _site_privacy_operator_proof(profile: dict[str, Any], value: dict[str, Any]) -> dict[str, str] | None:
    """Recognize a legal entity declaring that it operates the browsed store."""
    registry = ((profile.get("evidence") or {}).get("registry_live") or {})
    entity = registry.get("value") or {}
    org = str(profile.get("organisation_number") or "")
    names = re.findall(r"[^\W_]+", str(entity.get("navn") or entity.get("name") or ""))
    if (not re.fullmatch(r"\d{9}", org) or registry.get("status") != "available"
            or registry.get("source_type") != "official_registry_live"
            or str(entity.get("organisasjonsnummer") or entity.get("organisation_number")) != org
            or len(names) < 3 or names[-1].upper() not in {"AS", "ASA", "SA"}):
        return None
    legal_name = r"[\W_]+".join(map(re.escape, names))
    declaration = re.compile(
        rf"(?<!\w){legal_name}(?:\s*/\s*[^()\n]{{1,70}})?"
        r"\s*\([^)]{0,100}\b(?:vi|oss)\b[^)]{0,100}\)\s+samler\s+inn\b[^.]{0,100}\bpersonopplysninger"
        r"[^.]{0,100}\b(?:nettsiden|nettstedet)\s+vår(?:t)?\s*,?\s*(?:eller\s+)?handler\s+i\s+(?:nettbutikken|vår\s+nettbutikk)\b",
        re.I,
    )
    host = (urllib.parse.urlsplit(str(value.get("final_url") or "")).hostname or "").removeprefix("www.")
    for page in value.get("pages") or []:
        url = str(page.get("url") or "")
        parsed = urllib.parse.urlsplit(url)
        digest = str(page.get("content_sha256") or "")
        if (parsed.scheme != "https" or not host or (parsed.hostname or "").removeprefix("www.") != host
                or not re.search(r"/(?:privacy-policy|personvern(?:erklæring|erklaering)?)/?$", urllib.parse.unquote(parsed.path), re.I)
                or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            continue
        text = str(page.get("visible_text_excerpt") or "")
        matches = list(declaration.finditer(text))
        if len(matches) == 1 and not (_find_org_numbers(text) - {org}):
            return {"source_url": url, "content_sha256": digest, "literal_excerpt": matches[0][0],
                    "method": "site_privacy_operator_declaration"}
    return None


def _labelled_registration_proof(profile: dict, value: dict) -> dict | None:
    org = str(profile.get("organisation_number") or "")
    if not re.fullmatch(r"\d{9}", org):
        return None
    host = urllib.parse.urlsplit(str(value.get("final_url") or "")).hostname
    digits = r"[\s.\-]*".join(org)
    pattern = re.compile(
        rf"(?<!\w)(?:(?:org\.?\s*(?:nr\.?|nummer|(?=:))|organisasjonsnummer|VAT(?:\s+(?:no\.?|number))?)"
        rf"\s*[:.]?\s*(?:NO\s*)?{digits}(?!\d)|NO\s*{digits}\s*MVA\b)", re.I,
    )
    for page in (value, *(value.get("pages") or [])):
        url = str(page.get("url") or page.get("final_url") or "")
        digest = str(page.get("content_sha256") or "")
        if not host or urllib.parse.urlsplit(url).hostname != host or not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        excerpt = str(page.get("identity_text_excerpt") or "")
        if match := pattern.search(excerpt):
            return {"source_url": url, "content_sha256": digest, "literal_excerpt": match[0]}
    return None


def _registry_acronym_footer_proof(profile: dict, value: dict) -> dict | None:
    """Recognise a registry-listed site that labels its own number with its registered acronym."""
    registry = (profile.get("evidence") or {}).get("registry_live") or {}
    record = registry.get("value") or {}
    org = str(profile.get("organisation_number") or "")
    registered_name = str(record.get("navn") or record.get("name") or "")
    acronym = re.match(r"^([A-Z]{3,10})\s+\(", registered_name)
    if (registry.get("status") != "available" or not re.fullmatch(r"\d{9}", org)
            or str(record.get("organisasjonsnummer") or record.get("organisation_number")) != org or not acronym):
        return None
    acronym = acronym[1]
    root = str(value.get("final_url") or "")
    host = (urllib.parse.urlsplit(root).hostname or "").removeprefix("www.")
    declared = str(record.get("website") or record.get("hjemmeside") or "")
    declared_host = urllib.parse.urlsplit(declared if "://" in declared else f"https://{declared}").hostname or ""
    if not host or host != declared_host.removeprefix("www.") or not host.startswith(acronym.lower() + "."):
        return None
    pattern = re.compile(
        rf"\b(?:org\.?\s*(?:nr\.?|nummer)|organisasjonsnummer)\s*{acronym}\s*[:.]?\s*"
        + r"[\s.\-]*".join(org) + r"(?!\d)", re.I,
    )
    for page in (value, *(value.get("pages") or [])):
        text = str(page.get("identity_text_excerpt") or "")
        url = str(page.get("url") or page.get("final_url") or "")
        digest = str(page.get("content_sha256") or "")
        if (urllib.parse.urlsplit(url).hostname or "").removeprefix("www.") != host or not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        if (match := pattern.search(text)) and _find_org_numbers(text) == {org}:
            return {"source_url": url, "content_sha256": digest, "literal_excerpt": match[0],
                    "method": "registered_site_acronym_footer"}
    return None


def _distinct_registry_contact_proof(profile: dict, value: dict) -> dict | None:
    from .discovery import registry_contact_keys

    org = str(profile.get("organisation_number") or "")
    registry = (profile.get("evidence") or {}).get("registry_live") or {}
    record = registry.get("value") or {}
    if registry.get("status") != "available" or str(record.get("organisation_number") or record.get("organisasjonsnummer")) != org:
        return None
    distinct = set(profile.get("distinct_registry_contacts") or []) & registry_contact_keys(record)
    if not distinct:
        return None
    reg_site = str(record.get("website") or record.get("hjemmeside") or "")
    host = registered_domain(str(value.get("final_url") or ""))
    if not host or registered_domain(reg_site if "://" in reg_site else f"https://{reg_site}") != host:
        return None
    address = record.get("forretningsadresse") or record.get("business_address") or {}
    street = address.get("adresse") or []
    postal_code = str(address.get("postnummer") or "")
    legal_tokens = _tokens(profile.get("name"))
    if not street or not re.fullmatch(r"\d{4}", postal_code) or not legal_tokens:
        return None
    street_text = " ".join(street) if isinstance(street, list) else str(street)
    for page in value.get("pages") or []:
        url = str(page.get("url") or "")
        digest = str(page.get("content_sha256") or "")
        if registered_domain(url) != host or not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        snippet = str(page.get("identity_text_excerpt") or "")
        words = " ".join(_tokens(snippet))
        if (" ".join(legal_tokens) not in words or " ".join(_tokens(street_text)) not in words
                or not re.search(rf"\b{postal_code}\b", words)):
            continue
        if any(re.sub(r"\D", "", number) != org for number in re.findall(
            r"(?:org\.?\s*(?:nr\.?|nummer)|organisasjonsnummer)\s*[:.]?\s*((?:\d[\s.\-]*){8}\d)(?!\d)", snippet, re.I,
        )):
            continue
        for key in sorted(distinct):
            kind, contact = key.split(":", 1)
            if kind == "email" and contact != host:
                continue
            pattern = (rf"\b[\w.+-]+@{re.escape(contact)}\b" if kind == "email"
                       else r"(?<!\d)" + r"[\s.\-]*".join(contact) + r"(?!\d)")
            if match := re.search(pattern, snippet, re.I):
                start, end = max(0, match.start() - 150), match.end() + 150
                return {"source_url": url, "content_sha256": digest,
                        "literal_excerpt": snippet[start:end], "method": "distinct_registered_contact"}
    return None


_OPERATOR_POLICY_PATH = re.compile(
    r"/(?:privacy|personvern|terms|vilk[aå]r|legal|salgsbetingelser|kj[oø]psbetingelser)(?:[-_/.]|$)", re.I,
)
_OPERATOR_ACTION = (
    r"(?:is responsible for|er ansvarlig for|operates?|runs?|driver|drifter|eier)"
    r"\s+(?:this\s+(?:website|site)|(?:dette|denne)\s+nettstedet?|"
    r"(?:the\s+)?(?:https?://|www\.)(?P<site_host>[a-z0-9.-]+\.[a-z]{2,})(?![\w-]))"
)


def _operator_name_pattern(name: str, *, legal_suffix: bool) -> str:
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold())
    if not legal_suffix and words and words[-1] in {"as", "asa", "ans", "da", "enk", "sa", "nuf"}:
        words.pop()
    if len("".join(words)) < 6:
        return ""
    separator = r"[\W_]+" if legal_suffix else r"[\s.\-‐–&]*"
    return r"(?<!\w)" + separator.join(map(re.escape, words)) + r"(?!\w)"


def _corroborate_registered_site_operator(profile: dict, value: dict) -> dict | None:
    """Verify a registry-declared host using its captured operator or contact block."""
    registry = (profile.get("evidence") or {}).get("registry_live") or {}
    record = registry.get("value") or {}
    org = str(profile.get("organisation_number") or "")
    if registry.get("status") != "available" or str(record.get("organisation_number") or record.get("organisasjonsnummer")) != org:
        return None
    declared = str(record.get("website") or record.get("hjemmeside") or "")
    url = str(value.get("final_url") or "")
    declared_url = urllib.parse.urlsplit(declared if "://" in declared else f"https://{declared}")
    final_url = urllib.parse.urlsplit(url)
    host = (final_url.hostname or "").removeprefix("www.")
    home_paths = {"", "nb", "no", "nn", "en", "en-us", "en-gb"}
    if (not host or host != (declared_url.hostname or "").removeprefix("www.")
            or declared_url.path.strip("/").casefold() not in home_paths or declared_url.query
            or final_url.path.strip("/").casefold() not in home_paths or final_url.query):
        return None
    name = str(profile.get("name") or "")
    legal = _operator_name_pattern(name, legal_suffix=True)
    brand = _operator_name_pattern(name, legal_suffix=False)
    if not legal or not brand:
        return None
    title = re.split(r"\s+(?:[-–—|·])\s+", str(value.get("title") or ""), maxsplit=1)[0].strip()
    home_names_an_operator = bool(re.fullmatch(r"[\w .&,'-]+\s+(?:AS|ASA|AB|Ltd|Limited|SA|NUF)", title, re.I))
    allow_contact_proof = not home_names_an_operator or bool(re.fullmatch(legal, title, re.I))

    declaration = re.compile(
        rf"{legal}(?:\s*,\s*(?:Norway|Norge))?(?:\s*,)?(?:\s*\([^\n)]{{1,90}}\))?\s+{_OPERATOR_ACTION}", re.I,
    )
    declared_email = str(record.get("epostadresse") or "").strip()
    phones = [re.sub(r"\D", "", str(record.get(key) or "")) for key in ("telefon", "mobil")]
    phones = [number[-8:] for number in phones if len(number) == 8 or re.fullmatch(r"(?:00)?47\d{8}", number)]
    address = record.get("forretningsadresse") or record.get("business_address") or {}
    street_lines = address.get("adresse") or []
    street = " ".join(street_lines) if isinstance(street_lines, list) else str(street_lines)
    postal_code = str(address.get("postnummer") or "")
    address_tokens = re.findall(r"[^\W_]+", street)
    street_pattern = r"[\W_]+".join(map(re.escape, address_tokens))
    address_pattern = (
        rf"(?<!\w){street_pattern}[\W_]+{postal_code}(?!\d)"
        if len(address_tokens) >= 2 and re.fullmatch(r"\d{4}", postal_code) else ""
    )
    pages = (value, *(value.get("pages") or []))
    for page in pages:
        if _find_org_numbers(str(page.get("identity_text_excerpt") or "")) - {org}:
            return None
    for page in pages:
        source = str(page.get("url") or page.get("final_url") or "")
        parsed = urllib.parse.urlsplit(source)
        digest = str(page.get("content_sha256") or "")
        if (parsed.hostname or "").removeprefix("www.") != host or not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        if _OPERATOR_POLICY_PATH.search(parsed.path):
            for key in ("main_text_excerpt", "visible_text_excerpt"):
                text = unicodedata.normalize("NFKC", str(page.get(key) or ""))
                if match := declaration.search(text):
                    # A declaration that names a different domain concerns another website.
                    linked_host = match["site_host"]
                    if linked_host and linked_host.casefold().removeprefix("www.") != host:
                        continue
                    return {"source_url": source, "content_sha256": digest,
                            "literal_excerpt": match[0], "method": "registered_site_operator_declaration"}
        if not allow_contact_proof:
            continue
        contact_page_names_company = (
            bool(re.search(r"/(?:kontakt(?:-oss)?|contact(?:-us)?|om-oss|about(?:-us)?)/?$", parsed.path, re.I))
            and bool(re.search(rf"^\s*(?:Om oss\s+|About us\s+)?{legal}",
                               str(page.get("main_text_excerpt") or ""), re.I))
        )
        for line in str(page.get("identity_text_excerpt") or "").splitlines():
            normalized = unicodedata.normalize("NFKC", line)
            contacts = [(normalized[max(0, match.start() - 220):match.end() + 220], True)
                        for match in re.finditer(brand, normalized, re.I)]
            if contact_page_names_company and len(normalized) <= 500:
                contacts.append((normalized, False))
            for contact, has_local_name in contacts:
                exact_address = bool(address_pattern and re.search(address_pattern, contact, re.I))
                exact_mailbox = (
                    declared_email.lower().endswith("@" + host)
                    and re.search(rf"(?<![\w.+-]){re.escape(declared_email)}(?![\w.+-])", contact, re.I)
                )
                exact_phone = any(re.search(
                    r"(?<!\d)" + r"[\s.\-]*".join(phone) + r"(?!\d)", contact,
                ) for phone in phones)
                if (exact_address and has_local_name) or (exact_mailbox and exact_phone):
                    return {"source_url": source, "content_sha256": digest,
                            "literal_excerpt": contact, "method": "registered_site_contact_block"}
    return None


def _corroborate_branded_site(profile: dict, value: dict) -> dict | None:
    """Match an operator's own branding and details against its current registry records."""
    evidence = profile.get("evidence") or {}
    registry = evidence.get("registry_live") or {}
    record = registry.get("value") or {}
    org = str(profile.get("organisation_number") or "")
    name = str(record.get("navn") or record.get("name") or "")
    if (not org or registry.get("source_type") != "official_registry_live" or registry.get("status") != "available"
            or str(record.get("organisasjonsnummer") or record.get("organisation_number") or "") != org):
        return None
    legal = _operator_name_pattern(name, legal_suffix=True)
    brand = _operator_name_pattern(name, legal_suffix=False)
    home = urllib.parse.urlsplit(str(value.get("final_url") or ""))
    host = (home.hostname or "").removeprefix("www.")
    if not brand or home.scheme != "https" or not host or home.query or home.path.strip("/").lower() not in {"", "no", "nb", "nn", "en"}:
        return None
    declared = str(record.get("website") or record.get("hjemmeside") or "")
    declared_home = urllib.parse.urlsplit(declared if "://" in declared else f"https://{declared}")
    registered_home = (host == (declared_home.hostname or "").removeprefix("www.")
                       and not declared_home.query and declared_home.path.strip("/").lower() in {"", "no", "nb", "nn", "en"})
    domain_label = _TLD_EXTRACT(host).domain
    if not registered_home and (registered_domain(home.geturl()) != host or not re.fullmatch(brand, domain_label, re.I)):
        return None

    pages = value.get("pages") or []
    home_page = next((p for p in pages if str(p.get("url") or "").rstrip("/") == home.geturl().rstrip("/")), {})
    titles = (value.get("title"), home_page.get("heading"))
    named_homepage = any(re.search(brand, str(title or ""), re.I) for title in titles)
    named_registered_host = registered_home and re.search(r"(?<!\w)" + re.escape(host.split(".")[0]) + r"(?!\w)", name, re.I)
    if not named_homepage and not named_registered_host:
        return None
    headline_operator = re.split(r"\s+[-–—|·]\s+", str(value.get("title") or ""), maxsplit=1)[0].strip()
    if (re.fullmatch(r"[\w .&,'-]+\s+(?:AS|ASA|AB|LTD|LIMITED|SA|NUF)", headline_operator, re.I)
            and not re.fullmatch(legal, headline_operator, re.I)):
        return None

    roles = evidence.get("roles") or {}
    executives = [str(role["name"]) for role in (roles.get("value") or {}).get("roles", [])
                  if role.get("role_code") == "DAGL" and not role.get("inactive") and isinstance(role.get("name"), str)
                  and len(str(role["name"]).split()) >= 2] if roles.get("status") == "available" else []
    locations = evidence.get("locations") or {}
    addresses = [("registry_live", record.get("forretningsadresse") or record.get("business_address") or {})]
    own_numbers = {org}
    if locations.get("status") == "available":
        for unit in (locations.get("value") or {}).get("locations", []):
            if legal and re.fullmatch(legal, str(unit.get("name") or ""), re.I):
                addresses.append(("locations", unit.get("address") or {}))
                own_numbers.add(str(unit.get("organisation_number") or ""))
    phones = {re.sub(r"\D", "", str(record.get(key) or "")) for key in ("telefon", "mobil")}
    phone_pattern = "|".join(r"[\s.\-]*".join(phone[-8:]) for phone in sorted(phones)
                             if len(phone) == 8 or re.fullmatch(r"(?:00)?47\d{8}", phone))
    email = str(record.get("epostadresse") or "").strip()

    # Another registered operator in the site identity blocks this route.
    if any(_find_org_numbers(str(page.get("identity_text_excerpt") or "")) - own_numbers for page in pages):
        return None
    for page in pages:
        url = str(page.get("url") or "")
        parsed = urllib.parse.urlsplit(url)
        digest = str(page.get("content_sha256") or "")
        if (parsed.scheme != "https" or (parsed.hostname or "").removeprefix("www.") != host
                or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
            continue
        description = str(page.get("site_company_description") or "")
        body = str(page.get("visible_text_excerpt") or description)
        own_name = re.search(legal, body, re.I) if legal else None
        phone_re = re.compile(rf"(?<!\d)(?:{phone_pattern})(?!\d)") if phone_pattern else None
        phone = phone_re.search(body) if phone_re else None
        mailbox = re.search(rf"(?<![\w.+-]){re.escape(email)}(?![\w.+-])", body, re.I) if "@" in email else None

        def proof(match, *modules):
            return {"source_url": url, "content_sha256": digest,
                    "literal_excerpt": body[max(0, match.start() - 140):match.end() + 140],
                    "method": "registered_company_site_details", "registry_modules": list(dict.fromkeys(("registry_live", *modules)))}

        if registered_home and phone and mailbox and abs(phone.start() - mailbox.start()) <= 200:
            return proof(phone)
        if named_homepage and phone_re:
            postal = record.get("postadresse") or {}
            box = re.fullmatch(r"(?:postboks|p\.?\s*b\.?)\s*(\d+)", " ".join(postal.get("adresse") or []), re.I)
            postcode = str(postal.get("postnummer") or "")
            if box and re.fullmatch(r"\d{4}", postcode):
                postal_match = re.search(rf"\b(?:postboks|p\.?\s*b\.?)\s*{box[1]}[\W_]+{postcode}(?!\d)", body, re.I)
                if postal_match and phone_re.search(body, max(0, postal_match.start() - 140), postal_match.end() + 140):
                    return proof(postal_match)
        if own_name:
            for executive in executives:
                person = r"[\W_]+".join(map(re.escape, executive.split()))
                zone_start = max(0, own_name.start() - 360)
                person_match = re.search(rf"(?<!\w){person}(?!\w)", body[zone_start:own_name.end() + 360], re.I)
                if not person_match or (description and not re.search(rf"\b(?:Ledet av|Led by)\s+{person}(?!\w)", description, re.I)):
                    continue
                result = proof(own_name, "roles")
                result["literal_excerpt"] = body[min(own_name.start(), zone_start + person_match.start()):
                                                 max(own_name.end(), zone_start + person_match.end())]
                return result
        for module, address in addresses:
            street = " ".join(address.get("adresse") or [])
            street_words = re.findall(r"[^\W_]+", street)
            if len(street_words) < 2 or not any(re.search(r"\d", word) for word in street_words):
                continue
            street_pattern = r"[\W_]+".join(map(re.escape, street_words))
            street_match = re.search(rf"(?<!\w){street_pattern}(?!\w)", body, re.I)
            if not street_match:
                continue
            after_street = body[street_match.end():street_match.end() + 48]
            postcode = str(address.get("postnummer") or "")
            city = str(address.get("poststed") or "")
            postcode_match = bool(re.fullmatch(r"\d{4}", postcode) and re.match(rf"[\W_]+{postcode}(?!\d)", after_street))
            local_phone = phone_re and phone_re.search(body, max(0, street_match.start() - 140), street_match.end() + 140)
            city_match = city and re.match(rf"[\W_]+\d{{4}}\s+{re.escape(city)}\b", after_street, re.I)
            local_mailbox = mailbox and abs(mailbox.start() - street_match.start()) <= 180
            local_brand = re.search(brand, body[max(0, street_match.start() - 180):street_match.end() + 180], re.I)
            if (postcode_match and (own_name or (registered_home and local_brand and (local_mailbox or local_phone)))) \
                    or (named_homepage and local_phone and city_match):
                return proof(street_match, module)
    return None


def apply_website_identity_gate(
    profile: dict[str, Any], website: dict[str, Any], *, require_legal_operator: bool = False,
) -> dict[str, Any]:
    if website.get("status") != "available":
        return {"website": website, "assessment": None, "quarantined_social_links": 0}
    temporary_profile = {**profile, "evidence": {**profile.get("evidence", {}), "website": website}}
    value = website.get("value") or {}
    assessment = assess_website_identity(temporary_profile)
    if require_legal_operator:
        value.pop("operator_proof", None)
        reasons = assessment.get("reasons", [])
        unusable_page = any(reason.startswith(("captured page is a parked", "captured URL redirected", "business sports-club")) for reason in reasons)
        declaration = (_registry_site_operator_declaration(profile, value) or
                       _registry_acronym_footer_proof(profile, value) or
                       _site_privacy_operator_proof(profile, value) or
                       _corroborate_branded_site(profile, value)) if not unusable_page else None
        exact = not unusable_page and bool(declaration or _has_legal_operator_proof(profile, value))
        proof = declaration or (_labelled_registration_proof(profile, value) if exact else None)
        if not exact and not unusable_page:
            relationship = assessment.get("relationship")
            if relationship not in {"corporate_group_parent", "public_brand_or_related_entity"} and (
                relationship != "unrelated_or_confuser" or
                reasons == ["registry-linked URL lacks strong exact-entity identity evidence"]
            ):
                proof = _corroborate_registered_site_operator(profile, value)
            if not proof and relationship not in {
                "corporate_group_parent", "public_brand_or_related_entity", "unrelated_or_confuser",
            }:
                proof = _distinct_registry_contact_proof(profile, value)
            exact = bool(proof)
        if proof:
            value["operator_proof"] = proof
        assessment = {
            **assessment,
            "publishable": exact,
            "score": 0.99 if exact else min(assessment["score"], 0.75),
            "status": "exact" if exact else "related_or_uncertain",
            "relationship": "exact_legal_entity" if exact else "ambiguous_or_unproven",
            "reasons": ["Website operator corroborated by captured page and registry identity"] if exact else [
                *reasons, "Website operator could not be tied to the exact legal entity",
            ],
            "method": "onsite_legal_operator_v1",
        }
    if assessment.get("relationship") in {"corporate_group_parent", "public_brand_or_related_entity", "unrelated_or_confuser"}:
        assessment["publishable"] = False
    value["identity_assessment"] = assessment
    rel = assessment.get("relationship") or "exact_legal_entity"
    value["relationship_label"] = rel
    if rel == "exact_legal_entity":
        value["relationship_note"] = "Verified official website of target legal entity."
    elif rel == "corporate_group_parent":
        value["relationship_note"] = (
            "Corporate parent or group website. Associated with target entity's corporate structure; "
            "facts describe group operations and require attribution."
        )
    elif rel == "public_brand_or_related_entity":
        value["relationship_note"] = (
            "This site uses the company name as a public brand but identifies another legal entity. "
            "Its facts must not be published as facts about the target legal entity without separate relationship evidence."
        )
    elif rel == "housing_management_portal":
        value["relationship_note"] = (
            "Official residential management or BBL portal for co-operative housing entity."
        )
    elif rel == "unrelated_or_confuser":
        value["relationship_note"] = (
            "Site identifies a distinct legal entity with no verified corporate or brand ownership relationship."
        )
    else:
        value["relationship_note"] = (
            "Ambiguous or partial relationship; identity evidence is incomplete."
        )
    original = list(value.get("discovered_social_links") or value.get("social_links") or [])
    value["discovered_social_links"] = original
    social_assessments = [assess_social_identity(profile, link) for link in original]
    value["social_link_assessments"] = social_assessments
    value["social_links"] = [
        {"platform": item["platform"], "url": item["url"]}
        for item in social_assessments
        if assessment["publishable"] and item["publishable"]
    ]
    website["value"] = value
    return {
        "website": website,
        "assessment": assessment,
        "quarantined_social_links": len(original) - len(value["social_links"]),
    }


# --------------------------------------------------------------------------- multi-factor entity identity (P0 precision system)

_PARKED_MARKERS = (
    "domain is for sale", "domain for sale", "hugedomains", "parked at", "miss hosting",
    "her flytter snart en ny gjest", "has been informing visitors",
    "find the best information and most relevant links on all topics related to",
    "buy this domain", "kjøp dette domenet", "domenet er til salgs",
    "this domain is parked", "under construction / sedo", "sedo domain parking",
    "domeneshop parkering", "parkert hos domeneshop", "dan.com",
    "the sponsored listings displayed above", "related searches", "is parked free",
    "velkommen til vårt nye nettsted", "siden er under konstruksjon",
)


def _find_org_numbers(text: str) -> set[str]:
    """Find all 9-digit organisation-number-like strings in text, including MVA/VAT formats."""
    results: set[str] = set()
    raw = text or ""
    # Standard 3-3-3 with spaces, dots, dashes, NBSP
    for match in re.finditer(r"(?<!\d)(\d{3})[\s.\u00a0-]*(\d{3})[\s.\u00a0-]*(\d{3})(?!\d)", raw):
        results.add("".join(match.groups()))
    # MVA prefixed or suffixed formats: e.g. NO 999 999 999 MVA, NO999999999MVA, MVA: 999999999
    for match in re.finditer(r"(?:NO|MVA|ORG\.?NR\.?|ORG\.?)\s*:?\s*(\d{3}[\s.\u00a0-]*\d{3}[\s.\u00a0-]*\d{3})\b", raw, re.I):
        digits = re.sub(r"\D", "", match.group(1))
        if len(digits) == 9:
            results.add(digits)
    return results


def _find_legal_entities(text: str) -> set[str]:
    """Find Norwegian legal-entity names (X AS, Y ASA, etc.) in text."""
    entities: set[str] = set()
    for match in re.finditer(
        r"(?:[A-Za-zÆØÅæøå][A-Za-zÆØÅæøå&.'’\- ]{1,80})\s+(?:AS|ASA|ANS|DA|ENK|NUF)\b",
        text or "",
        re.I,
    ):
        ent = " ".join(_tokens(match.group(0).strip()))
        if ent:
            entities.add(ent)
    return entities


def assess_entity_identity(
    profile: dict[str, Any],
    evidence_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Multi-factor exact-entity identity assessment (P0 precision system).

    Combines organisation number, legal name, domain, and address evidence into a
    single publishable/not-publishable decision.  Hard vetoes (negative
    disqualification rules) override any positive score.

    Publishable only when:
      * all vetoes pass, AND
      * orgnr factor == 1.0, OR (name factor >= 0.95 AND domain factor >= 0.90),
      * weighted multi-factor score >= 0.95.
    """
    org = str(profile.get("organisation_number") or "")
    org_digits = re.sub(r"\D", "", org)
    name = str(profile.get("name") or "")
    core = _tokens(name)

    website = (profile.get("evidence") or {}).get("website") or {}
    w_value = website.get("value") or {}
    final_url = w_value.get("final_url") or website.get("source_url") or ""
    hostname = urllib.parse.urlparse(final_url).hostname or ""

    # Only text actually fetched from this website may establish its operator.
    # Registry and other module records are reference data, not on-site proof.
    all_text_parts: list[str] = []
    homepage_parts = [
        w_value.get("title"), w_value.get("description"), w_value.get("identity_text_excerpt"),
        w_value.get("main_text_excerpt"),
    ]
    all_text_parts.extend(str(p or "") for p in homepage_parts if p)
    if w_value.get("operator_proof"):
        all_text_parts.append(str(w_value["operator_proof"].get("literal_excerpt") or ""))
    rendered = w_value.get("js_fallback") or {}
    all_text_parts.append(str(rendered.get("main_text_excerpt") or ""))
    for page in w_value.get("pages", []):
        all_text_parts.append(str(page.get("title") or ""))
        all_text_parts.append(str(page.get("main_text_excerpt") or ""))
        all_text_parts.append(str(page.get("identity_text_excerpt") or ""))

    combined_text = " ".join(all_text_parts)
    normalized_text = " ".join(_tokens(combined_text))
    candidate_tokens = set(_tokens(combined_text))

    # --- Factor 1: Organisation number ---
    loc_val = (profile.get("evidence") or {}).get("locations") or {}
    subunit_orgs = {str(u.get("organisation_number")) for u in ((loc_val.get("value") or {}).get("locations") or []) if u.get("organisation_number")}
    allowed_orgs = ({org_digits} if org_digits and len(org_digits) == 9 else set()) | subunit_orgs
    found_orgs = _find_org_numbers(combined_text)
    orgnr_match = bool(allowed_orgs and bool(found_orgs & allowed_orgs))
    orgnr_score = 1.0 if orgnr_match else 0.0

    # --- Factor 2: Legal name ---
    name_match = name_in_text(name, combined_text) if name else False
    proof_method = (w_value.get("operator_proof") or {}).get("method")
    if proof_method in {"registered_site_operator_declaration", "registered_site_contact_block", "registered_site_acronym_footer"}:
        name_match = True
    if not name_match and orgnr_match and w_value.get("operator_proof"):
        name_match = _registry_site_operator_declaration(profile, w_value) is not None
    if not name_match and orgnr_match and len(core) == 1 and len(core[0]) >= 3:
        # The generic text matcher deliberately rejects short one-word brands.
        # An exact number and that brand in the same on-site operator block is
        # stronger evidence than a loose name match across the entire crawl.
        operator_blocks = [str(w_value.get("identity_text_excerpt") or "")]
        operator_blocks.extend(str(page.get("identity_text_excerpt") or "") for page in w_value.get("pages", []))
        name_match = any(
            _find_org_numbers(block) == {org_digits} and core[0] in _tokens(block)
            for block in operator_blocks if block
        )
    overlap = sorted(set(core) & candidate_tokens)
    name_ratio = len(overlap) / len(set(core)) if core else 0.0
    name_score = 1.0 if name_match else (name_ratio if name_ratio > 0 else 0.0)

    # --- Factor 3: Domain ---
    domain_sld = _TLD_EXTRACT(hostname).domain
    domain_sld_alnum = re.sub(r"[^a-z0-9]", "", domain_sld)
    domain_match = bool(
        domain_sld_alnum
        and len(domain_sld_alnum) >= 3
        and domain_sld_alnum not in GENERIC_INDUSTRY_WORDS
        and domain_sld_alnum not in LEGAL_AND_GENERIC
        and (domain_sld_alnum in "".join(core) or domain_sld_alnum == "".join(t[0] for t in core))
    )
    domain_score = 0.95 if domain_match else 0.0

    registry = (profile.get("evidence") or {}).get("registry_live") or (profile.get("evidence") or {}).get("registry") or {}
    registry_value = registry.get("value") or {}
    declared_url = str(registry_value.get("website") or registry_value.get("hjemmeside") or "")
    declared_host = urllib.parse.urlparse(declared_url if "://" in declared_url else "https://" + declared_url).hostname or ""
    declared_domain = _TLD_EXTRACT(declared_host).domain
    registry_declares_brand = bool(declared_domain and declared_domain == domain_sld and domain_match)

    # --- Factor 4: Registered address ---
    reg_val = (profile.get("evidence") or {}).get("registry_live") or {}
    reg_val = reg_val or (profile.get("evidence") or {}).get("registry") or {}
    addr_val = profile.get("address") or reg_val.get("value", {}).get("forretningsadresse") or {}
    if isinstance(addr_val, dict):
        raw_addr = addr_val.get("adresse") or ""
    else:
        raw_addr = str(addr_val or "")
    addr_text = " ".join(raw_addr) if isinstance(raw_addr, list) else str(raw_addr or "")
    addr_tokens = [t for t in _tokens(addr_text) if len(t) >= 4]
    addr_match = bool(addr_text and any(t in normalized_text for t in addr_tokens))
    addr_score = 0.85 if addr_match else 0.0

    # --- Negative disqualification rules (hard vetoes) ---
    veto_reasons: list[str] = []

    # Veto 1: Different 9-digit org number in evidence, target orgnr absent
    if org_digits and len(org_digits) == 9:
        # Bare nine-digit project figures can look like organisation numbers.
        # Keep plausible numbers and numbers explicitly identified by the site.
        explicitly_labelled = {
            re.sub(r"\D", "", prefixed or suffixed)
            for prefixed, suffixed in re.findall(
                r"\b(?:org\.?\s*(?:nr\.?|nummer|(?=:))|organisasjonsnummer|vat|mva)"
                r"\s*[:.]?\s*(?:NO\s*)?((?:\d[\s.\u00a0-]*){8}\d)(?!\d)"
                r"|(?<!\w)((?:\d[\s.\u00a0-]*){8}\d)\s*MVA\b",
                combined_text, re.I,
            )
        }
        conflicting_orgs = {number for number in found_orgs - allowed_orgs if number in explicitly_labelled
                            or (sum(int(digit) * weight for digit, weight in zip(number, (3, 2, 7, 6, 5, 4, 3, 2, 1))) % 11 == 0)}
        if conflicting_orgs and not (found_orgs & allowed_orgs):
            veto_reasons.append(f"different_org_number_in_evidence:{sorted(conflicting_orgs)}")

    # Veto 2: Different legal entity identified that is not the target
    legal_name_norm = " ".join(core)
    candidate_legal_entities = _find_legal_entities(combined_text)
    candidate_legal_entities.discard("")
    candidate_legal_entities.discard(legal_name_norm)
    if candidate_legal_entities:
        brand_tokens = {t for t in core if t not in GENERIC_INDUSTRY_WORDS and t not in GEOGRAPHIC_TOKENS}
        other_entity_shares_brand = False
        for other_ent in candidate_legal_entities:
            other_toks = set(_tokens(other_ent))
            if brand_tokens & other_toks:
                other_entity_shares_brand = True
                break
        if other_entity_shares_brand and not name_match and not (
            org_digits in found_orgs and _labelled_registration_proof(profile, w_value)
        ):
            veto_reasons.append(f"different_legal_entity_in_evidence:{sorted(candidate_legal_entities)}")

    # Veto 3: Parked / for-sale domain
    if any(marker in normalized_text for marker in _PARKED_MARKERS):
        veto_reasons.append("parked_or_for_sale_domain")

    # Veto 4: Error / login page
    is_error_or_login = any(err in final_url.lower() for err in ("error=true", "login_required", "/login", "/logg-inn"))
    if is_error_or_login:
        veto_reasons.append("error_or_login_page")

    # Veto 5/6: Group parent or public brand of another entity without target evidence
    if candidate_legal_entities and not name_match and not orgnr_match:
        combined_lower = combined_text.lower()
        has_group = any(w in combined_lower for w in ("holding", "group", "gruppen", "konsern", "morforetak"))
        if has_group:
            veto_reasons.append("corporate_group_parent_without_target")
        else:
            veto_reasons.append("public_brand_of_other_entity")

    # --- Weighted multi-factor score ---
    # Weights: orgnr (0.40), name (0.30), domain (0.20), address (0.10)
    factors = {
        "orgnr_match": orgnr_score,
        "name_match": name_score,
        "domain_match": domain_score,
        "address_match": addr_score,
    }
    weights = {"orgnr_match": 0.40, "name_match": 0.30, "domain_match": 0.20, "address_match": 0.10}
    weighted_score = sum(factors[k] * weights[k] for k in weights)

    # --- Publishable decision ---
    if veto_reasons:
        status = "rejected"
        publishable = False
    elif orgnr_score >= 1.0 and name_score >= 0.9:
        status = "exact"
        publishable = True
    elif orgnr_score >= 1.0 and domain_score >= 0.9:
        status = "exact"
        publishable = True
    elif registry_declares_brand and name_match and not found_orgs:
        status = "registry_declared"
        publishable = True
    elif name_score >= 0.95 and domain_score >= 0.90 and weighted_score >= 0.95:
        status = "corroborated"
        publishable = True
    else:
        status = "review"
        publishable = False

    return {
        "status": status,
        "publishable": publishable,
        "score": round(weighted_score, 3),
        "orgnr_match": orgnr_score,
        "name_match": name_score,
        "domain_match": domain_score,
        "address_match": addr_score,
        "veto_reasons": veto_reasons,
        "matched_tokens": overlap,
        "found_org_numbers": sorted(found_orgs),
        "candidate_legal_entities": sorted(candidate_legal_entities),
        "target_orgnr": org_digits,
        "method": "multi_factor_entity_identity_v1",
    }


def apply_entity_identity_gate(
    profile: dict[str, Any],
    website: dict[str, Any],
    evidence_items: list[dict[str, Any]] | None = None,
    *,
    operator_assessment: dict[str, Any] | None = None,
    require_legal_operator: bool = False,
) -> dict[str, Any]:
    """Apply both website identity and multi-factor entity identity gates.

    A website is publishable only when BOTH assessments pass.  This is the P0
    precision gate: it requires multi-factor confirmation (orgnr + name + domain)
    and applies hard vetoes that override any single-source score.
    """
    if website.get("status") != "available":
        return {"website": website, "assessment": None, "entity_assessment": None, "quarantined_social_links": 0}

    if require_legal_operator:
        website_gate = apply_website_identity_gate(profile, website, require_legal_operator=True)
        operator_assessment = website_gate["assessment"]
        registry = ((profile.get("evidence") or {}).get("registry_live") or {}).get("value") or {}
        declared = registry.get("hjemmeside") or registry.get("website")
        if declared and operator_assessment.get("publishable"):
            from .connectors.scoped_company_sources import assess_group_site_presence

            value = website.get("value") or {}
            for page in value.get("pages") or []:
                scoped = assess_group_site_presence(page, declared_url=declared, org=str(profile.get("organisation_number") or ""),
                                                    company=str(profile.get("name") or ""), registry=registry)
                if scoped and scoped.get("shared_billing"):
                    operator_assessment.update(publishable=False, status="related_or_uncertain", relationship="ambiguous_or_unproven",
                                               reasons=["The site identifies multiple legal entities in a shared billing section"])
                    value["social_links"] = []
                    value["shared_billing"] = True
                    break
        if not operator_assessment.get("publishable"):
            return website_gate
    temporary_profile = {**profile, "evidence": {**profile.get("evidence", {}), "website": website}}
    value = website.get("value") or {}
    website_assessment = (
        operator_assessment
        if operator_assessment is not None and operator_assessment.get("method") == "onsite_legal_operator_v1"
        else assess_website_identity(temporary_profile)
    )
    entity_assessment = assess_entity_identity(temporary_profile, evidence_items)
    proof = value.get("operator_proof") or {}
    if proof.get("method") in {
        "distinct_registered_contact", "registered_site_operator_declaration", "registered_site_contact_block",
        "site_privacy_operator_declaration", "registered_company_site_details",
    } and not entity_assessment["veto_reasons"]:
        entity_assessment = {**entity_assessment, "publishable": True, "status": "corroborated"}
    operator_conflict = _declared_operator_conflict(profile, value)
    if operator_conflict:
        reason = "A captured legal page names another platform operator"
        website_assessment = {**website_assessment, "publishable": False, "status": "related_or_uncertain",
                              "relationship": "ambiguous_or_unproven", "reasons": [reason]}
        entity_assessment = {**entity_assessment, "publishable": False, "status": "rejected",
                             "veto_reasons": [*entity_assessment.get("veto_reasons", []), reason],
                             "operator_conflict": operator_conflict}

    # Zero-tolerance: either assessment can veto publication
    if not website_assessment.get("publishable") or not entity_assessment.get("publishable"):
        value["identity_assessment"] = {**website_assessment, "publishable": False}
        value["entity_identity_assessment"] = entity_assessment
        if operator_conflict:
            value["relationship_label"] = "ambiguous_or_unproven"
            value["relationship_note"] = reason
            value["social_links"] = []
            conflict_host = urllib.parse.urlsplit(operator_conflict["source_url"]).hostname or ""
            for attempt in profile.get("website_attempts") or []:
                attempt_host = urllib.parse.urlsplit(attempt.get("final_url") or attempt.get("source_url") or "").hostname or ""
                if attempt_host.removeprefix("www.") == conflict_host.removeprefix("www."):
                    attempt.update(publishable=False, reasons=[reason], operator_conflict=operator_conflict)
        website["value"] = value
        return {
            "website": website,
            "assessment": website_assessment,
            "entity_assessment": entity_assessment,
            "quarantined_social_links": 0,
            "gate_rejected": True,
            "rejection_reasons": entity_assessment.get("veto_reasons", []),
        }

    value["identity_assessment"] = website_assessment
    value["entity_identity_assessment"] = entity_assessment
    rel = website_assessment.get("relationship") or "exact_legal_entity"
    if rel == "exact_legal_entity" and entity_assessment.get("status") == "registry_declared":
        rel = "registry_declared_company_site"
    value["relationship_label"] = rel
    if rel == "exact_legal_entity":
        value["relationship_note"] = "Verified official website of target legal entity (multi-factor confirmed)."
    elif rel == "corporate_group_parent":
        value["relationship_note"] = "Corporate parent or group website; facts require attribution."
    elif rel == "public_brand_or_related_entity":
        value["relationship_note"] = "Public brand of another legal entity; not publishable as target entity facts."
    elif rel == "housing_management_portal":
        value["relationship_note"] = "Official residential management portal for co-operative housing entity."
    elif rel == "unrelated_or_confuser":
        value["relationship_note"] = "Site identifies a distinct legal entity with no verified relationship."
    else:
        value["relationship_note"] = "Ambiguous or partial relationship; identity evidence is incomplete."

    original = list(value.get("discovered_social_links") or value.get("social_links") or [])
    value["discovered_social_links"] = original
    social_assessments = [assess_social_identity(profile, link) for link in original]
    value["social_link_assessments"] = social_assessments
    value["social_links"] = [
        {"platform": item["platform"], "url": item["url"]}
        for item in social_assessments
        if website_assessment["publishable"] and item["publishable"]
    ]
    website["value"] = value
    return {
        "website": website,
        "assessment": website_assessment,
        "entity_assessment": entity_assessment,
        "quarantined_social_links": len(original) - len(value["social_links"]),
    }
