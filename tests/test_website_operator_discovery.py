from bs4 import BeautifulSoup


def test_client_description_uses_only_same_origin_identity_asset(monkeypatch):
    import io
    from norway_company_agent import website

    url = "https://atelier.example/"
    asset = url + "assets/index.js"
    raw = b'children:"Atelier Eksempel AS leverer tekstiler."},{children:"Ledet av Dag Eksempel, med erfaring."}'

    class Response(io.BytesIO):
        headers = {"Content-Type": "text/javascript"}

        def geturl(self):
            return asset

    monkeypatch.setattr(website, "_robots_allowed", lambda target, timeout: target == asset)
    monkeypatch.setattr(website, "_safe_urlopen", lambda request, timeout: Response(raw))
    soup = BeautifulSoup('<title>Atelier Eksempel AS</title><script type="module" src="/assets/index.js"></script>', "lxml")
    page, count = website._client_company_description(url, soup, "Atelier Eksempel AS", 2)
    assert page["url"] == asset
    assert "Ledet av Dag Eksempel" in page["site_company_description"]
    assert count == len(raw)
    soup.script["src"] = "https://other.example/index.js"
    assert website._client_company_description(url, soup, "Atelier Eksempel AS", 2) == (None, 0)

from norway_company_agent.website import _branch_links, _priority_links, _site_identity_text, normalize_homepage


def test_store_terms_get_the_first_identity_slot():
    soup = BeautifulSoup(
        '<a href="/pages/privacy-policy">Privacy</a>'
        '<a href="/pages/contact-us">Contact</a>'
        '<a href="/blogs/journal/about-us">About us</a>'
        '<a href="/jobs">Jobs</a>'
        '<a href="/pages/terms-conditions">Terms &amp; Conditions</a>',
        'html.parser',
    )
    assert _priority_links("https://example.no/", soup, limit=4)[0] == "https://example.no/pages/terms-conditions"


def test_local_branch_is_selected_by_legal_name_or_location():
    soup = BeautifulSoup(
        '<a href="/verksteder">Alle verksteder</a>'
        '<a href="/verksteder/nesttun">Nesttun</a>'
        '<a href="/verksteder/olsvik">Olsvik</a>'
        '<a href="/news/olsvik">Olsvik har ny sjef</a>'
        '<a href="/foldalgaard">Garden</a>'
        '<a href="https://external.example/verksteder/olsvik">Olsvik</a>',
        'html.parser',
    )
    assert _branch_links("https://example.no/", soup, "Fix Bil Olsvik AS") == [
        "https://example.no/verksteder/olsvik",
    ]
    assert _branch_links("https://example.no/", soup, "Foldal Gård AS") == [
        "https://example.no/foldalgaard",
    ]


def test_directory_locator_query_survives_url_normalization():
    assert normalize_homepage("example.no/bedrift?local-company&id=123&utm_campaign=test#hours") == (
        "https://example.no/bedrift?local-company&id=123"
    )


def test_store_registration_number_in_definition_list_is_retained():
    soup = BeautifulSoup(
        "<dl><dt>Company registration number:</dt><dd>995 732 203</dd></dl>",
        "html.parser",
    )
    assert "Company registration number: 995 732 203" in _site_identity_text(soup)
