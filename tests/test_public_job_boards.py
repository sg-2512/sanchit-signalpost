"""Exercise linked public boards through acquisition and final claim validation."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest


def test_inline_newsroom_requires_dated_entry_and_matching_source():
    from bs4 import BeautifulSoup
    from norway_company_agent.website import extract_website_news
    from norway_company_agent.verified_items import validate_news_item

    url = "https://example.no/Nyheter.html"
    html = "<table><tr><td><strong>15. januar 2026: New mounting rail launched</strong> Example AS has launched a mounting rail for wall boxes this month.</td></tr></table>"
    items = extract_website_news(url, BeautifulSoup(html, "html.parser"), html)
    assert len(items) == 1
    item = items[0]
    args = {"company_name": "Example AS", "site_url": "https://example.no", "today": datetime(2026, 11, 14).date()}
    assert not validate_news_item(item, **args)[0]
    assert validate_news_item({**item, "name_in_article": True}, **args)[0]
    assert not validate_news_item({**item, "name_in_article": True, "source_url": "https://other.no/news"}, **args)[0]


@pytest.mark.parametrize("board", ["https://example.teamtailor.com", "https://job-boards.eu.greenhouse.io/example"])
def test_linked_html_board_checks_individual_ad_and_exact_employer(board):
    ad = board + "/jobs/123"
    today = datetime.now(timezone.utc).date()
    other = "https://job-boards.eu.greenhouse.io/other/jobs/987"
    for employer in ["Example AS", "Example UK Ltd"]:
        payload = json.dumps({
            "@type": "JobPosting", "title": "Senior Software Engineer",
            "datePosted": today.isoformat(), "validThrough": (today + timedelta(days=7)).isoformat(),
            "hiringOrganization": {"name": employer},
        })
        def read(url, *_):
            if url.endswith("/robots.txt"):
                return b"User-agent: *\nAllow: /"
            if url == board:
                return f'<a href="{other}">Other tenant</a><a href="{ad}">Vacancy</a>'.encode()
            assert url == ad
            return f'<script type="application/ld+json">{payload}</script>'.encode()
        with patch("norway_company_agent.connectors.ats_discovery._read_job_source", side_effect=read):
            jobs = verified_career_jobs(
                [{"url": board, "source_url": "https://example.no/careers"}], site_url="https://example.no",
                company_name="EXAMPLE AS", org="923609016", subunit_orgs=(),
                budget=BudgetTracker(max_requests=20), max_requests=6,
            )
        assert len(jobs) == (1 if employer == "Example AS" else 0)
        for job in jobs:
            assert validate_job_item(job, org="923609016", company_name="EXAMPLE AS", site_url="https://example.no", site_publishable=True)[0]

from norway_company_agent.budget import BudgetTracker
from norway_company_agent.connectors.job_boards import board_endpoint, listed_adverts
from norway_company_agent.connectors.ats_discovery import verified_career_jobs
from norway_company_agent.verified_items import validate_job_item
from norway_company_agent.batch import terminal_envelope


@pytest.mark.parametrize("board,field", [
    ("https://jobs.lever.co/example", "hostedUrl"),
    ("https://jobs.eu.lever.co/example", "hostedUrl"),
    ("https://job-boards.greenhouse.io/example", "absolute_url"),
    ("https://jobs.ashbyhq.com/example", "jobUrl"),
])
def test_linked_board_advert_without_deadline_keeps_listing_evidence(board, field):
    ad = board + "/jobs/123456"
    rows = [{field: ad, "location": "Oslo, Norway"}, {field: board.replace("example", "other") + "/123456"}]
    response = json.dumps(rows if field == "hostedUrl" else {"jobs": rows}).encode()
    page = json.dumps({"@type": "JobPosting", "title": "Senior Software Engineer", "hiringOrganization": {"name": "Example AS"}})
    page_raw = f'<script type="application/ld+json">{page}</script>'.encode()
    def read(url, *_):
        if url.endswith("/robots.txt"):
            return b"User-agent: *\nAllow: /"
        if url == board_endpoint(board):
            return response
        assert url == ad
        return page_raw
    with patch("norway_company_agent.connectors.ats_discovery._read_job_source", side_effect=read):
        jobs = verified_career_jobs(
            [{"url": board, "source_url": "https://example.no/careers"}], site_url="https://example.no",
            company_name="EXAMPLE AS", org="923609016", subunit_orgs=(),
            budget=BudgetTracker(max_requests=20), max_requests=6,
        )
    assert len(jobs) == 1
    assert jobs[0]["published_at"] is None  # Never invent the publication date.
    kwargs = dict(org="923609016", company_name="EXAMPLE AS", site_url="https://example.no", site_publishable=True)
    assert validate_job_item(jobs[0], **kwargs)[0]
    stale = {**jobs[0], "active_listing": {**jobs[0]["active_listing"], "retrieved_at": "2020-01-01"}}
    assert not validate_job_item(stale, **kwargs)[0]
    wrong = {**jobs[0], "employer_name": "Example UK Ltd"}
    assert not validate_job_item(wrong, **kwargs)[0]
    expired = {**jobs[0], "valid_through": (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()}
    assert not validate_job_item(expired, **kwargs)[0]
    profile = {"organisation_number": "923609016", "name": "EXAMPLE AS", "website": "https://example.no", "evidence": {
        "website": {"status": "available", "source_url": "https://example.no", "content_sha256": "a" * 64,
                    "value": {"final_url": "https://example.no", "title": "Example AS",
                              "identity_text_excerpt": "Example AS, org.nr 923609016",
                              "identity_assessment": {"publishable": True}}},
        "jobs": {"status": "available", "source_url": ad, "value": {"items": jobs}},
    }}
    stamp = datetime.now(timezone.utc).isoformat()
    envelope = terminal_envelope(profile, run_id="test", modules=["website"], started_at=stamp, completed_at=stamp, first_party_activity_only=True)
    claim = next(c for c in envelope["claims"] if c["field"] == "job_postings")
    assert claim["availability"] == "available"
    assert any(e["id"] in claim["evidence_ids"] and e["source_url"] == board_endpoint(board)
               and e["content_sha256"] == hashlib.sha256(response).hexdigest() for e in envelope["evidence"])


def test_company_careers_subdomain_retains_the_jobs_index_and_checks_employer():
    portal = "https://jobb.example.no/"
    index = portal + "jobs"
    advert = index + "/123456-engineer"
    date = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    metadata = {"@type": "JobPosting", "title": "Senior Software Engineer", "validThrough": date,
                "hiringOrganization": {"name": "Example"}}
    pages = {portal + "robots.txt": b"User-agent: *\nAllow: /", portal: b'<a href="/jobs">Open positions</a>',
             index: f'<a href="{advert}">Senior Software Engineer</a>'.encode(),
             advert: (f'<script type="application/ld+json">{json.dumps(metadata)}</script><main>'
                      f'Example AS invites you to apply now for this role. {"Build new company products. " * 8}</main>').encode()}
    with patch("norway_company_agent.connectors.ats_discovery._read_job_source", side_effect=lambda url, *_: pages[url]):
        jobs = verified_career_jobs([{"url": portal, "source_url": "https://example.no/karriere"}], site_url="https://example.no",
                                    company_name="Example AS", org="923609016", subunit_orgs=(),
                                    budget=BudgetTracker(max_requests=20), max_requests=6)
    job, = jobs
    assert job["career_source_url"] == index
    assert job["active_listing"]["content_sha256"] == hashlib.sha256(pages[index]).hexdigest()
    kwargs = dict(org="923609016", company_name="Example AS", site_url="https://example.no/", site_publishable=True)
    assert validate_job_item(job, **kwargs)[0]
    assert not validate_job_item({**job, "employer_org": "111111111"}, **kwargs)[0]


def test_verified_external_employer_portal_requires_exact_employer_and_current_index():
    from bs4 import BeautifulSoup
    from norway_company_agent.website import employer_career_links

    source = "https://example.no/karriere"
    portal = "https://careers.example-group.com/"
    index = portal + "jobs"
    advert = portal + "instrument-technician/job/R-176028"
    markup = f'<a href="{portal}">Careers Home</a><a href="https://unrelated.no">Contact</a>'
    assert employer_career_links(source, BeautifulSoup(markup, "html.parser")) == [portal]
    stamp = datetime.now(timezone.utc)
    proof = {"source_url": source, "linked_url": portal, "retrieved_at": stamp.isoformat(),
             "content_sha256": hashlib.sha256(markup.encode()).hexdigest()}
    metadata = {"@type": "JobPosting", "title": "Instrument Technician",
                "datePosted": stamp.date().isoformat(), "hiringOrganization": {"name": "Example AS"}}
    pages = {portal + "robots.txt": b"User-agent: *\nAllow: /", portal: b'<a href="/jobs">Search Jobs</a>',
             index: f'<a href="{advert}">Instrument Technician</a>'.encode()}

    def read(url, *_):
        if url == advert:
            return f'<script type="application/ld+json">{json.dumps(metadata)}</script><main>Apply now</main>'.encode()
        return pages[url]

    def collect():
        with patch("norway_company_agent.connectors.ats_discovery._read_job_source", side_effect=read):
            return verified_career_jobs(
                [{"url": portal, "source_url": source, "employer_portal": proof}],
                site_url="https://example.no", company_name="Example AS", org="923609016",
                subunit_orgs=(), budget=BudgetTracker(max_requests=20), max_requests=6,
            )

    job, = collect()
    kwargs = {"org": "923609016", "company_name": "Example AS", "site_url": "https://example.no", "site_publishable": True}
    assert validate_job_item(job, **kwargs)[0]
    assert not validate_job_item({**job, "active_listing": {**job["active_listing"], "advert_url": portal + "job/9999"}}, **kwargs)[0]
    metadata["hiringOrganization"]["name"] = "Example Group Ltd"
    assert collect() == []


def test_registered_company_job_page_can_prove_employer_without_publishing_domain():
    from bs4 import BeautifulSoup
    from norway_company_agent.connectors.scoped_company_sources import scoped_company_career_ads
    from norway_company_agent.website import extract_website_jobs
    from run_agent import extract_website_job_observations

    site = "https://company.no"
    hub = site + "/en/craftsman-jobs/"
    url = site + "/en/electricians-for-project-in-bergen/"
    markup = f'<main><div class="entry-content"><h2>Jobs</h2><hr><a href="{url}">Electricians for project in Bergen</a></div></main>'
    owner = "Example AS Flatavegen 4 NO-2050 Jessheim"
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    registry = {"status": "available", "source_type": "official_registry_live", "content_sha256": "a" * 64,
                "retrieved_at": stamp, "source_url": "https://data.brreg.no/enhetsregisteret/api/enheter/923609016",
                "value": {"organisation_number": "923609016", "name": "Example AS", "website": "www.company.no",
                          "forretningsadresse": {"adresse": ["Flatavegen 4"], "postnummer": "2050"}}}
    pages = [
        {"url": hub, "heading": "Jobs", "identity_text_excerpt": owner, "retrieved_at": stamp, "content_sha256": "b" * 64,
         "job_postings": extract_website_jobs(hub, BeautifulSoup(markup, "html.parser"), markup)},
        {"url": url, "heading": "Electricians for project in Bergen", "identity_text_excerpt": owner,
         "main_text_excerpt": ("We are looking for experienced electricians. Send your CV or apply through the form. "
                               f"Application deadline: {(now.date() + timedelta(days=7)).isoformat()}"),
         "retrieved_at": stamp, "content_sha256": "c" * 64, "article_publication_date": now.date().isoformat()},
    ]
    profile = {"organisation_number": "923609016", "name": "Example AS", "evidence": {"registry_live": registry,
                "website": {"status": "source_error", "source_url": site}}}
    diagnostic = {}
    profile["scoped_career_adverts"] = scoped_company_career_ads(profile, pages, fetch=lambda _: None, diagnostics=diagnostic)
    job, = profile["scoped_career_adverts"]
    assert diagnostic == {"verified_scoped_company_ad": 1}
    observation, = extract_website_job_observations(profile)
    assert observation["source_url"] == url and observation["retrieved_at"] == stamp
    profile["evidence"]["jobs"] = {"status": "available", "source_url": url, "retrieved_at": stamp,
                                   "content_sha256": job["content_sha256"], "value": {"items": [job]}}
    envelope = terminal_envelope(profile, run_id="test", modules=("website",), started_at=stamp,
                                 completed_at=stamp, require_legal_operator=True)
    claims = {c["field"]: c for c in envelope["claims"]}
    assert claims["official_website"]["availability"] != "available"
    assert claims["job_postings"]["availability"] == "available"
    sources = {e["source_url"] for e in envelope["evidence"] if e["id"] in claims["job_postings"]["evidence_ids"]}
    assert sources == {url, hub, registry["source_url"]}
    kwargs = {"org": "923609016", "company_name": "Example AS", "registry_record": registry}
    assert not validate_job_item({**job, "employer_org": "111111111"}, **kwargs)[0]
    assert not validate_job_item({**job, "ad_text_excerpt": job["ad_text_excerpt"].split("Application deadline:")[0]}, **kwargs)[0]
    assert not validate_job_item({**job, "valid_through": (now.date() - timedelta(days=1)).isoformat()}, **kwargs)[0]


def test_board_discovery_rejects_hidden_wrong_tenant_and_unsafe_urls():
    board = "https://jobs.ashbyhq.com/example"
    rows = [
        {"jobUrl": board + "/one", "isListed": False},
        {"jobUrl": "https://jobs.ashbyhq.com/other/two"},
        {"jobUrl": "https://jobs.ashbyhq.com:bad/example/three"},
        {"jobUrl": "https://jobs.ashbyhq.com.evil.test/example/four"},
    ]
    assert listed_adverts(board, lambda _: json.dumps({"jobs": rows}).encode()) == {}
    assert board_endpoint("https://user:secret@jobs.lever.co/example") is None
    assert listed_adverts(board, lambda _: b'{"jobs": null}') == {}


def test_greenhouse_host_migration_preserves_same_board_only():
    data = {"jobs": [{"absolute_url": "https://job-boards.greenhouse.io/example/jobs/12345"}]}
    assert listed_adverts("https://boards.greenhouse.io/example", lambda _: json.dumps(data).encode())


def test_contact_page_can_prove_operator_without_matching_an_article_mention():
    from bs4 import BeautifulSoup
    from norway_company_agent.website import _site_identity_text
    from norway_company_agent.identity import apply_website_identity_gate
    text = _site_identity_text(BeautifulSoup('<p>Example AS. Org.nr. 923 609 016</p>', "html.parser"))
    value = {"final_url": "https://example.no/en", "title": "Example", "pages": [{"identity_text_excerpt": text}]}
    profile = {"organisation_number": "923609016", "name": "EXAMPLE AS"}
    assert apply_website_identity_gate(profile, {"status": "available", "value": value}, require_legal_operator=True)["assessment"]["publishable"]
    value["pages"][0]["identity_text_excerpt"] = _site_identity_text(BeautifulSoup('<article>A news story mentions Example AS</article>', "html.parser"))
    assert not apply_website_identity_gate(profile, {"status": "available", "value": value}, require_legal_operator=True)["assessment"]["publishable"]


def test_website_transport_stops_before_exceeding_request_budget():
    import urllib.error
    from norway_company_agent import website
    budget = BudgetTracker(max_requests=2, request_reserve=0)
    context = {"budget": budget, "requests": 0}
    token = website._REQUEST_CONTEXT.set(context)
    try:
        handler = website.WebsiteBudgetHandler()
        handler.http_request(object())  # robots
        handler.https_request(object())  # page
        with pytest.raises(urllib.error.URLError, match="budget exhausted"):
            handler.https_request(object())  # redirect cannot start
        assert context["requests"] == budget.requests == 2
    finally:
        website._REQUEST_CONTEXT.reset(token)


def test_linked_youtube_handle_uses_exact_lookup_and_no_search(monkeypatch):
    from io import BytesIO
    from urllib.parse import parse_qs, urlsplit
    from norway_company_agent.connectors.youtube import fetch_linked_youtube_data
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    channel_id = "UC" + "a" * 22
    raw = json.dumps({"items": [{"id": channel_id, "snippet": {"title": "Example"}, "statistics": {"viewCount": "120", "hiddenSubscriberCount": True}}]}).encode()
    budget = BudgetTracker(max_requests=2, request_reserve=0)
    with patch("urllib.request.urlopen", return_value=BytesIO(raw)) as read:
        observations = fetch_linked_youtube_data("923609016", [{"platform": "youtube", "url": "https://youtube.com/@example"}], site_url="https://example.no", budget=budget)
    query = parse_qs(urlsplit(read.call_args.args[0].full_url).query)
    assert query["forHandle"] == ["@example"]
    assert "q" not in query
    assert len(observations) == 1 and budget.requests == 1
    assert "subscriber_count" not in observations[0]["metrics"]
    with patch("urllib.request.urlopen") as read:
        assert fetch_linked_youtube_data("923609016", [{"platform": "youtube", "url": "https://youtube.com/c/uncertain"}], site_url="https://example.no", budget=budget) == []
    read.assert_not_called()


def test_heuristic_discovery_honors_robots_and_rejects_private_destinations():
    from norway_company_agent import discovery
    with patch.object(discovery, "assert_public_url"), patch.object(discovery, "_robots_allowed", return_value=False), patch.object(discovery, "_safe_urlopen") as fetch:
        assert discovery._read_candidate_page("https://example.no", None, 1) is None
        fetch.assert_not_called()
    with patch.object(discovery, "assert_public_url", side_effect=ValueError("private destination")), patch.object(discovery, "_safe_urlopen") as fetch:
        assert discovery._read_candidate_page("https://127.0.0.1", None, 1) is None
        fetch.assert_not_called()


def test_places_quota_failure_is_counted_and_reported_without_credentials(monkeypatch):
    from io import BytesIO
    from urllib.error import HTTPError
    from norway_company_agent.connectors import google_places
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-secret")
    monkeypatch.setattr(google_places, "_QUOTA_EXHAUSTED", False)
    monkeypatch.setattr(google_places, "_CIRCUIT_REASON", "")
    budget = BudgetTracker(max_requests=3, request_reserve=0)
    error = HTTPError("https://places.googleapis.com/v1/places:searchText", 429, "Quota exceeded", {}, BytesIO(b'{"error":{"status":"RESOURCE_EXHAUSTED"}}'))
    with patch("urllib.request.urlopen", side_effect=error):
        assert google_places.fetch_place_data("923609016", "Example AS", budget=budget) == []
    assert budget.requests == 1
    status = google_places.connector_status()
    assert status["disabled_reason"] == "http_429_quota_exhausted"
    assert "test-secret" not in json.dumps(status)


def test_zero_api_budget_rejects_paid_places_and_allows_free_requests(monkeypatch):
    from norway_company_agent.connectors import google_places

    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-secret")
    monkeypatch.setattr(google_places, "_QUOTA_EXHAUSTED", False)
    budget = BudgetTracker(max_requests=3, max_cost_usd=0, request_reserve=0)
    with patch("urllib.request.urlopen") as request:
        assert google_places.fetch_place_data("923609016", "Example AS", budget=budget) == []
        request.assert_not_called()
    assert budget.requests == 0
    assert budget.try_start_request()
