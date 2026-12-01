from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
import pytest

from norway_company_agent.batch import terminal_envelope
from norway_company_agent.connectors.regulatory_licenses import cleaning_register_observations
from norway_company_agent.discovery import probe_heuristic_domain
from norway_company_agent.external_footprint import publishable_observation
from norway_company_agent.identity import apply_entity_identity_gate, published_website_url
from norway_company_agent.website import _inline_recruitment_roles, _recruitment_table_rows
from run_agent import apply_live_registry_precedence, inline_career_advert


@pytest.mark.parametrize("name, target", [
    ("Scandell Belysning AS", "https://scandell.com"),
    ("Th. Fossheim jr. A/S", "https://thfossheim.no"),
])
def test_brand_and_historical_name_variants_are_candidate_urls(monkeypatch, name, target):
    monkeypatch.setattr("socket.getaddrinfo", lambda *args: [object()])
    profile = {"name": name, "organisation_number": "123456785"}
    assert probe_heuristic_domain(profile, accept_candidate=lambda url: url == target) == target


def test_acronym_footer_links_full_registry_identity():
    org = "123456785"
    home = "https://bof.no/"
    name = "BOF (Børenes Organisasjonsforbund)"
    profile = {"name": name, "legal_form": "FLI", "organisation_number": org, "evidence": {
        "registry_live": {"status": "available", "value": {"organisation_number": org, "name": name, "website": home}},
    }}
    website = {"status": "available", "source_url": home, "content_sha256": "a" * 64,
               "value": {"title": "Hjem", "final_url": home, "content_sha256": "a" * 64,
                         "identity_text_excerpt": "Org.nr BOF: 123456785"}}
    accepted = apply_entity_identity_gate(profile, website, require_legal_operator=True)["website"]
    assert published_website_url(accepted) == home
    assert accepted["value"]["operator_proof"]["literal_excerpt"] == "Org.nr BOF: 123456785"


def test_live_business_municipality_updates_a_stale_bulk_profile():
    profile = {"municipality": "SKIEN", "municipality_number": "4003", "employees": 45}
    registry = {"source_type": "official_registry_live", "status": "available", "value": {
        "business_address": {"kommune": "PORSGRUNN", "kommunenummer": "4001"},
        "postal_address": {"kommune": "SKIEN", "kommunenummer": "4003"},
        "employees": 46,
    }}
    apply_live_registry_precedence(profile, registry)
    assert profile == {"municipality": "PORSGRUNN", "municipality_number": "4001", "employees": 46, "former_names": []}


def test_group_recruitment_table_yields_a_notice_for_the_verified_branch_only():
    org, home = "123456785", "https://flid.no/"
    branch_url, jobs_url = home + "frisor-drammen/", home + "ledige-stillinger/"
    stamp = "2026-11-30T12:01:00Z"
    html = """<table><tr><td>Flid Frisør Drammen</td><td>Soussjef</td><td><a href="/sok">Søk nå</a></td></tr>
    <tr><td>Flid Frisør Oslo</td><td>Daglig leder</td><td><a href="/sok">Søk nå</a></td></tr></table>"""
    registry = {"organisation_number": org, "name": "FLID FRISØR DRAMMEN AS", "website": home, "telefon": "90 11 22 33"}
    profile = {"name": registry["name"], "organisation_number": org, "evidence": {
        "registry_live": {"status": "available", "source_type": "official_registry_live",
                          "source_url": f"https://data.brreg.no/enhetsregisteret/api/enheter/{org}",
                          "content_sha256": "a" * 64, "retrieved_at": stamp, "value": registry},
        "website": {"status": "available", "source_url": home, "content_sha256": "b" * 64, "retrieved_at": stamp,
                    "value": {"final_url": home, "title": "Flid Group", "pages": [
                        {"url": branch_url, "content_sha256": "c" * 64, "heading": "Frisør Drammen",
                         "visible_text_excerpt": "Flid Frisør Drammen. Telefon 90 11 22 33."},
                        {"url": jobs_url, "content_sha256": "d" * 64,
                         "recruitment_listing_rows": _recruitment_table_rows(jobs_url, BeautifulSoup(html, "html.parser"))},
                    ]}},
    }}
    result = terminal_envelope(profile, run_id="test", modules=("website",), started_at=stamp,
                               completed_at=stamp, require_legal_operator=True)
    shown = {c["field"]: c["value"] for c in result["claims"] if c["availability"] == "available"}
    assert shown["first_party_recruitment_notice"]["listed_roles"] == ["Soussjef"]
    assert shown["first_party_recruitment_notice"]["opening_status"] == "unverified"
    assert "job_postings" not in shown and "official_website" not in shown


