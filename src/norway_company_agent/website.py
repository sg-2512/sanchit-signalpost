from __future__ import annotations

import hashlib
import json
import re
import socket
import ssl
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from contextvars import ContextVar
from typing import Any
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup
from bs4.element import Tag
import extruct
from protego import Protego
import tldextract
import trafilatura

from .evidence import evidence, utc_now
from .public_http import assert_public_url, connect_public_socket, public_opener
from .verified_items import cision_release_channel, first_party_news_about_company, is_generic_job_title, is_hub_url, is_recruitment_index_label, is_recruitment_page_url, is_website_policy_page, parse_iso_date

USER_AGENT = "builderr-signalpost-poc/0.1 (+https://builderr.ai)"
SOCIAL_HOSTS = {
    "linkedin.com": "linkedin",
    "facebook.com": "facebook",
    "instagram.com": "instagram",
    "x.com": "x",
    "twitter.com": "x",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "tiktok.com": "tiktok",
}
PRIORITY_TERMS = (
    "om-oss", "om_oss", "about", "kontakt", "contact", "ledelse", "management",
    "team", "people", "locations", "lokasjoner", "avdelinger", "butikker",
    "news", "press", "aktuelt", "nyheter", "media", "presse", "artikler", "siste-nytt", "blogg",
    "karriere", "jobb", "careers", "vacancies", "stillinger", "ledige-stillinger", "work-with-us",
    "bli-med-pa-laget", "open-positions", "rekruttering", "jobbe-hos-oss",
)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, check_robots: bool = False):
        self.check_robots = check_robots

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        assert_public_url(newurl)
        if self.check_robots and not _robots_allowed(newurl, 4.0):
            raise urllib.error.HTTPError(newurl, 403, "robots.txt disallows redirect target", headers, fp)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and urllib.parse.urlsplit(req.full_url)[:2] != urllib.parse.urlsplit(newurl)[:2]:
            for key in ("Authorization", "Proxy-authorization", "Cookie", "Host"):
                redirected.remove_header(key)
        return redirected


_REQUEST_CONTEXT: ContextVar[Any] = ContextVar("website_request_budget", default=None)


class WebsiteBudgetHandler(urllib.request.BaseHandler):
    """Count every outgoing page, robots request and redirect in this worker."""
    def http_request(self, request: Any) -> Any:
        context = _REQUEST_CONTEXT.get()
        if context is not None:
            budget = context["budget"]
            remaining_seconds = getattr(budget, "remaining_seconds", None)
            if remaining_seconds is not None:
                remaining = remaining_seconds()
                if remaining <= 0:
                    raise urllib.error.URLError("website time budget exhausted")
                timeout = getattr(request, "timeout", None)
                if timeout is not None:
                    request.timeout = min(timeout, remaining) if isinstance(timeout, (int, float)) else remaining
            if not budget.try_start_request():
                raise urllib.error.URLError("website request budget exhausted")
            context["requests"] += 1
        return request

    https_request = http_request


SAFE_OPENER = public_opener(SafeRedirectHandler(check_robots=True), WebsiteBudgetHandler())
ROBOTS_OPENER = public_opener(SafeRedirectHandler(), WebsiteBudgetHandler())


def _safe_urlopen(request: urllib.request.Request, timeout: float):
    return SAFE_OPENER.open(request, timeout=timeout)


def normalize_homepage(value: str | None) -> str | None:
    value = str(value or "").strip()
    if not value:
        return None
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    # An organisation can register a locator or directory URL whose query
    # selects the actual local business. Preserve selectors and drop tracking.
    query = "&".join(part for part in parsed.query.split("&") if part and not (
        (key := urllib.parse.unquote_plus(part.partition("=")[0]).casefold()).startswith("utm_")
        or key in {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid"}
    ))
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.params, query, ""))


_TLD_EXTRACTOR = tldextract.TLDExtract(cache_dir=None, suffix_list_urls=())


def _registered_domain(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return ""
    try:
        ext = _TLD_EXTRACTOR(host)
        if ext.top_domain_under_public_suffix:
            return ext.top_domain_under_public_suffix
    except Exception:
        pass
    parts = [p for p in host.removeprefix("www.").split(".") if p]
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _site_identity_text(soup: BeautifulSoup) -> str:
    """Keep operator details that article-text extraction usually drops."""
    blocks = soup.select("footer, [role='contentinfo'], address")[:12]
    snippets = [block.get_text(" ", strip=True)[:1600] for block in blocks]
    legal_label = re.compile(
        r"\b(?:org\.?\s*(?:nr|nummer|no\.?|:)|organisasjonsnummer|foretaks\s*(?:nr|nummer)|organi[sz]ation\s+number|reg(?:istration)?\.?\s*(?:no\.?|number)|company\s+(?:registration\s+)?(?:no\.?|number)|VAT(?:\s*(?:no|number))?\s*[:.]?\s*(?:NO\s*)?\d|MVA\b|EHF[ -]faktura\s*:\s*ELMA)",
        re.I,
    )
    formatted_number = re.compile(r"(?<!\d)\d{3}[\s.\u00a0-]*\d{3}[\s.\u00a0-]*\d{3}(?!\d)")
    for block in soup.select("p, address, li, td, dt, dd"):
        text = block.get_text(" ", strip=True)
        if len(text) <= 1200 and legal_label.search(text):
            if text not in snippets:
                snippets.append(text)
    # Older sites often place the label in <strong> and its number in a
    # neighbouring text node inside a div, outside p/td/footer elements.
    for node in soup.find_all(string=legal_label):
        parent = node.parent
        for _ in range(4):
            if parent is None or parent.name in {"body", "html", "script", "style"}:
                break
            text = parent.get_text(" ", strip=True)
            if len(text) <= 1200 and formatted_number.search(text):
                if text not in snippets:
                    snippets.append(text)
                break
            parent = parent.parent
    return "\n".join(snippets)[:10000]


_STORE_TERMS_PATH = re.compile(
    r"(?:^|/)(?:legal-notice|salgsbetingelser|salgsvilkår|salgsvilkar|kjøpsvilkår|kjopsvilkar|"
    r"handelsbetingelser|kjøpsbetingelser|kjopsbetingelser|forretningsbetingelser|"
    r"(?:terms|vendor-terms|vilkår|vilkar)(?:-(?:and-)?(?:conditions|of-sale|of-service|of-use|betingelser))?)"
    r"(?:/|\.|$)", re.I,
)
_STORE_TERMS_LABEL = re.compile(
    r"\b(?:terms\s*(?:and|&)\s*conditions|terms of sale|salgsbetingelser|salgsvilkår|"
    r"handelsbetingelser|kjøpsbetingelser|kjøpsvilkår)\b", re.I,
)
_BRANCH_PATH = re.compile(
    r"(?:^|/)(?:verksteder?|butikker?|avdelinger?|lokasjoner?|stores?|locations?|branches|offices|filialer?)/", re.I,
)
_RECRUITMENT_INDEX_PATH = re.compile(r"/(?:ledige-stillinger|vacancies|jobs)/?$", re.I)


def _branch_links(base_url: str, soup: BeautifulSoup, company_name: str | None) -> list[str]:
    """Choose linked local company pages before broad group navigation."""
    if not company_name:
        return []

    def tokens(text: str) -> list[str]:
        folded = unicodedata.normalize("NFKD", text.casefold().replace("ø", "o").replace("æ", "ae"))
        return re.findall(r"[a-z0-9]+", "".join(c for c in folded if not unicodedata.combining(c)))

    def legal_name_tokens(text: str) -> list[str]:
        result = tokens(text)
        if result and result[-1] in {"as", "asa", "sa", "ans", "da", "enk", "nuf"}:
            result.pop()
        return result

    name_tokens = legal_name_tokens(company_name)
    if not name_tokens:
        return []
    name_keys = {"".join(name_tokens), "".join(legal_name_tokens(company_name.casefold().replace("å", "aa")))}
    name_keys = {key for key in name_keys if len(key) >= 6}
    endpoint = name_tokens[-1]
    result: dict[str, int] = {}
    base = urllib.parse.urlsplit(base_url)
    for anchor in soup.select("a[href]"):
        absolute = urllib.parse.urljoin(base_url, str(anchor["href"]))
        if not absolute.startswith(("http://", "https://")):
            continue
        url = normalize_homepage(absolute)
        if not url or url.rstrip("/") == base_url.rstrip("/"):
            continue
        parsed = urllib.parse.urlsplit(url)
        if parsed.username or (parsed.hostname or "").removeprefix("www.") != (base.hostname or "").removeprefix("www."):
            continue
        path = urllib.parse.unquote(parsed.path)
        if is_recruitment_page_url(url) or re.search(r"\.(?:pdf|xml|zip|png|jpe?g)(?:$|/)", path, re.I):
            continue
        leaf = tokens(path.rstrip("/").rsplit("/", 1)[-1])
        label = legal_name_tokens(anchor.get_text(" ", strip=True))
        if "".join(leaf) in name_keys or "".join(label) in name_keys:
            result[url] = 0
        elif len(name_tokens) > 1 and len(endpoint) >= 4 and _BRANCH_PATH.search(path) and endpoint in leaf:
            result.setdefault(url, 1)
        elif len(name_tokens) > 1 and len(endpoint) >= 5 and leaf[-1:] == [endpoint] and label[-1:] == [endpoint]:
            result.setdefault(url, 2)
    return sorted(result, key=lambda url: result[url])[:3]


_ROBOTS_CACHE: dict[str, tuple[Protego, float]] = {}
_ROBOTS_OUTCOME: ContextVar[str] = ContextVar("website_robots_outcome", default="robots_disallowed")


def _robots_status(url: str, timeout: float) -> str:
    assert_public_url(url)
    parsed = urllib.parse.urlparse(url)
    robots_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "/robots.txt", "", "", ""))
    now = time.monotonic()
    cached = _ROBOTS_CACHE.get(robots_url)
    if cached and now - cached[1] < 86400:
        return "allowed" if cached[0].can_fetch(url, USER_AGENT) else "robots_disallowed"

    try:
        request = urllib.request.Request(robots_url, headers={"User-Agent": USER_AGENT})
        with ROBOTS_OPENER.open(request, timeout=min(timeout, 4.0)) as response:
            raw = response.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            raw = raw[:512 * 1024].rsplit(b"\n", 1)[0]
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            return "robots_access_denied"
        if exc.code not in {404, 410}:
            return "robots_unavailable"
        raw = b""
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            return "robots_timeout"
        return "request_budget_exhausted" if str(exc.reason) == "website request budget exhausted" else "robots_unavailable"
    except TimeoutError:
        return "robots_timeout"
    except (OSError, ValueError):
        return "robots_unavailable"
    parser = Protego.parse(raw.decode("utf-8-sig", errors="replace"))
    _ROBOTS_CACHE[robots_url] = (parser, now)
    return "allowed" if parser.can_fetch(url, USER_AGENT) else "robots_disallowed"


def _robots_allowed(url: str, timeout: float) -> bool:
    outcome = _robots_status(url, timeout)
    _ROBOTS_OUTCOME.set(outcome)
    return outcome == "allowed"


def _social_links(base_url: str, soup: BeautifulSoup) -> list[dict[str, str]]:
    found: dict[tuple[str, str], dict[str, str]] = {}
    candidates = [str(node.get("href") or "") for node in soup.select("a[href]")]
    candidates.extend(str(node.get("data-href") or "") for node in soup.select("[data-href]"))
    candidates.extend(str(node.get("src") or "") for node in soup.select("iframe[src]"))
    for candidate in candidates:
        url = urllib.parse.urljoin(base_url, candidate)
        parsed_candidate = urllib.parse.urlparse(url)
        if (parsed_candidate.hostname or "").casefold().removeprefix("www.") == "facebook.com" and parsed_candidate.path.startswith("/plugins/"):
            embedded = urllib.parse.parse_qs(parsed_candidate.query).get("href", [])
            if embedded:
                url = embedded[0]
        normalized = normalize_social_url(url)
        if not normalized:
            continue
        found[(normalized["platform"], normalized["url"])] = normalized
    return sorted(found.values(), key=lambda item: (item["platform"], item["url"]))


def _press_release_links(soup: BeautifulSoup) -> list[str]:
    return list(dict.fromkeys(
        url for node in soup.select("a[href]")
        if (url := str(node["href"])) and cision_release_channel(url)
    ))[:4]


def structured_social_links(value: Any) -> list[dict[str, str]]:
    found: dict[tuple[str, str], dict[str, str]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            same_as = node.get("sameAs")
            urls = same_as if isinstance(same_as, list) else [same_as]
            for raw in urls:
                if not isinstance(raw, str):
                    continue
                normalized = normalize_social_url(raw.strip())
                if normalized:
                    found[(normalized["platform"], normalized["url"])] = normalized
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return sorted(found.values(), key=lambda item: (item["platform"], item["url"]))


def normalize_social_url(url: str) -> dict[str, str] | None:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    platform = next((label for domain, label in SOCIAL_HOSTS.items() if host == domain or host.endswith("." + domain)), None)
    if not platform:
        return None
    parts = [part.strip() for part in parsed.path.split("/") if part.strip()]
    lowered = [part.casefold() for part in parts]
    rejected_first = {
        "facebook": {"sharer", "sharer.php", "share.php", "dialog", "policy.php", "privacy", "events", "groups", "plugins"},
        "instagram": {"p", "reel", "reels", "stories", "explore"},
        "x": {"intent", "share", "home", "search", "i"},
    }
    if not parts or lowered[0] in rejected_first.get(platform, set()):
        return None
    if platform == "facebook" and lowered[0] == "profile.php":
        return None
    if platform == "linkedin" and (lowered[0] != "company" or len(parts) < 2):
        return None
    if platform == "youtube" and lowered[0] not in {"channel", "user", "c"} and not parts[0].startswith("@"):
        return None
    if host == "youtu.be":
        return None
    if platform == "tiktok" and not parts[0].startswith("@"):
        return None
    if platform == "x" and len(parts) != 1:
        return None
    canonical_host = {
        "linkedin": "linkedin.com",
        "facebook": "facebook.com",
        "instagram": "instagram.com",
        "x": "x.com",
        "youtube": "youtube.com",
        "tiktok": "tiktok.com",
    }[platform]
    if platform == "linkedin":
        parts = parts[:2]
    elif platform == "youtube":
        parts = parts[:1] if parts[0].startswith("@") else parts[:2]
    return {"platform": platform, "url": f"https://{canonical_host}/{'/'.join(parts)}"}


NORWEGIAN_MONTHS = {
    "januar": "01", "februar": "02", "mars": "03", "april": "04", "mai": "05", "juni": "06",
    "juli": "07", "august": "08", "september": "09", "oktober": "10", "november": "11", "desember": "12",
    "jan": "01", "feb": "02", "mar": "03", "apr": "04", "jun": "06", "jul": "07", "aug": "08",
    "sep": "09", "okt": "10", "nov": "11", "des": "12",
}


def extract_date_from_text(text: str) -> str | None:
    if not text:
        return None
    m = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:\b|T)", text)
    if m:
        return f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(20\d{2})\b", text)
    if m:
        return f"{m.group(3)}-{m.group(2).zfill(2)}-{m.group(1).zfill(2)}"
    m = re.search(r"\b(\d{1,2})\.?\s+([a-zA-ZæøåÆØÅ]+)\.?\s+(20\d{2})\b", text)
    if m:
        month_str = m.group(2).lower()
        if month_str in NORWEGIAN_MONTHS:
            return f"{m.group(3)}-{NORWEGIAN_MONTHS[month_str]}-{m.group(1).zfill(2)}"
    m = re.search(r"/(202[0-6])/(\d{2})/", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-01"
    return None


def extract_job_deadline(text: str) -> str | None:
    """Read an explicitly labelled application deadline from the advert."""
    match = re.search(r"\b(?:søknadsfrist(?:en)?|application (?:deadline|end date)|søk (?:senest|innen)|apply by)\b\s*:?\s*(.{1,40})|\bdeadline\s*:\s*(.{1,40})", text, re.I)
    if not match:
        return None
    # An archive path with a month has no exact deadline.
    date = parse_iso_date(extract_date_from_text(re.sub(r"/20\d{2}/\d{2}/", " ", match[1] or match[2])))
    return date.isoformat() if date else None


def extract_feed_news(feed_bytes: bytes, feed_url: str, base_url: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    feed_sha = hashlib.sha256(feed_bytes).hexdigest()
    try:
        root = ET.fromstring(feed_bytes)
    except Exception:
        return []

    # RSS 2.0 (<channel><item>)
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        if not title or not link or len(title) < 8:
            continue
        abs_link = urllib.parse.urljoin(base_url, link)
        norm_date = None
        if pub:
            try:
                norm_date = parsedate_to_datetime(pub).astimezone(timezone.utc).date().isoformat()
            except Exception:
                pass
        if not norm_date:
            norm_date = extract_date_from_text(abs_link) or extract_date_from_text(pub)
        if not norm_date:
            continue

        items.append({
            "title": title[:200],
            "url": abs_link,
            "verification": "feed_listing",
            "article_url": abs_link,
            "source_url": feed_url,
            "published_at": norm_date,
            "excerpt": (item.findtext("description") or title)[:300],
            "content_sha256": feed_sha,
        })

    # Atom (<feed><entry>)
    atom_entries = root.findall(".//{http://www.w3.org/2005/Atom}entry") or root.findall(".//entry")
    for entry in atom_entries:
        title = (
            entry.findtext("{http://www.w3.org/2005/Atom}title")
            or entry.findtext("title")
            or ""
        ).strip()
        link_el = entry.find("{http://www.w3.org/2005/Atom}link")
        if link_el is None:
            link_el = entry.find("link")
        link = link_el.get("href") if link_el is not None else ""
        pub = (
            entry.findtext("{http://www.w3.org/2005/Atom}published")
            or entry.findtext("published")
            or entry.findtext("{http://www.w3.org/2005/Atom}updated")
            or entry.findtext("updated")
            or ""
        ).strip()
        if not title or not link or len(title) < 8:
            continue
        abs_link = urllib.parse.urljoin(base_url, link)
        norm_date = None
        if pub:
            m = re.match(r"^(\d{4}-\d{2}-\d{2})", pub)
            if m:
                norm_date = m.group(1)
        if not norm_date:
            norm_date = extract_date_from_text(abs_link) or extract_date_from_text(pub)
        if not norm_date:
            continue

        items.append({
            "title": title[:200],
            "url": abs_link,
            "verification": "feed_listing",
            "article_url": abs_link,
            "source_url": feed_url,
            "published_at": norm_date,
            "excerpt": title[:300],
            "content_sha256": feed_sha,
        })

    return items


def extract_wp_json_news(raw_bytes: bytes, api_url: str, base_url: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    feed_sha = hashlib.sha256(raw_bytes).hexdigest()
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if not isinstance(data, list):
            return []
        import html as py_html
        for post in data[:20]:
            if not isinstance(post, dict):
                continue
            title_obj = post.get("title") or {}
            raw_title = title_obj.get("rendered") if isinstance(title_obj, dict) else str(title_obj or "")
            title = py_html.unescape(BeautifulSoup(raw_title, "html.parser").get_text(" ", strip=True) if "<" in raw_title else raw_title).strip()
            link = str(post.get("link") or "").strip()
            pub = str(post.get("date") or post.get("date_gmt") or "")
            pub_date = pub[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", pub) else extract_date_from_text(pub)
            if not title or len(title) < 5 or not link or not pub_date:
                continue
            if _registered_domain(link) != _registered_domain(base_url):
                continue
            if is_hub_url(link):
                continue
            excerpt_obj = post.get("excerpt") or {}
            raw_excerpt = excerpt_obj.get("rendered") if isinstance(excerpt_obj, dict) else str(excerpt_obj or "")
            clean_excerpt = BeautifulSoup(raw_excerpt, "html.parser").get_text(" ", strip=True)[:300] if raw_excerpt else title[:300]
            items.append({
                "title": title[:200],
                "url": link,
                "verification": "feed_listing",
                "article_url": link,
                "source_url": api_url,
                "published_at": pub_date,
                "excerpt": clean_excerpt,
                "content_sha256": feed_sha,
                "wordpress_post_id": post.get("id"),
                "wordpress_publication_date": pub,
            })
    except Exception:
        pass
    return items


def extract_website_news(page_url: str, soup: BeautifulSoup, raw_html: str, page_sha256: str | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    lower_url = page_url.lower()
    if is_website_policy_page(page_url) or is_recruitment_page_url(page_url):
        return []
    if any(k in lower_url for k in ["/career", "/karriere", "/jobb", "/stilling", "/vacanc", "/work-with-us", "/ledige-stillinger"]):
        return []
    is_news_page = any(k in lower_url for k in ["aktuelt", "nyhet", "nyhend", "news", "press", "pressemelding", "innsikt", "blogg", "media", "artikkel", "articles", "siste-nytt"])
    real_page_sha = page_sha256 or hashlib.sha256(raw_html.encode("utf-8", errors="replace")).hexdigest()

    page_meta_date = None
    for meta_sel in (
        'meta[property="article:published_time"]',
        'meta[name="publish-date"]',
        'meta[name="DC.date.issued"]',
    ):
        m_node = soup.select_one(meta_sel)
        if m_node and m_node.get("content"):
            c_val = str(m_node.get("content")).strip()
            page_meta_date = extract_date_from_text(c_val) or (c_val[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", c_val) else None)
            if page_meta_date:
                break

    selectors = [
        "article", ".article", ".post", ".news-item", ".post-excerpt",
        "[class*='news']", "[class*='aktuelt']", "[class*='nyhet']",
        ".card", ".entry",
    ]
    candidate_elements = soup.select(", ".join(selectors)) if is_news_page else soup.find_all("article")

    for container in candidate_elements:
        h = container.find(["h1", "h2", "h3", "h4"])
        if not h:
            continue
        title = h.get_text(" ", strip=True)
        if len(title) < 8 or len(title) > 200 or title.casefold() in seen_titles:
            continue
        if any(skip in title.casefold() for skip in ["meny", "kontakt", "om oss", "les mer", "vis alle", "søk", "filter", "del på"]):
            continue
        a = container.find("a", href=True) or h.find("a", href=True) or h.find_parent("a", href=True)
        link = urllib.parse.urljoin(page_url, a["href"]) if a else page_url
        if link.startswith(("tel:", "mailto:", "javascript:", "#")):
            continue
        if any(k in link.lower() for k in ["/career", "/karriere", "/jobb", "/stilling", "/vacanc"]):
            continue
        if _registered_domain(link) != _registered_domain(page_url):
            link = page_url

        time_tag = container.find("time")
        pub_date = None
        if time_tag:
            pub_date = time_tag.get("datetime") or extract_date_from_text(time_tag.get_text(" ", strip=True))
        if not pub_date:
            pub_date = extract_date_from_text(container.get_text(" ", strip=True))
        if not pub_date:
            # Only a date carried by the item itself (or its URL) counts; a hub page's
            # modified/published meta tag is not the article's publication date.
            pub_date = extract_date_from_text(link)

        if not pub_date or link.rstrip("/") == page_url.rstrip("/"):
            continue

        item_url = link
        seen_titles.add(title.casefold())
        items.append({
            "title": title,
            "url": item_url,
            "verification": "site_listing",
            "article_url": link,
            "source_url": page_url.rstrip("/"),
            "published_at": pub_date,
            "excerpt": container.get_text(" ", strip=True)[:300],
            "content_sha256": real_page_sha,
        })
        if len(items) >= 10:
            break

    # Fallback for news hub pages (/aktuelt, /nyheter) where headings are direct h2/h3 links
    if len(items) < 10:
        for h in soup.find_all(["h2", "h3"]):
            title = h.get_text(" ", strip=True)
            if len(title) < 8 or len(title) > 200 or title.casefold() in seen_titles:
                continue
            if any(skip in title.casefold() for skip in ["meny", "kontakt", "om oss", "les mer", "vis alle", "søk", "filter", "del på", "cookie", "personvern"]):
                continue
            a = h.find("a", href=True) or h.find_parent("a", href=True)
            if not a:
                parent_box = h.find_parent(["div", "li", "section"])
                a = parent_box.find("a", href=True) if parent_box else None
            if not a:
                continue
            link = urllib.parse.urljoin(page_url, a["href"])
            if link.startswith(("tel:", "mailto:", "javascript:", "#")) or _registered_domain(link) != _registered_domain(page_url):
                continue
            if not is_news_page and not re.search(
                r"/(?:aktuelt|nyheter|nyhende|news|newsroom|presse|press|artikler|articles|blogg)/[^/]+", urllib.parse.urlsplit(link).path, re.I,
            ):
                continue
            if any(k in link.lower() for k in ["/career", "/karriere", "/jobb", "/stilling", "/vacanc"]):
                continue
            if link.rstrip("/") == page_url.rstrip("/") or is_hub_url(link):
                continue
            card_text = title
            card_date = None
            for card in list(h.parents)[:4]:
                if card.name in {"body", "main", "html"} or len(card.find_all(["h2", "h3"], limit=2)) > 1:
                    break
                card_text = card.get_text(" ", strip=True)
                if len(card_text) > 650:
                    break
                if card_date := extract_date_from_text(card_text):
                    break
            card_date = card_date or extract_date_from_text(link)
            seen_titles.add(title.casefold())
            items.append({
                "title": title,
                "url": link,
                "verification": "site_listing",
                "article_url": link,
                "source_url": page_url.rstrip("/"),
                "published_at": card_date,
                "excerpt": card_text[:300],
                "content_sha256": real_page_sha,
            })
            if len(items) >= 10:
                break

    if not items and (is_news_page or page_meta_date) and not is_hub_url(page_url):
        h1 = soup.find("h1")
        raw_title = h1.get_text(" ", strip=True) if h1 else (soup.title.get_text(" ", strip=True) if soup.title else "")
        if len(raw_title) >= 5 and not any(skip in raw_title.casefold() for skip in ["om oss", "kontakt", "cookie", "personvern", "meny", "forside"]):
            title = raw_title.split(" - ")[0].split(" | ")[0].strip()
            pub_date = page_meta_date
            if pub_date and title.casefold() not in {"nyheter", "aktuelt", "news", "presse", "pressemeldinger", "siste nytt"}:
                items.append({
                    "title": title[:200],
                    "url": page_url,
                    "source_url": page_url,
                    "published_at": pub_date,
                    "verification": "site_listing",
                    "excerpt": (soup.find("main") or soup.find("article") or soup).get_text(" ", strip=True)[:300],
                    "content_sha256": real_page_sha,
                })

    # Some company newsrooms publish complete announcements inline. Cite the
    # actual newsroom document rather than a product PDF or a guessed permalink.
    if not items and is_news_page:
        for heading in soup.select("td strong, article h2, article h3"):
            date_text, separator, title = heading.get_text(" ", strip=True).partition(":")
            if not separator or not re.fullmatch(r"\d{1,2}\.?\s+[^\W\d_]+\s+20\d{2}", date_text.strip()):
                continue
            date = extract_date_from_text(date_text)
            container = heading.find_parent(["td", "article"])
            body = container.get_text(" ", strip=True) if container else ""
            if not date or len(title.strip()) < 12 or len(body) < len(date_text) + len(title) + 30:
                continue
            items.append({
                "title": title.strip(), "url": page_url, "source_url": page_url,
                "published_at": date, "verification": "inline_newsroom",
                "content_sha256": real_page_sha, "excerpt": body[:300],
            })
            if len(items) == 3:
                break
    return items


def extract_website_jobs(page_url: str, soup: BeautifulSoup, raw_html: str, page_sha256: str | None = None) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    page_segments = [part.casefold() for part in urllib.parse.urlsplit(page_url).path.split("/") if part]
    main = soup.select_one("main, [role=main], article") or soup.body or soup
    named_job_index = any(part.endswith(("-jobs", "-jobber")) for part in page_segments)
    job_index = (named_job_index or is_recruitment_page_url(page_url)) and any(
        is_recruitment_index_label(node.get_text(" ", strip=True)) for node in main.select("h1,h2")[:8]
    )
    is_career_page = job_index or any(k in page_url.lower() for k in ["stilling", "karriere", "jobb", "career", "vacanc", "work-with-us", "bli-med", "open-position", "rekruttering", "jobbe-hos-oss"])
    real_page_sha = page_sha256 or hashlib.sha256(raw_html.encode("utf-8", errors="replace")).hexdigest()

    selectors = [
        "[class*='job']", "[class*='stilling']", "[class*='vacancy']",
        ".position", ".opening",
    ]
    candidate_elements = soup.select(", ".join(selectors)) if is_career_page else []
    generic_job_titles = {
        "vacancies", "offene stellen", "jobb hos oss", "jobbe hos oss", "ledige stillinger",
        "karriere", "careers", "careers in", "work with us", "join our team", "our purpose",
        "contact us about careers", "meet the summer interns", "discover the stories",
        "åpen søknad", "open application",
    }

    for container in candidate_elements:
        h = container.find(["h2", "h3", "h4", "h5", "a"])
        if not h:
            continue
        title = h.get_text(" ", strip=True)
        if len(title) < 5 or len(title) > 150:
            continue
        lower_t = title.casefold()
        if lower_t in generic_job_titles or any(
            skip in lower_t
            for skip in [
                "meny", "kontakt", "om oss", "cookie", "personvern", "vis alle",
                "hopp til", "skip to", "hovedinnhold", "our purpose", "contact us",
                "discover the stories", "about us",
            ]
        ):
            continue
        a = (container if container.name == "a" and container.get("href") else None) or container.find("a", href=True)
        if a is None and h.name == "a" and h.get("href"):
            a = h
        link = urllib.parse.urljoin(page_url, a["href"]) if a else page_url
        if link.startswith(("tel:", "mailto:", "javascript:", "#")):
            continue
        if any(bad in link.lower() for bad in ["/about-us", "/magazine", "/contact", "/kontakt", "/om-oss"]):
            continue
        key = link.split("#", 1)[0].rstrip("/").casefold()
        if key in seen_urls:
            continue
        seen_urls.add(key)
        jobs.append({
            "title": title,
            "url": link,
            "source_url": page_url,
            "published_at": extract_date_from_text(container.get_text(" ", strip=True)) or None,
            "excerpt": container.get_text(" ", strip=True)[:300],
            "content_sha256": real_page_sha,
            "kind": "listing_card",
            "requires_ad_verification": True,
        })
        if len(jobs) >= 8:
            break

    # Detect Norwegian and international ATS portals (Webcruiter, Jobbnorge, Teamtailor, Recman, Easycruit, Finn, ReachMee, Talentech, etc.)
    ats_domains = (
        "webcruiter.no", "webcruiter.com", "jobbnorge.no", "teamtailor.com",
        "recman.no", "recman.io", "career.recman.no", "easycruit.com", "reachmee.com",
        "finn.no/jobb", "finn.no/job/", "finn.no/stilling", "finnkode=", "workbuster.com", "workbuster.se",
        "varbi.com", "jobylon.com", "homerun.co", "talentech.com", "talentech.io",
        "karriere.no", "personio.de", "personio.com", "bamboohr.com", "lever.co",
        "greenhouse.io", "ashbyhq.com", "workable.com", "smartrecruiters.com", "arbeidsplassen.nav.no/stillinger/stilling/",
        "myworkdayjobs.com",
    )
    candidate_elements = soup.select("a[href]") + soup.select("iframe[src]")
    for anchor in candidate_elements:
        href = str(anchor.get("href") or anchor.get("src") or "").strip()
        resolved_href = urllib.parse.urljoin(page_url, href)
        parsed_link = urllib.parse.urlsplit(resolved_href)
        resolved_path = parsed_link.path
        link_label = anchor.get_text(" ", strip=True)
        job_entry_link = job_index and (anchor.find_parent(["h2", "h3", "h4", "h5"]) or (
            named_job_index and anchor.find_parent("div", class_="entry-content")
            and any(isinstance(sibling, Tag) and sibling.name == "hr" for sibling in anchor.parent.children)
        ))
        company_job_link = bool(job_entry_link and len(link_label) >= 6
                                and link_label.casefold() not in {"read more", "les mer"}
                                and not is_generic_job_title(link_label)
                                and not is_hub_url(resolved_href)
                                and parsed_link.scheme == "https"
                                and parsed_link.hostname == urllib.parse.urlsplit(page_url).hostname
                                and not parsed_link.query and not parsed_link.fragment
                                and (named_job_index
                                     or re.search(r"/(?:job|jobs|stilling|stillinger)/", resolved_path, re.I)))
        nav_search_link = (
            is_career_page and parsed_link.scheme == "https"
            and parsed_link.netloc == "arbeidsplassen.nav.no" and resolved_path.rstrip("/") == "/stillinger"
            and bool(urllib.parse.parse_qs(parsed_link.query).get("q"))
        )
        same_site_job = (
            is_career_page and _registered_domain(resolved_href) == _registered_domain(page_url)
            and resolved_href.rstrip("/") != page_url.rstrip("/")
            and bool(re.search(r"/(?:jobs/[0-9]+(?:-[^/]+)?|job/(?:[0-9]+|[^/]+-jid-[0-9]+)|career[s]?/openings/[^/]+|ledig-stilling(?:-[0-9]+)?|ledige-stillinger-[^/]+|(?:ledige-stillinger|stillinger|jobb|jobb-hos-oss|jobbe-hos-oss)/[^/]+)/?$", resolved_path, re.I))
        )
        linked_careers_host = (
            urllib.parse.urlsplit(resolved_href).scheme == "https"
            and (urllib.parse.urlsplit(resolved_href).hostname or "").split(".")[0] in {"careers", "karriere", "jobs", "jobb"}
            and _registered_domain(resolved_href) == _registered_domain(page_url)
        )
        if (company_job_link or same_site_job or linked_careers_host or nav_search_link or any(ats in href.lower() for ats in ats_domains)) and not href.startswith(("tel:", "mailto:", "javascript:", "#")):
            clean_href = urllib.parse.urljoin(page_url, href)
            parsed_ats = urllib.parse.urlparse(clean_href)
            a_text = anchor.get_text(" ", strip=True) or anchor.get("title") or ""
            
            # Intelligent title decoding from URL slug if anchor text is generic
            generic_texts = {"les mer", "søk her", "søk stilling", "apply here", "apply", "klikk her", "se stillinger", "open positions", "ledige stillinger"}
            if len(a_text) < 4 or a_text.casefold() in generic_texts:
                slug = parsed_ats.path.strip("/").split("/")[-1]
                slug_clean = re.sub(r"^[0-9_-]+|[0-9_-]+$", "", slug)
                slug_clean = re.sub(r"[-_]+", " ", slug_clean).strip()
                if len(slug_clean) >= 4 and not slug_clean.isdigit():
                    a_text = slug_clean.title()
                else:
                    ats_host = parsed_ats.netloc.removeprefix("www.")
                    a_text = f"Ledig stilling ({ats_host})"

            key = clean_href.split("#", 1)[0].rstrip("/").casefold()
            if key not in seen_urls:
                seen_urls.add(key)
                jobs.append({
                    "title": a_text[:120],
                    "url": clean_href,
                    "source_url": page_url,
                    "published_at": None,
                    "excerpt": f"Link to recruitment ATS page {clean_href} found on {page_url}",
                    "content_sha256": real_page_sha,
                    "kind": "scoped_listing_card" if company_job_link else "ats_ad",
                    "requires_ad_verification": True,
                })
                if len(jobs) >= 8:
                    break

    return jobs


def _jsonld_jobs(metadata: dict[str, Any], page_url: str, page_sha256: str | None = None) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            kind = node.get("@type")
            kinds = set(kind if isinstance(kind, list) else [kind])
            if "JobPosting" in kinds and (node.get("title") or node.get("name")):
                title = str(node.get("title") or node.get("name") or "").strip()
                pub = str(node.get("datePosted") or "")
                pub_iso = extract_date_from_text(pub) or (pub[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", pub) else None)
                url = urllib.parse.urljoin(page_url, str(node.get("url") or "")) if node.get("url") else page_url
                excerpt = str(node.get("description") or node.get("responsibilities") or "")[:300]
                digest = page_sha256 or ""
                hiring = node.get("hiringOrganization")
                hiring_name = str(hiring.get("name") or "") if isinstance(hiring, dict) else str(hiring or "")
                identifier = hiring.get("identifier") if isinstance(hiring, dict) else None
                if isinstance(identifier, dict):
                    employer_org = str(identifier.get("value") or identifier.get("@id") or "")
                else:
                    employer_org = str(identifier or "")
                jobs.append({
                    "title": title,
                    "url": url,
                    "source_url": page_url,
                    "published_at": pub_iso,
                    "excerpt": excerpt,
                    "content_sha256": digest,
                    "kind": "jsonld_job",
                    "hiring_org": hiring_name,
                    "employer_org": re.sub(r"\D", "", employer_org),
                    "valid_through": str(node.get("validThrough") or "")[:10] or None,
                    "employment_type": node.get("employmentType"),
                })
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(metadata.get("json-ld", []))
    walk(metadata.get("microdata", []))
    return jobs


def _jsonld_news(metadata: dict[str, Any], page_url: str, page_sha256: str | None = None) -> list[dict[str, Any]]:
    if is_recruitment_page_url(page_url) or is_website_policy_page(page_url):
        return []
    articles: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            kind = node.get("@type")
            kinds = set(kind if isinstance(kind, list) else [kind])
            if kinds & {"NewsArticle", "Article", "BlogPosting"} and (node.get("headline") or node.get("name")):
                title = str(node.get("headline") or node.get("name") or "").strip()
                pub = str(node.get("datePublished") or "")
                pub_iso = extract_date_from_text(pub) or (pub[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", pub) else None)
                url = urllib.parse.urljoin(page_url, str(node.get("url") or "")) if node.get("url") else page_url
                excerpt = str(node.get("description") or node.get("articleBody") or "")[:300]
                digest = page_sha256 or ""
                if pub_iso:
                    articles.append({
                        "title": title,
                        "url": url,
                        "source_url": page_url,
                        "published_at": pub_iso,
                        "excerpt": excerpt,
                        "content_sha256": digest,
                        "verification": "site_listing",
                    })
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(metadata.get("json-ld", []))
    walk(metadata.get("microdata", []))
    return articles


def _article_publication_date(soup: BeautifulSoup, page_url: str, structured_articles: list[dict[str, Any]]) -> str | None:
    for item in structured_articles:
        if str(item.get("url") or "").rstrip("/") == page_url.rstrip("/"):
            date = parse_iso_date(item.get("published_at"))
            if date:
                return date.isoformat()
    for node in soup.select('meta[property="article:published_time"], meta[name="publish-date"], '
                            'meta[name="DC.date.issued"], [itemprop="datePublished"]'):
        value = str(node.get("content") or node.get("datetime") or node.get_text(" ", strip=True))
        date = parse_iso_date(value) or parse_iso_date(extract_date_from_text(value))
        if date:
            return date.isoformat()
    if is_hub_url(page_url):
        return None
    heading = soup.select_one("article h1, main h1") or soup.find("h1")
    if heading and not heading.find_parent(["footer", "nav", "aside"]):
        # Publication dates are often a sibling above the headline. Limit
        # this to the headline's own header and explicitly marked date nodes.
        header = heading.parent
        for node in header.select(
            "time[pubdate], time.published, time.entry-date, .published-date, "
            ".publication-date, .article-date, .news-article-date, .post-date"
        ):
            if node.find_parent(["footer", "nav", "aside"]) or node.find_parent(["h2", "h3"]):
                continue
            if set(node.get("class") or []) & {"updated", "modified", "date-modified"}:
                continue
            value = str(node.get("datetime") or node.get_text(" ", strip=True))
            if len(value) <= 48 and "/" not in value:
                date = parse_iso_date(value) or parse_iso_date(extract_date_from_text(value))
                if date:
                    return date.isoformat()
        for element in heading.find_all_next(["h1", "h2", "p", "span", "time", "small", "div"], limit=24):
            if element.name in {"h1", "h2"} or element.find_parent(["footer", "nav", "aside"]):
                break
            text = element.get_text(" ", strip=True)
            label = re.fullmatch(r"(?:publisert|published)(?:\s+(?:den|on))?\s*:?\s*(.{1,60})", text, re.I)
            if label and (date := parse_iso_date(extract_date_from_text(label[1]))):
                return date.isoformat()
    return None


def _wordpress_date_evidence(article: dict, post: dict, listing: dict) -> dict | None:
    endpoint = urllib.parse.urlsplit(str(article.get("wordpress_post_url") or ""))
    feed = urllib.parse.urlsplit(str(listing.get("url") or ""))
    post_id = post.get("wordpress_post_id")
    published = parse_iso_date(post.get("published_at"))
    if (not isinstance(post_id, int) or post_id < 1 or not published or endpoint.scheme != "https"
            or endpoint.netloc != feed.netloc
            or not feed.path.rstrip("/").endswith("/wp-json/wp/v2/posts")
            or endpoint.path.rstrip("/") != feed.path.rstrip("/") + f"/{post_id}"
            or not listing.get("retrieved_at") or not listing.get("content_sha256")
            or str(post.get("url") or "").rstrip("/") != str(article.get("url") or "").rstrip("/")):
        return None
    return {"source_url": listing["url"], "content_sha256": listing["content_sha256"],
            "retrieved_at": listing["retrieved_at"], "source_record_key": str(post_id),
            "literal_excerpt": str(post["wordpress_publication_date"]), "published_at": published.isoformat()}


def _discover_sitemap_urls(base_url: str, timeout: float = 3.0) -> tuple[list[str], list[str]]:
    """Discovers news and career URLs from /sitemap.xml (and nested sitemaps) if available."""
    news_urls: list[str] = []
    career_urls: list[str] = []
    parsed = urllib.parse.urlparse(base_url)
    sitemap_url = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "/sitemap.xml", "", "", ""))
    try:
        if not _robots_allowed(sitemap_url, timeout):
            return news_urls, career_urls
        req = urllib.request.Request(sitemap_url, headers={"User-Agent": USER_AGENT})
        with _safe_urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("content-type", "").lower()
            if "xml" in content_type or "text" in content_type or "/sitemap" in resp.geturl().lower():
                raw_xml = resp.read(1_000_000).decode("utf-8", errors="replace")
                locs = re.findall(r"<loc>(https?://[^<]+)</loc>", raw_xml, re.I)

                # If sitemap index with nested sitemaps, probe post/news/career sub-sitemap
                if "<sitemap>" in raw_xml.lower():
                    sub_sitemaps = re.findall(r"<sitemap>\s*<loc>(https?://[^<]+)</loc>", raw_xml, re.I)
                    for sub_url in sub_sitemaps[:2]:
                        sub_url = sub_url.strip()
                        if any(t in sub_url.lower() for t in ["post", "news", "nyhet", "karriere", "jobb"]):
                            try:
                                if not _robots_allowed(sub_url, timeout):
                                    continue
                                sub_req = urllib.request.Request(sub_url, headers={"User-Agent": USER_AGENT})
                                with _safe_urlopen(sub_req, timeout=timeout) as sub_resp:
                                    sub_xml = sub_resp.read(500_000).decode("utf-8", errors="replace")
                                    locs.extend(re.findall(r"<loc>(https?://[^<]+)</loc>", sub_xml, re.I))
                            except Exception:
                                pass

                news_terms = ("/nyhet", "/news", "/aktuelt", "/presse", "/pressemelding", "/artikkel", "/article", "/blogg", "/siste-nytt")
                career_terms = ("/karriere", "/career", "/jobb", "/stilling", "/vacanc", "/ledig")
                candidate_news = [l.strip() for l in locs if any(t in l.lower() for t in news_terms)]
                leaf_news = [l for l in candidate_news if len(l.strip("/").split("/")) > 4 and "-" in l.strip("/").split("/")[-1]]
                candidate_careers = [l.strip() for l in locs if any(t in l.lower() for t in career_terms)]

                for l in (leaf_news or candidate_news):
                    if l not in news_urls and len(news_urls) < 6:
                        news_urls.append(l)

                for l in candidate_careers:
                    if l not in career_urls and len(career_urls) < 4:
                        career_urls.append(l)
    except Exception:
        pass
    return news_urls, career_urls


def norwegian_presence_path(url: str) -> str | None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return None
    path = parts.path.casefold().strip("/").split("/")
    if len(path) < 2 or path[0] not in {"no", "nb-no", "en-no", "no-no", "nb"}:
        return None
    if not any(re.match(r"(?:contact|kontakt|legal|business-information|privacy|personvern|terms|imprint|company-information|about|om-oss|leverandorinformasjon|leverandørinformasjon)(?:[-.]|$)", part) for part in path[1:]):
        return None
    return f"{parts.scheme}://{parts.netloc}/{path[0]}/"


def _norwegian_presence_links(base_url: str, soup: BeautifulSoup) -> list[str]:
    host = urllib.parse.urlsplit(base_url).hostname
    candidates = {}
    for anchor in soup.select("a[href]"):
        try:
            link = urllib.parse.urlsplit(urllib.parse.urljoin(base_url, str(anchor["href"])))
            candidate = link._replace(query="", fragment="").geturl()
            if link.hostname != host or not norwegian_presence_path(candidate):
                continue
        except ValueError:
            continue
        priority = 0 if re.search(r"\b(?:legal|business-information|company-information|imprint)", link.path, re.I) else 1
        candidates[candidate] = priority
    return sorted(candidates, key=lambda url: (candidates[url], url))[:8]


def _linked_newsrooms(base_url: str, soup: BeautifulSoup) -> list[str]:
    domain = _registered_domain(base_url)
    urls = {}
    for anchor in soup.select("a[href]"):
        try:
            url = urllib.parse.urlsplit(urllib.parse.urljoin(base_url, str(anchor["href"])))
        except ValueError:
            continue
        if (url.scheme == "https" and _registered_domain(url.geturl()) == domain
                and re.search(r"/(?:newsroom|news-center|news|nyheter|nyhende|aktuelt|media|presse|press|blog|blogg)/?$", url.path, re.I)):
            urls[url._replace(query="", fragment="").geturl()] = None
    return list(urls)[:8]


def _news_translation_metadata(soup: BeautifulSoup, url: str) -> dict[str, str]:
    """Use an article's same-site language alternates as a stable story identifier."""
    domain = _registered_domain(url)
    variants = []
    for element in soup.select('link[rel="alternate"][hreflang][href]'):
        language = str(element["hreflang"]).casefold().split("-", 1)[0]
        if language == "x":
            continue
        try:
            link = urllib.parse.urlsplit(urllib.parse.urljoin(url, str(element["href"])))
        except ValueError:
            continue
        target = link._replace(query="", fragment="").geturl()
        if link.scheme == "https" and link.path.strip("/") and _registered_domain(target) == domain and not is_hub_url(target):
            variants.append(({"no": 0, "nb": 0, "nn": 0, "en": 1}.get(language, 2), target))
    language = str(soup.html.get("lang") or "") if soup.html else ""
    if len(variants) > 1:
        return {"story_key": min(variants)[1].rstrip("/"), "article_language": language}
    return {}


def _wordpress_posts_url(base_url: str, soup: BeautifulSoup) -> str:
    query = "per_page=20&_fields=id,link,date,date_gmt,title,excerpt"
    link = soup.find("link", rel=lambda rel: rel and "https://api.w.org/" in str(rel))
    if link and link.get("href"):
        candidate = urllib.parse.urljoin(base_url, urllib.parse.urljoin(link["href"], f"wp/v2/posts?{query}"))
    elif "wp-content" in str(soup) or "wp-includes" in str(soup):
        candidate = urllib.parse.urljoin(base_url, f"/wp-json/wp/v2/posts?{query}")
    else:
        return ""
    return candidate if candidate.startswith("https://") and _registered_domain(candidate) == _registered_domain(base_url) else ""


def _recruitment_index_links(base_url: str, soup: BeautifulSoup) -> list[str]:
    return list(dict.fromkeys(
        normalized for anchor in soup.select("a[href]")
        if (normalized := normalize_homepage(urllib.parse.urljoin(base_url, str(anchor["href"]))))
        and _registered_domain(normalized) == _registered_domain(base_url)
        and _RECRUITMENT_INDEX_PATH.search(urllib.parse.urlsplit(normalized).path)
    ))[:4]


def employer_career_links(base_url: str, soup: BeautifulSoup) -> list[str]:
    links = []
    base = urllib.parse.urlsplit(base_url)
    for anchor in soup.select("a[href]"):
        if not is_recruitment_index_label(anchor.get_text(" ", strip=True)):
            continue
        target = urllib.parse.urlsplit(urllib.parse.urljoin(base_url, str(anchor["href"])))
        if target.scheme != "https" or not target.hostname or target.username or target.password:
            continue
        if target.hostname == base.hostname and target.path.rstrip("/") == base.path.rstrip("/"):
            continue
        if target.query:
            continue
        link = target._replace(fragment="").geturl()
        if link not in links:
            links.append(link)
        if len(links) == 4:
            break
    return links


def _recruitment_table_rows(url: str, soup: BeautifulSoup) -> list[dict[str, str]]:
    if not is_recruitment_page_url(url):
        return []
    rows = []
    for row in soup.select("table tr")[:100]:
        cells = row.find_all("td", recursive=False)
        if len(cells) != 3:
            continue
        employer = " ".join(cells[0].get_text(" ", strip=True).split())
        title = " ".join(cells[1].get_text(" ", strip=True).split())
        action = cells[2].find("a", href=True)
        if not action or not (3 <= len(employer) <= 100 and 3 <= len(title) <= 130):
            continue
        if re.search(r"\b(?:søk|apply)\b", action.get_text(" ", strip=True), re.I):
            rows.append({"employer": employer, "title": title, "excerpt": row.get_text(" ", strip=True)[:300]})
    return rows


_RECRUITMENT_ACTION = re.compile(
    r"\b(?:søk(?:e)? (?:her|nå|på stillingen)|ønsker å søke|send [^.]{0,35}(?:søknad|cv)|"
    r"søknad(?:sfrist|sskjema)|apply (?:here|now)|submit (?:your|an) application)\b", re.I,
)
_RECRUITMENT_CLOSED = re.compile(
    r"\b(?:søknadsfristen (?:er )?utløpt|stillingen (?:er besatt|er trukket)|"
    r"ingen ledige stillinger|no (?:open|current) (?:jobs|positions)|"
    r"no longer accepting|position has (?:closed|been filled)|"
    r"åpen søknad|uoppfordret søknad|spontaneous application)\b", re.I,
)
_ROLE_WORD = re.compile(
    r"\b[\w-]*(?:arbeider|assistent|designer|driver|ingeniør|konsulent|leder|"
    r"montør|operatør|rådgiver|selger|sjåfør|tekniker|utvikler|veileder)(?:e|er)?\b", re.I,
)
_OPENINGS_HEADING = re.compile(r"(?:ledige stillinger|open positions|current vacancies)[ .!?]*", re.I)
_JOB_DETAIL_HEADING = re.compile(
    r"(?:kvalifikasjoner|arbeidsoppgaver|egenskaper|vi tilbyr|qualifications|responsibilities)[ .!:]*", re.I,
)


def _inline_recruitment_roles(url: str, soup: BeautifulSoup) -> list[dict[str, str]]:
    """Extract role-specific text from an employer's recruitment page."""
    if not is_recruitment_page_url(url):
        return []
    main = soup.select_one("main, [role=main], article") or soup.body or soup
    blocks = [
        (node.name, " ".join(node.stripped_strings))
        for node in main.select("h1,h2,h3,h4,h5,p,li,a")[:200]
        if not node.find_parent(["nav", "footer", "aside", "form"])
    ]
    roles: dict[str, dict[str, str]] = {}
    openings_heading = None
    handled_through = 0
    for index, (tag, text) in enumerate(blocks):
        if len(roles) >= 8:
            break
        if tag.startswith("h") and _OPENINGS_HEADING.fullmatch(text):
            openings_heading = index
        if index < handled_through or not text or _RECRUITMENT_CLOSED.search(text):
            continue
        in_openings = openings_heading is not None and index - openings_heading <= 12
        if tag.startswith("h"):
            title = text.rstrip(" .")
            if not _ROLE_WORD.search(title):
                continue
            section = [text]
            end = index + 1
            for child_tag, child_text in blocks[index + 1:index + 17]:
                if child_tag.startswith("h") and child_tag <= tag and not _JOB_DETAIL_HEADING.fullmatch(child_text):
                    break
                if child_text and child_text not in section:
                    section.append(child_text)
                end += 1
            role_text = " ".join(section)
            action = _RECRUITMENT_ACTION.search(role_text)
            if not action and not (in_openings and any(_ROLE_WORD.search(part) for part in section[1:])):
                continue
        elif tag == "p":
            mention = re.search(r"\b(?:vi søker|vi er på jakt etter)\s+(?:en |ei |et |flere )?([^.!?,:]{5,95})", text, re.I)
            if not mention:
                continue
            title = re.split(r"\s+(?:til|for|ved|hos|som)\s+", mention[1], maxsplit=1, flags=re.I)[0].strip()
            end = index + 1
            role_text = text
            action = _RECRUITMENT_ACTION.search(role_text)
            if not (in_openings or action):
                continue
        else:
            continue
        if (len(title) > 130 or is_generic_job_title(title) or not _ROLE_WORD.search(title)
                or _RECRUITMENT_CLOSED.search(role_text)):
            continue
        closing = parse_iso_date(extract_job_deadline(role_text))
        if closing and closing < datetime.now(timezone.utc).date():
            continue
        excerpt = role_text[:900]
        if action and action.end() > len(excerpt):
            excerpt = "\n".join((excerpt[:650], role_text[max(650, action.start() - 55):action.end() + 110]))
        role = {"title": title, "excerpt": excerpt}
        if closing and action and extract_job_deadline(excerpt) == closing.isoformat():
            role["application_due"] = closing.isoformat()
        roles.setdefault(title.casefold(), role)
        handled_through = end
    return list(roles.values())


def _priority_links(base_url: str, soup: BeautifulSoup, limit: int = 5, check_sitemap: bool = False,
                    company_name: str | None = None) -> list[str]:
    base_reg_domain = _registered_domain(base_url)
    career_terms = ("ledig-stilling", "ledige-stillinger", "karriere", "jobb", "careers", "vacancies", "stillinger", "work-with-us", "bli-med-pa-laget", "open-positions", "rekruttering", "jobbe-hos-oss")
    news_terms = ("aktuelt", "nyheter", "nyhende", "siste-nytt", "news", "pressemelding", "pressemeldinger", "innsikt-og-nyheter", "artikler", "articles", "blogg", "press", "presse", "media", "publikasjoner")
    about_terms = ("kontakt", "contact", "om-oss", "om_oss", "om oss", "omoss", "about", "personvern", "privacy", "legal", "vilkar", "vilkår", "terms", "ledelse", "management", "team", "people", "locations", "lokasjoner", "avdelinger", "butikker")

    career_cands: dict[str, int] = {}
    news_cands: dict[str, int] = {}
    other_cands: dict[str, int] = {}
    name_words = set(re.findall(r"[^\W_]+", (company_name or "").casefold()))
    named_overview_urls: set[str] = set()

    for link_tag in soup.find_all("link", rel=lambda r: r and "alternate" in r):
        t = (link_tag.get("type") or "").lower()
        if ("rss" in t or "atom" in t) and "oembed" not in t:
            href = link_tag.get("href")
            if href and "oembed" not in str(href).lower() and "wp-json" not in str(href).lower():
                abs_feed = urllib.parse.urljoin(base_url, href)
                if abs_feed.startswith(("http://", "https://")) and _registered_domain(abs_feed) == base_reg_domain:
                    news_cands[abs_feed] = -1

    if wp_posts_url := _wordpress_posts_url(base_url, soup):
        news_cands[wp_posts_url] = -2

    for anchor in soup.select("a[href]"):
        href = str(anchor.get("href") or "").strip()
        url = urllib.parse.urljoin(base_url, href)
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or _registered_domain(url) != base_reg_domain:
            continue
        clean = normalize_homepage(url)
        if not clean:
            continue
        if clean.rstrip("/") == base_url.rstrip("/"):
            continue

        path_lower = urllib.parse.unquote(parsed.path).casefold()
        lang_penalty = 50 if any(path_lower.startswith(f"/{lg}/") for lg in ("de", "fr", "es", "it", "pl", "nl", "ru", "zh", "ja")) else 0
        label = anchor.get_text(" ", strip=True)
        haystack = (path_lower + " " + label).casefold()
        named_overview = re.fullmatch(r"/om-([\w-]+)/?", path_lower)
        if named_overview and len(named_overview[1]) >= 3 and named_overview[1] in name_words:
            named_overview_urls.add(clean)
            other_cands[clean] = min(1 + lang_penalty, other_cands.get(clean, 1 + lang_penalty))
            continue
        if _STORE_TERMS_PATH.search(path_lower) or _STORE_TERMS_LABEL.search(label):
            score = -10 + lang_penalty
            other_cands[clean] = min(score, other_cands.get(clean, score))
            continue

        c_rank = next((i for i, t in enumerate(career_terms) if t in haystack), None)
        if c_rank is not None and not any(bad in haystack for bad in ("pa-jobb", "paa-jobb", "på-jobb", "på jobb", "faa-jobben-gjort", "få jobben gjort")):
            explicit_index = bool(_RECRUITMENT_INDEX_PATH.search(path_lower))
            score = (-3 if explicit_index else c_rank) + lang_penalty
            career_cands[clean] = min(score, career_cands.get(clean, score))
            continue

        newsroom_hub = re.search(r"(?:^|/)(?:presse|press|pressemeldinger|nyheter|nyhende|aktuelt|news|newsroom|news-center|nytt|innblikk|articles|blog|blogg)/?$", path_lower)
        n_rank = next((i for i, t in enumerate(news_terms) if t in haystack), None)
        if newsroom_hub or n_rank is not None:
            # A company press/news index is more useful than a product page
            # whose URL merely contains the word "news".
            score = (-3 if newsroom_hub else n_rank) + lang_penalty
            if newsroom_hub and not path_lower.endswith(("/media", "/media/")):
                # Category and pagination filters are weaker starting points.
                clean = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            news_cands[clean] = min(score, news_cands.get(clean, score))
            continue

        legal_path = re.search(r"(?:^|/)(?:personvern(?:[\w-]+)?|privacy(?:-[\w-]+)?)(?:/|\.|$)", path_lower)
        o_rank = -1 if legal_path else next((i for i, t in enumerate(about_terms) if t in haystack), None)
        if o_rank is not None:
            score = o_rank + lang_penalty
            other_cands[clean] = min(score, other_cands.get(clean, score))

    # Use sitemap discovery when direct navigation and feeds give neither route.
    if check_sitemap and not news_cands and not career_cands:
        s_news, s_careers = _discover_sitemap_urls(base_url)
        for u in s_careers:
            if u not in career_cands:
                career_cands[u] = 5
        for u in s_news:
            if u not in news_cands:
                news_cands[u] = 5

    sorted_careers = [u for u, _ in sorted(career_cands.items(), key=lambda x: x[1])]
    sorted_news = [u for u, _ in sorted(news_cands.items(), key=lambda x: x[1])]
    sorted_others = [u for u, _ in sorted(other_cands.items(), key=lambda x: x[1])]
    contact = next((u for u in sorted_others
                    if re.search(r"/(?:kontakt(?:-oss)?|contact(?:-us)?)(?:/|\.|$)", urllib.parse.urlsplit(u).path, re.I)), None)
    if contact and contact not in sorted_others[:2]:
        sorted_others.remove(contact)
        sorted_others.insert(1, contact)
    company_overview = next((u for u in sorted_others if u in named_overview_urls or re.search(
        r"/(?:about(?:-us)?|om-oss|konsern|group)(?:/)?$", urllib.parse.urlsplit(u).path, re.I)), None)
    identity_pages = sorted_others[:2]
    if company_overview and company_overview not in identity_pages:
        identity_pages.append(company_overview)

    selected: list[str] = []
    for bucket in (
        _branch_links(base_url, soup, company_name)[:1],
        identity_pages[:2],
        sorted_careers[:1],
        identity_pages[2:],
        sorted_news[:1],
        sorted_others,
        sorted_careers[1:],
        sorted_news[1:],
    ):
        for u in bucket:
            if u not in selected and len(selected) < limit:
                selected.append(u)

    return selected[:limit]


def _fetch_secondary_page(url: str, *, homepage_domain: str, timeout: float, max_bytes: int,
                          identity_name: str | None = None) -> tuple[dict[str, Any] | None, list[dict[str, str]], int, int, int, str | None]:
    parsed_url = urllib.parse.urlsplit(url)
    url = urllib.parse.urlunsplit((
        parsed_url.scheme, parsed_url.netloc,
        urllib.parse.quote(parsed_url.path, safe="/%:@!$&'()*+,;=-._~"),
        urllib.parse.quote(parsed_url.query, safe="=&%:@!$'()*+,;/-._~"),
        parsed_url.fragment,
    ))
    if not _robots_allowed(url, timeout):
        return None, [], 1, 0, 0, _ROBOTS_OUTCOME.get()
    started = time.monotonic()
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    try:
        with _safe_urlopen(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
            retrieved_at = utc_now()
            elapsed = int((time.monotonic() - started) * 1000)
            final_url = response.geturl()
            ctype = response.headers.get("content-type", "").lower()
            is_feed = ("xml" in ctype or "rss" in ctype or "atom" in ctype) and "html" not in ctype
            is_json = ("json" in ctype or "wp-json" in final_url) and "html" not in ctype
            if len(raw) > max_bytes or (not is_feed and not is_json and "html" not in ctype):
                return None, [], 2, len(raw), elapsed, "unsupported or oversized page"
            if _registered_domain(final_url) != homepage_domain:
                return None, [], 2, len(raw), elapsed, "redirected outside registered domain"
        page_sha = hashlib.sha256(raw).hexdigest()
        if is_feed:
            feed_news = extract_feed_news(raw, final_url, final_url)
            page = {
                "url": final_url,
                "retrieved_at": retrieved_at,
                "title": "RSS News Feed",
                "main_text_excerpt": "",
                "content_sha256": page_sha,
                "news_items": feed_news,
                "job_postings": [],
            }
            return page, [], 2, len(raw), elapsed, None
        if is_json:
            wp_news = extract_wp_json_news(raw, final_url, final_url)
            page = {
                "url": final_url,
                "retrieved_at": retrieved_at,
                "title": "Corporate CMS News Feed",
                "main_text_excerpt": "",
                "content_sha256": page_sha,
                "news_items": wp_news,
                "job_postings": [],
            }
            return page, [], 2, len(raw), elapsed, None
        page_html = raw.decode("utf-8", errors="replace")
        page_soup = BeautifulSoup(page_html, "lxml")
        page_text = trafilatura.extract(page_html, url=final_url, include_links=False, include_tables=False, favor_precision=True) or ""
        if not page_text.strip() or (page_text.strip().startswith("{") and '"fr":' in page_text):
            clean_soup = BeautifulSoup(page_html, "lxml")
            for tag in clean_soup(["script", "style", "noscript", "svg"]):
                tag.decompose()
            lines = [ln.strip() for ln in clean_soup.get_text("\n").splitlines() if ln.strip() and not (ln.strip().startswith("{") and '"fr":' in ln)]
            page_text = "\n".join(lines)
        page_sha = hashlib.sha256(raw).hexdigest()
        ld_json_items = []
        for s in page_soup.find_all("script", type=lambda t: t and "ld+json" in str(t).lower()):
            s_text = s.string or s.get_text()
            if s_text and s_text.strip():
                try:
                    s_data = json.loads(s_text.strip())
                    if isinstance(s_data, list):
                        ld_json_items.extend(s_data)
                    elif isinstance(s_data, dict):
                        if "@graph" in s_data and isinstance(s_data["@graph"], list):
                            ld_json_items.extend(s_data["@graph"])
                        ld_json_items.append(s_data)
                except Exception:
                    pass
        sec_meta = {"json-ld": ld_json_items}
        sec_ld_jobs = _jsonld_jobs(sec_meta, final_url, page_sha256=page_sha)
        sec_ld_news = _jsonld_news(sec_meta, final_url, page_sha256=page_sha)
        identity_excerpt = _site_identity_text(page_soup)
        if urllib.parse.urlsplit(final_url).path.rstrip("/") == "/policies/legal-notice":
            policy_body = page_soup.select_one(".shopify-policy__body") or page_soup.find("main")
            if policy_body:
                identity_excerpt = (identity_excerpt + "\n" + policy_body.get_text(" ", strip=True)[:2500])[:10000]

        page = {
            **_news_translation_metadata(page_soup, final_url),
            "url": final_url,
            "retrieved_at": retrieved_at,
            "title": page_soup.title.get_text(" ", strip=True)[:500] if page_soup.title else "",
            "press_release_links": _press_release_links(page_soup),
            "norwegian_presence_links": _norwegian_presence_links(final_url, page_soup),
            "branch_candidate_links": _branch_links(final_url, page_soup, identity_name),
            "recruitment_index_links": _recruitment_index_links(final_url, page_soup),
            "employer_career_links": employer_career_links(final_url, page_soup),
            "recruitment_listing_rows": _recruitment_table_rows(final_url, page_soup),
            "inline_recruitment_roles": _inline_recruitment_roles(final_url, page_soup),
            "newsroom_links": _linked_newsrooms(final_url, page_soup),
            "heading": (heading.get_text(" ", strip=True)[:250]
                        if (heading := page_soup.select_one("main h1, article h1, h1")) else ""),
            "news_feed_links": [
                urllib.parse.urljoin(final_url, str(link["href"]))
                for link in page_soup.select('link[rel="alternate"][href]')
                if str(link.get("type", "")).lower() in {"application/rss+xml", "application/atom+xml"}
            ],
            "identity_text_excerpt": identity_excerpt,
            "structured_organisations": _jsonld_organisations(sec_meta),
            "main_text_excerpt": page_text[:5000],
            "visible_text_excerpt": page_soup.get_text(" ", strip=True)[:12000],
            "content_sha256": page_sha,
            "article_publication_date": _article_publication_date(page_soup, final_url, sec_ld_news),
            "wordpress_post_url": urllib.parse.urljoin(final_url, str(post_link["href"])) if (
                post_link := page_soup.select_one('link[rel="alternate"][type="application/json"][href]')
            ) else None,
            "news_items": sec_ld_news + extract_website_news(final_url, page_soup, page_html, page_sha256=page_sha),
            "job_postings": sec_ld_jobs + extract_website_jobs(final_url, page_soup, page_html, page_sha256=page_sha),
        }
        page_social = [
            {**link, "source_url": final_url, "content_sha256": page_sha}
            for link in _social_links(final_url, page_soup)
        ]
        return page, page_social, 2, len(raw), elapsed, None
    except Exception as exc:
        return None, [], 2, 0, int((time.monotonic() - started) * 1000), f"{type(exc).__name__}: {str(exc)[:120]}"


def _jsonld_organisations(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            kind = value.get("@type")
            kinds = set(kind if isinstance(kind, list) else [kind])
            if kinds & {"Organization", "Corporation", "LocalBusiness", "Store", "Restaurant"}:
                values.append(value)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(metadata.get("json-ld", []))
    return values[:20]


def _extraction_state(text: str, soup: BeautifulSoup) -> str:
    return "js_fallback_candidate" if len(text.strip()) < 100 and len(soup.select("script[src]")) >= 2 else "static_complete"

def _client_company_description(url: str, soup: BeautifulSoup, name: str, timeout: float) -> tuple[dict[str, Any] | None, int]:
    """Read an explicitly identified company description from a linked site module."""
    if len(name.strip()) < 6 or name.casefold() not in str(soup.title or "").casefold():
        return None, 0
    script = soup.select_one('script[type="module"][src]')
    if not script:
        return None, 0
    asset = urllib.parse.urlsplit(urllib.parse.urljoin(url, str(script["src"])))
    origin = urllib.parse.urlsplit(url)
    if asset.scheme != "https" or asset.netloc != origin.netloc or asset.query or not asset.path.endswith(".js"):
        return None, 0
    try:
        if not _robots_allowed(asset.geturl(), timeout):
            return None, 0
        request = urllib.request.Request(asset.geturl(), headers={"User-Agent": USER_AGENT})
        with _safe_urlopen(request, timeout=min(timeout, 6.0)) as response:
            if response.geturl() != asset.geturl() or "javascript" not in response.headers.get("Content-Type", "").lower():
                return None, 0
            raw = response.read(1_000_001)
    except (OSError, ValueError):
        return None, 0
    if len(raw) > 1_000_000:
        return None, len(raw)
    source = raw.decode("utf-8", errors="replace")
    for match in re.finditer(r'\bchildren:\s*"([^"\\]{20,800})"', source):
        if not re.match(rf"{re.escape(name)}\s+\w+", match[1], re.I):
            continue
        leader = re.search(r'\bchildren:\s*"((?:Ledet av|Led by) [^"\\]{12,350})"', source[match.end():match.end() + 360], re.I)
        if leader:
            return {"url": asset.geturl(), "content_sha256": hashlib.sha256(raw).hexdigest(),
                    "retrieved_at": utc_now(), "site_company_description": match[1] + " " + leader[1]}, len(raw)
    return None, len(raw)


def extract_tls_san(hostname: str | None, timeout: float = 3.0) -> list[str]:
    """Extract DNS Subject Alternative Names from the TLS certificate."""
    if not hostname or hostname in {"localhost", "127.0.0.1"}:
        return []
    try:
        ctx = ssl.create_default_context()
        with connect_public_socket((hostname, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
                san = cert.get("subjectAltName", ()) if cert else ()
                domains = [str(entry[1]).lower() for entry in san if entry and entry[0].lower() == "dns"]
                return sorted(set(domains))
    except Exception:
        return []


def detect_tech_stack(html: str, headers: Any, soup: BeautifulSoup) -> list[str]:
    """Detect e-commerce, payment, CMS, frontend, and recruitment technologies from page signatures."""
    tech: set[str] = set()
    html_lower = html.lower()

    header_dict = {str(k).lower(): str(v).lower() for k, v in (headers.items() if hasattr(headers, "items") else [])}
    server = header_dict.get("server", "")
    powered = header_dict.get("x-powered-by", "")

    # E-commerce & CMS
    if "shopify" in html_lower or "cdn.shopify.com" in html_lower:
        tech.add("Shopify")
    if "woocommerce" in html_lower or "wp-content/plugins/woocommerce" in html_lower:
        tech.add("WooCommerce")
    if "wp-content" in html_lower or "wordpress" in powered or soup.select_one('meta[name="generator"][content*="WordPress"]'):
        tech.add("WordPress")
    if "squarespace" in html_lower:
        tech.add("Squarespace")
    if "wix.com" in html_lower:
        tech.add("Wix")
    if "craft cms" in html_lower or "x-craft-token" in header_dict:
        tech.add("Craft CMS")
    if "sanity.io" in html_lower:
        tech.add("Sanity")
    if "contentful" in html_lower:
        tech.add("Contentful")
    if "hubspot" in html_lower:
        tech.add("HubSpot")

    # Payment gateways
    if "vipps" in html_lower:
        tech.add("Vipps")
    if "klarna" in html_lower:
        tech.add("Klarna")
    if "stripe" in html_lower or "js.stripe.com" in html_lower:
        tech.add("Stripe")
    if "adyen" in html_lower:
        tech.add("Adyen")
    if "nets" in html_lower:
        tech.add("Nets Easy")
    if "dintero" in html_lower:
        tech.add("Dintero")

    # Frontend frameworks
    if "react" in html_lower or "data-reactroot" in html:
        tech.add("React")
    if "__next" in html_lower or "/_next/" in html_lower:
        tech.add("Next.js")
    if "vue" in html_lower or "__nuxt" in html_lower:
        tech.add("Vue.js")
    if "__nuxt" in html_lower:
        tech.add("Nuxt.js")

    # ATS / Career platforms
    if "teamtailor" in html_lower:
        tech.add("Teamtailor")
    if "jobylon" in html_lower:
        tech.add("Jobylon")
    if "webcruiter" in html_lower:
        tech.add("Webcruiter")
    if "recman" in html_lower:
        tech.add("RecMan")
    if "reachmee" in html_lower:
        tech.add("ReachMee")
    if "talentech" in html_lower or "easycruit" in html_lower:
        tech.add("Talentech/Easycruit")

    # Cloud & CDN
    if "cloudflare" in server or "cf-ray" in header_dict:
        tech.add("Cloudflare")
    if "aws" in html_lower or "cloudfront" in server:
        tech.add("AWS")
    if "vercel" in server or "x-vercel-id" in header_dict:
        tech.add("Vercel")
    if "netlify" in server:
        tech.add("Netlify")

    return sorted(tech)


def extract_local_business_schema(structured: dict[str, Any]) -> dict[str, Any]:
    """Extract schema.org/LocalBusiness, Organization, Store, or Restaurant details."""
    res: dict[str, Any] = {}

    def walk(val: Any) -> None:
        if isinstance(val, dict):
            kind = val.get("@type")
            kinds = set(kind if isinstance(kind, list) else [kind])
            if kinds & {"LocalBusiness", "Organization", "Corporation", "Store", "Restaurant", "ProfessionalService"}:
                if val.get("telephone") and not res.get("telephone"):
                    res["telephone"] = str(val["telephone"]).strip()
                if val.get("email") and not res.get("email"):
                    res["email"] = str(val["email"]).strip()
                addr = val.get("address")
                if isinstance(addr, dict) and not res.get("address"):
                    res["address"] = {
                        "street": addr.get("streetAddress"),
                        "postal_code": addr.get("postalCode"),
                        "locality": addr.get("addressLocality"),
                        "country": addr.get("addressCountry"),
                    }
                geo = val.get("geo")
                if isinstance(geo, dict) and not res.get("geo"):
                    res["geo"] = {
                        "latitude": geo.get("latitude"),
                        "longitude": geo.get("longitude"),
                    }
                if val.get("openingHours") and not res.get("opening_hours"):
                    res["opening_hours"] = val.get("openingHours")
                if val.get("priceRange") and not res.get("price_range"):
                    res["price_range"] = val.get("priceRange")
            for child in val.values():
                walk(child)
        elif isinstance(val, list):
            for child in val:
                walk(child)

    walk(structured.get("json-ld", []))
    walk(structured.get("microdata", []))
    return res



def fetch_website(url: str | None, *, timeout: float = 15.0, max_bytes: int = 4_000_000,
                  budget: Any = None, proof_url: str | None = None,
                  identity_name: str | None = None, registered_homepage: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    context = {"budget": budget, "requests": 0} if budget is not None else None
    token = _REQUEST_CONTEXT.set(context)
    try:
        record, metrics = _fetch_website(
            url, timeout=timeout, max_bytes=max_bytes, proof_url=proof_url, identity_name=identity_name,
            registered_homepage=registered_homepage,
        )
        if context is not None:
            metrics["requests"] = context["requests"]
        return record, metrics
    finally:
        _REQUEST_CONTEXT.reset(token)


def fetch_source_page(url: str, *, budget: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch one public evidence page under the ordinary robots and request controls."""
    token = _REQUEST_CONTEXT.set({"budget": budget, "requests": 0})
    try:
        page, _, _, size, elapsed, error = _fetch_secondary_page(
            url, homepage_domain=_registered_domain(url), timeout=8.0, max_bytes=2_000_000,
        )
        budget.record_request(count=0, bytes_received=size, elapsed_ms=elapsed)
        return page, error
    except (OSError, ValueError) as exc:
        return None, str(exc)
    finally:
        _REQUEST_CONTEXT.reset(token)


def _fetch_website(url: str | None, *, timeout: float = 15.0, max_bytes: int = 4_000_000,
                   proof_url: str | None = None, identity_name: str | None = None,
                   registered_homepage: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    supplied_url = str(url or "").strip()
    supplied_scheme = bool(re.match(r"^https?://", supplied_url, re.I))
    normalized = normalize_homepage(url)
    if not normalized:
        return evidence("website", "not_found", "registry_linked_company_website", "https://data.brreg.no/enhetsregisteret/api/enheter", note="No valid registry website URL"), {"requests": 0, "bytes": 0, "latencies_ms": []}
    try:
        assert_public_url(normalized)
    except ValueError as exc:
        return evidence("website", "blocked", "registry_linked_company_website", normalized, note=str(exc)), {"requests": 0, "bytes": 0, "latencies_ms": []}
    if not _robots_allowed(normalized, timeout):
        reason = _ROBOTS_OUTCOME.get()
        status = "blocked" if reason in {"robots_disallowed", "robots_access_denied"} else "source_error"
        return evidence("website", status, "registry_linked_company_website", normalized, note=reason), {"requests": 1, "bytes": 0, "latencies_ms": []}
    started = time.monotonic()
    request = urllib.request.Request(normalized, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    try:
        with _safe_urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get("content-type", "")
            raw = response.read(max_bytes + 1)
            elapsed = int((time.monotonic() - started) * 1000)
            if len(raw) > max_bytes:
                return evidence("website", "blocked", "registry_linked_company_website", normalized, note="Homepage exceeds byte limit"), {"requests": 2, "bytes": len(raw), "latencies_ms": [elapsed]}
            if "html" not in content_type.lower():
                return evidence("website", "source_error", "registry_linked_company_website", normalized, note=f"Unsupported content type: {content_type}"), {"requests": 2, "bytes": len(raw), "latencies_ms": [elapsed]}
            final_url = response.geturl()
            assert_public_url(final_url)
        html = raw.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "lxml")
        structured = extruct.extract(html, base_url=final_url, syntaxes=["json-ld", "microdata", "opengraph"], errors="ignore")
        text = trafilatura.extract(html, url=final_url, include_links=False, include_tables=False, favor_precision=True) or ""
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        description_tag = soup.select_one('meta[name="description"], meta[property="og:description"]')
        description = str(description_tag.get("content") or "").strip() if description_tag else ""
        homepage_sha = __import__("hashlib").sha256(raw).hexdigest()
        html_social = _social_links(final_url, soup)
        struct_social = structured_social_links(structured)
        combined_social = html_social + struct_social
        seen_soc: set[tuple[str, str]] = set()
        dedup_soc: list[dict[str, str]] = []
        for s in combined_social:
            k = (s["platform"], s["url"].lower())
            if k not in seen_soc:
                seen_soc.add(k)
                dedup_soc.append({**s, "source_url": final_url, "content_sha256": homepage_sha})

        parsed_final = urllib.parse.urlparse(final_url)
        tls_san = extract_tls_san(parsed_final.hostname) if parsed_final.scheme == "https" else []
        tech_stack = detect_tech_stack(html, response.headers, soup)
        local_biz = extract_local_business_schema(structured)

        value = {
            "requested_url": normalized,
            "final_url": final_url,
            "registered_domain": _registered_domain(final_url),
            "title": title[:500],
            "description": description[:2000],
            "main_text_excerpt": text[:5000],
            "visible_text_excerpt": soup.get_text(" ", strip=True)[:12000],
            "identity_text_excerpt": _site_identity_text(soup),
            "social_links": dedup_soc,
            "structured_organisations": _jsonld_organisations(structured),
            "local_business_details": local_biz,
            "tech_stack": tech_stack,
            "tls_san_domains": tls_san,
            "content_sha256": homepage_sha,
            "extraction_state": _extraction_state(text, soup),
        }
        homepage_ld_news = _jsonld_news(structured, final_url, page_sha256=homepage_sha)
        homepage_news = homepage_ld_news + extract_website_news(final_url, soup, html, page_sha256=homepage_sha)
        homepage_jobs = _jsonld_jobs(structured, final_url, page_sha256=homepage_sha) + extract_website_jobs(final_url, soup, html, page_sha256=homepage_sha)
        all_news_items = list(homepage_news)
        all_job_postings = list(homepage_jobs)

        pages = [{
            "url": final_url,
            "retrieved_at": utc_now(),
            "identity_text_excerpt": value["identity_text_excerpt"],
            "employer_career_links": employer_career_links(final_url, soup),
            "title": title[:500],
            "heading": soup.h1.get_text(" ", strip=True)[:300] if soup.h1 else "",
            "visible_text_excerpt": value["visible_text_excerpt"],
            "press_release_links": _press_release_links(soup),
            "norwegian_presence_links": _norwegian_presence_links(final_url, soup),
            "main_text_excerpt": text[:5000],
            "content_sha256": value["content_sha256"],
            "article_publication_date": _article_publication_date(soup, final_url, homepage_ld_news),
            "news_feed_links": [
                urllib.parse.urljoin(final_url, str(link["href"]))
                for link in soup.select('link[rel="alternate"][href]')
                if str(link.get("type", "")).lower() in {"application/rss+xml", "application/atom+xml"}
            ],
            "news_items": homepage_news,
            "job_postings": homepage_jobs,
        }]
        social = value["social_links"]
        crawl_errors = []
        requests = 2
        bytes_received = len(raw)
        page_latencies = [elapsed]
        homepage_domain = value["registered_domain"]
        if identity_name and _extraction_state(text, soup) == "js_fallback_candidate":
            description_page, asset_bytes = _client_company_description(final_url, soup, identity_name, timeout)
            bytes_received += asset_bytes
            if description_page:
                pages.append(description_page)
        # A homepage careers link can be a portal rather than an individual job.
        subpage_limit = 5
        pending_pages = _priority_links(final_url, soup, limit=subpage_limit, check_sitemap=True, company_name=identity_name)
        if registered_homepage and not proof_url and parsed_final.path.rstrip("/") == "":
            label = _TLD_EXTRACTOR(homepage_domain).domain
            words = re.findall(r"[^\W_]+", (identity_name or "").casefold())
            if len(label) >= 3 and len(words) >= 3 and words[0] == label:
                overview = urllib.parse.urljoin(final_url, f"/om-{label}")
                if overview.rstrip("/") not in {link.rstrip("/") for link in pending_pages}:
                    pending_pages.insert(1, overview)
                    pending_pages = pending_pages[:subpage_limit]
        if proof_url:
            hint = urllib.parse.urlsplit(proof_url)
            if (hint.scheme == "https" and (hint.hostname or "").removeprefix("www.")
                    == (parsed_final.hostname or "").removeprefix("www.") and not hint.username and not hint.password
                    and proof_url.rstrip("/") != final_url.rstrip("/")):
                pending_pages = [proof_url, *(link for link in pending_pages if link != proof_url)][:subpage_limit]
        if ("cdn.shopify.com" in html or "Shopify.theme" in html) and not any(
            _STORE_TERMS_PATH.search(urllib.parse.unquote(urllib.parse.urlsplit(link).path)) for link in pending_pages
        ):
            legal_notice = urllib.parse.urljoin(final_url, "/policies/legal-notice")
            if legal_notice not in pending_pages:
                pending_pages.insert(0, legal_notice)
                pending_pages = pending_pages[:subpage_limit]
        if not all_job_postings and not all_news_items and not _linked_newsrooms(final_url, soup) and not any(
            re.search(r"/(?:careers?|karriere|jobs|jobb)(?:/|$)", urllib.parse.urlsplit(link).path, re.I)
            for link in pending_pages
        ):
            careers = urllib.parse.urljoin(final_url, "/careers")
            if careers.rstrip("/") != final_url.rstrip("/") and careers not in pending_pages:
                pending_pages.append(careers)
        seen_pages = {final_url.rstrip("/"), *(url.rstrip("/") for url in pending_pages)}
        branch_followup_added = False
        pages_checked = 0
        while pending_pages and pages_checked < subpage_limit + 1:
            page_url = pending_pages.pop(0)
            pages_checked += 1
            page, page_social, page_requests, page_bytes, page_elapsed, page_error = _fetch_secondary_page(
                page_url,
                homepage_domain=homepage_domain,
                timeout=timeout,
                max_bytes=min(max_bytes, 1_000_000),
                **({"identity_name": identity_name} if identity_name else {}),
            )
            requests += page_requests
            bytes_received += page_bytes
            if page_elapsed:
                page_latencies.append(page_elapsed)
            if page:
                pages.append(page)
                if not branch_followup_added:
                    branch = next((link for link in page.get("branch_candidate_links") or []
                                   if link.rstrip("/") not in seen_pages), None)
                    if branch:
                        pending_pages.insert(0, branch)
                        seen_pages.add(branch.rstrip("/"))
                        branch_followup_added = True
                social.extend(page_social)
                all_news_items.extend(page.get("news_items") or [])
                all_job_postings.extend(page.get("job_postings") or [])
            elif page_error:
                crawl_errors.append({"url": page_url, "error": page_error})
        if _branch_links(final_url, soup, identity_name) and not any(
            _RECRUITMENT_INDEX_PATH.search(urllib.parse.urlsplit(page["url"]).path) for page in pages
        ):
            listing = next((link for page in pages for link in page.get("recruitment_index_links") or []
                            if link.rstrip("/") not in seen_pages), None)
            listing = listing or urllib.parse.urljoin(final_url, "/ledige-stillinger/")
            if listing.rstrip("/") not in seen_pages:
                seen_pages.add(listing.rstrip("/"))
                page, _, count, size, latency, error = _fetch_secondary_page(
                    listing, homepage_domain=homepage_domain, timeout=timeout, max_bytes=min(max_bytes, 1_000_000),
                )
                requests += count
                bytes_received += size
                if latency:
                    page_latencies.append(latency)
                if page:
                    pages.append(page)
                elif error:
                    crawl_errors.append({"url": listing, "error": error})
        # A career hub is only a lead. Fetch at most two individual adverts
        # before spending remaining requests on feeds and news articles.
        checked_job_ads = 0
        verified_job_adverts: list[dict[str, Any]] = []
        fetched_page_by_url = {str(page.get("url") or "").rstrip("/"): page for page in pages}
        for candidate in all_job_postings:
            if not candidate.get("requires_ad_verification") or candidate.get("kind") == "scoped_listing_card" or checked_job_ads >= 2:
                continue
            ad_url = str(candidate.get("url") or "")
            career_url = str(candidate.get("source_url") or "")
            career_page = fetched_page_by_url.get(career_url.rstrip("/"))
            if (not ad_url.startswith("https://") or _registered_domain(ad_url) != homepage_domain
                    or is_hub_url(ad_url) or not career_page):
                continue
            checked_job_ads += 1
            ad_page = fetched_page_by_url.get(ad_url.rstrip("/"))
            if ad_page:
                count, size, latency, error = 0, 0, 0, None
            else:
                ad_page, _, count, size, latency, error = _fetch_secondary_page(
                    ad_url, homepage_domain=homepage_domain, timeout=timeout,
                    max_bytes=min(max_bytes, 1_000_000),
                )
            requests += count
            bytes_received += size
            if latency:
                page_latencies.append(latency)
            if not ad_page:
                if error:
                    crawl_errors.append({"url": ad_url, "error": error})
                continue
            if ad_page not in pages:
                pages.append(ad_page)
            fetched_page_by_url[ad_url.rstrip("/")] = ad_page
            ad_text = str(ad_page.get("main_text_excerpt") or "")
            ad_title = str(ad_page.get("title") or "")
            listing_title = str(candidate.get("title") or "")
            if (len(ad_text) < 180 or not listing_title
                    or not any(word in ad_title.casefold() + " " + ad_text[:350].casefold()
                               for word in listing_title.casefold().split() if len(word) >= 6)
                    or any(term in ad_text.casefold() for term in ("stilling besatt", "stillingen er besatt", "application closed", "søknadsfristen er utløpt"))):
                continue
            application_due = extract_job_deadline(ad_text)
            structured_ad = next((job for job in ad_page.get("job_postings") or []
                                  if job.get("kind") == "jsonld_job" and job.get("url") == ad_page["url"]), {})
            closing_dates = [value for value in (structured_ad.get("valid_through"), application_due) if value]
            verified_job_adverts.append({
                "title": ad_page.get("heading") or listing_title, "url": ad_page["url"], "source_url": ad_page["url"],
                "content_sha256": ad_page["content_sha256"], "kind": "company_site_ad",
                "published_at": structured_ad.get("published_at"),
                "employer_org": structured_ad.get("employer_org"), "employer_name": structured_ad.get("hiring_org"),
                "valid_through": min(closing_dates, default=None), "application_due": application_due,
                "ad_text_excerpt": ad_text,
                "career_source_url": career_url,
                "active_listing": {"source_url": career_url,
                                   "content_sha256": career_page["content_sha256"],
                                   "retrieved_at": datetime.now(timezone.utc).isoformat()},
            })
        all_job_postings.extend(verified_job_adverts)
        value["verified_job_adverts"] = verified_job_adverts
        value["employer_career_links"] = pages[0]["employer_career_links"]

        if not any(item.get("verification") == "feed_listing" for item in all_news_items) and not any(
                   item.get("published_at") and str(item.get("url") or "").startswith("https://")
                   and not is_website_policy_page(str(item["url"]), str(item.get("title") or ""))
                   and not is_recruitment_page_url(str(item["url"]))
                   and (item.get("verification") == "inline_newsroom" or not is_hub_url(str(item["url"])))
                   for item in all_news_items):
            wp_posts_url = _wordpress_posts_url(final_url, soup)
            feeds = [wp_posts_url] if wp_posts_url else []
            feeds.extend(link for page in pages for link in page.get("news_feed_links", []))
            for feed in dict.fromkeys(feeds):
                if not feed.startswith("https://") or _registered_domain(feed) != homepage_domain or feed.rstrip("/") in seen_pages:
                    continue
                feed_page, _, count, size, latency, error = _fetch_secondary_page(
                    feed, homepage_domain=homepage_domain, timeout=timeout, max_bytes=min(max_bytes, 1_000_000),
                )
                requests += count
                bytes_received += size
                if latency:
                    page_latencies.append(latency)
                if feed_page:
                    pages.append(feed_page)
                    all_news_items.extend(feed_page.get("news_items") or [])
                elif error:
                    crawl_errors.append({"url": feed, "error": error})
                break
        # Listings and feeds propose articles; only the article page supplies
        # publication evidence. Reuse pages already fetched for site discovery.
        checked_articles = 0
        news_trace = []
        article_pages = {str(page.get("url") or "").rstrip("/"): page for page in pages}
        wp_posts = {str(post["url"]).rstrip("/"): (post, page)
                    for page in pages for post in page.get("news_items") or []
                    if post.get("wordpress_post_id") and post.get("url")}
        checked_article_urls: set[str] = set()
        def news_priority(item: dict[str, Any]) -> tuple[bool, bool, date]:
            title = str(item.get("title") or "")
            company_in_title = bool(identity_name and first_party_news_about_company(identity_name, title, title, site_url=final_url))
            operational_update = bool(re.match(
                r"(?:(?:vi har|we have)\s+(?:utvida|utvidet|opna|åpna|åpnet|etablert|expanded|opened)"
                r"|vi lanserer|we(?: are|'re) launching|what shipped|announcing|introducing)\b", title, re.I,
            ))
            date_hint = parse_iso_date(item.get("published_at")) or date.min
            return str(item.get("url") or "").rstrip("/") in article_pages, company_in_title or operational_update, date_hint

        for item in sorted(all_news_items, key=news_priority, reverse=True):
            if item.get("verification") not in {"feed_listing", "site_listing"}:
                continue
            article_url = str(item.get("url") or "")
            if (not article_url.startswith("https://")
                    or _registered_domain(article_url) != homepage_domain
                    or is_website_policy_page(article_url, str(item.get("title") or ""))
                    or is_recruitment_page_url(article_url)
                    or is_hub_url(article_url)):
                news_trace.append({"url": article_url, "stage": "article_selection", "reason": "ineligible_article_url"})
                continue
            article_key = article_url.rstrip("/")
            if article_key in checked_article_urls:
                continue
            checked_article_urls.add(article_key)
            article = article_pages.get(article_key)
            if article is None:
                if checked_articles >= 3:
                    news_trace.append({"url": article_url, "stage": "article_selection", "reason": "article_limit"})
                    continue
                checked_articles += 1
                article, _, count, size, latency, error = _fetch_secondary_page(
                    article_url, homepage_domain=homepage_domain, timeout=timeout,
                    max_bytes=min(max_bytes, 1_000_000),
                )
                requests += count
                bytes_received += size
                if latency:
                    page_latencies.append(latency)
                if article:
                    pages.append(article)
                    article_pages[article_url.rstrip("/")] = article
                elif error:
                    crawl_errors.append({"url": article_url, "error": error})
            article_title = str(article.get("title") or "") if article else ""
            article_heading = str(article.get("heading") or "") if article else ""
            article_text = re.split(r"\bThe body content of your post goes here\.",
                                    str((article or {}).get("main_text_excerpt") or ""), maxsplit=1, flags=re.I)[0].strip()
            listing_title = str(item.get("title") or "")
            published = (article or {}).get("article_publication_date")
            date_evidence = None
            if article and not published and article_key in wp_posts:
                date_evidence = _wordpress_date_evidence(article, *wp_posts[article_key])
                if date_evidence:
                    published = date_evidence["published_at"]
            if (article and published
                    and not is_website_policy_page(article["url"], article_title)
                    and not is_recruitment_page_url(article["url"])
                    and len(article_text) >= 80
                    and listing_title and any(listing_title.casefold() in title.casefold() for title in
                                              (article_title, article_heading))):
                item["verification"] = "article_fetched"
                item["article_text_excerpt"] = article_text
                item["url"] = article["url"]
                item["source_url"] = article["url"]
                item["content_sha256"] = article["content_sha256"]
                item["published_at"] = published
                if date_evidence:
                    item["publication_date_evidence"] = date_evidence
                item["retrieved_at"] = article.get("retrieved_at")
                if article.get("story_key"):
                    item["story_key"] = article["story_key"]
                    item["article_language"] = article.get("article_language")
            else:
                reason = "article_unavailable" if not article else (
                    "publication_date_missing" if not published else "article_content_mismatch"
                )
                detail = next((entry["error"] for entry in reversed(crawl_errors) if entry["url"] == article_url), "")
                news_trace.append({"url": article_url, "stage": "article_fetch", "reason": reason,
                                   **({"detail": detail} if not article and detail else {})})
        value["news_discovery_diagnostics"] = news_trace[:100]
        value["pages"] = pages
        value["social_links"] = list({(item["platform"], item["url"]): item for item in social}.values())

        # Prefer retrieved articles and deduplicate on their URL rather than title.
        seen_news: set[str] = set()
        dedup_news: list[dict[str, Any]] = []
        for n in sorted(all_news_items, key=lambda item: item.get("verification") == "article_fetched", reverse=True):
            if not n.get("published_at"):
                continue
            k = str(n.get("url") or "").split("#", 1)[0].rstrip("/")
            if k not in seen_news:
                seen_news.add(k)
                dedup_news.append(n)
        dedup_news.sort(
            key=lambda x: (
                0 if len(str(x.get("url") or "").strip("/").split("/")) > 4 else 1,
                0 if not str(x.get("title") or "").casefold().startswith(("nyheter", "aktuelt", "siste nytt", "news", "press")) else 1,
            )
        )

        # Distinct adverts may share a title, so deduplicate by canonical URL.
        seen_jobs: set[str] = set()
        dedup_jobs: list[dict[str, Any]] = []
        for j in all_job_postings:
            k = str(j.get("url") or "").split("#", 1)[0].rstrip("/").casefold()
            if k not in seen_jobs:
                seen_jobs.add(k)
                dedup_jobs.append(j)

        value["news_items"] = dedup_news
        value["job_postings"] = dedup_jobs
        value["crawl_errors"] = crawl_errors
        return evidence("website", "available", "registry_linked_company_website", final_url, value=value, note="Company-controlled claim layer; not an official registry fact", content_sha256=value["content_sha256"]), {"requests": requests, "bytes": bytes_received, "latencies_ms": page_latencies}
    except urllib.error.HTTPError as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        status = "not_found" if exc.code in {404, 410} else "source_error"
        if exc.code in {401, 403, 429}:
            status = "blocked"
        return evidence("website", status, "registry_linked_company_website", normalized, note=f"HTTP {exc.code}"), {"requests": 2, "bytes": 0, "latencies_ms": [elapsed]}
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ssl.SSLError) and not supplied_scheme and normalized.startswith("https://"):
            first_elapsed = int((time.monotonic() - started) * 1000)
            record, metrics = _fetch_website(
                "http://" + supplied_url, timeout=timeout, max_bytes=max_bytes,
                proof_url=proof_url, identity_name=identity_name,
            )
            metrics["requests"] += 2
            metrics["latencies_ms"].insert(0, first_elapsed)
            return record, metrics
        elapsed = int((time.monotonic() - started) * 1000)
        return evidence("website", "source_error", "registry_linked_company_website", normalized, note=f"URLError: {str(exc.reason)[:180]}"), {"requests": 2, "bytes": 0, "latencies_ms": [elapsed]}
    except Exception as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        return evidence("website", "source_error", "registry_linked_company_website", normalized, note=f"{type(exc).__name__}: {str(exc)[:180]}"), {"requests": 2, "bytes": 0, "latencies_ms": [elapsed]}