@pytest.mark.parametrize(("path", "html", "titles"), [
    ("ledige-stillinger", "<h2>Ledige stillinger</h2><p>Vi er på jakt etter sjåfører til kjøring på dagtid.</p>",
     ["sjåfører"]),
    ("stilling", """<h4>Sesongarbeider dekkskift</h4><p>Vi søker sesongarbeidere for kommende høst.</p>
        <h4>Kvalifikasjoner</h4><p>""" + "Erfaring med dekkskift. " * 50 + """</p>
        <a href="/recruitment">Jeg ønsker å søke</a>
        <h4>Kundeveileder ved innsjekking</h4><p>Tidsavgrenset vikariat.</p><a href="mailto:job@example.com">Jeg ønsker å søke</a>
        <h4>Utvikler – åpen søknad</h4><p>Vi søker alltid utviklere. Send en uoppfordret søknad.</p>""",
     ["Sesongarbeider dekkskift", "Kundeveileder ved innsjekking"]),
    ("jobb-hos-oss", """<h2>Ledige stillinger.</h2><h2>Service Tekniker</h2>
        <p>Service teknikere, mekanikere og reparatører.</p><a href="#mer">Les mer</a>
        <h2>Mekanisk Vedlikehold i Tungindustri</h2><p>Send oss en åpen søknad.</p>""", ["Service Tekniker"]),
    ("karriere", """<h2>Utvikler</h2><p>Stillingen er besatt. Send søknad for andre roller.</p>
        <h2>Montør</h2><p>Søknadsfrist: 2020-01-01. Søk her.</p>""", []),
    ("tjenester", "<h2>Ledige stillinger</h2><p>Vi er på jakt etter sjåfører til kjøring på dagtid.</p>", []),
])
def test_inline_careers_publish_role_notices_without_claiming_open_vacancies(path, html, titles):
    home = "https://www.example.no/"
    url = home + path
    stamp = datetime.now(timezone.utc).isoformat()
    roles = _inline_recruitment_roles(url, BeautifulSoup(html, "html.parser"))
    assert [role["title"] for role in roles] == titles
    page = {"url": url, "retrieved_at": stamp, "content_sha256": "a" * 64, "inline_recruitment_roles": roles}
    assert inline_career_advert(page) is None
    profile = {"name": "Example AS", "organisation_number": "123456785", "website": home, "evidence": {
        "registry_live": {"status": "available", "retrieved_at": stamp, "content_sha256": "c" * 64,
                          "source_url": "https://data.brreg.no/enhetsregisteret/api/enheter/123456785",
                          "value": {"name": "Example AS", "organisation_number": "123456785", "website": home}},
        "website": {"status": "available", "source_url": home, "content_sha256": "b" * 64, "retrieved_at": stamp,
                    "value": {"final_url": home, "title": "Example AS", "pages": [page],
                              "identity_text_excerpt": "Example AS · Org.nr. 123 456 785"}},
    }}
    result = terminal_envelope(profile, run_id="test", modules=("website",), started_at=stamp,
                               completed_at=stamp, require_legal_operator=True)
    shown = {c["field"]: c["value"] for c in result["claims"] if c["availability"] == "available"}
    if titles:
        assert shown["first_party_recruitment_notice"]["listed_roles"] == titles
        assert shown["first_party_recruitment_notice"]["opening_status"] == "unverified"
    else:
        assert "first_party_recruitment_notice" not in shown
    assert "job_postings" not in shown


def test_dated_inline_job_reuses_verified_first_party_advert_contract():
    home = "https://www.example.com/"
    url = home + "karriere"
    now = datetime.now(timezone.utc)
    closing = (now.date() + timedelta(days=12)).isoformat()
    html = f"""<h2>Servicetekniker</h2><p>Example AS søker en servicetekniker til vårt verksted.
        Arbeidet består av service, feilsøking og reparasjon av tekniske installasjoner.
        Send søknad med CV. Søknadsfrist: {closing}. Vi intervjuer aktuelle kandidater fortløpende.</p>"""
    page = {"url": url, "retrieved_at": now.isoformat(), "content_sha256": "a" * 64,
            "inline_recruitment_roles": _inline_recruitment_roles(url, BeautifulSoup(html, "html.parser"))}
    advert = inline_career_advert(page)
    assert advert and advert["application_due"] == closing
    from norway_company_agent.verified_items import validate_job_item

    assert validate_job_item(advert, org="123456785", company_name="Example AS", site_url=home, site_publishable=True)[0]
    assert not validate_job_item(advert, org="123456785", company_name="Different AS", site_url=home, site_publishable=True)[0]


def test_cleaning_register_keeps_exact_main_entity_status_and_snapshot_date():
    raw = b"""<Register><Metadata><DatoTidGenerert>2026-11-30T03:06:35.4658722+01:00</DatoTidGenerert></Metadata>
    <Registernavn>Renhold</Registernavn><Virksomhet><Hovedenhet><Organisasjonsnummer>123456785</Organisasjonsnummer>
    <Godkjenningsstatus>Ikke godkjent</Godkjenningsstatus></Hovedenhet>
    <Underenheter><Avdeling><Organisasjonsnummer>123456786</Organisasjonsnummer></Avdeling>
    </Underenheter></Virksomhet></Register>"""
    orgs = {"123456785", "123456786"}
    rows = cleaning_register_observations(raw, orgs, "2026-11-30T08:00:00Z")
    assert [row["organisation_number"] for row in rows] == ["123456785"]
    assert rows[0]["metrics"]["status"] == "Ikke godkjent"
    assert publishable_observation(rows[0])
    assert rows[0]["metrics"]["status_as_of"].startswith("2026-11-30")
    assert cleaning_register_observations(raw, orgs, "2026-12-04T08:00:00Z") == []
