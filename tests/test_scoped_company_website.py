import pytest

from norway_company_agent.batch import terminal_envelope
from norway_company_agent.connectors.scoped_company_sources import assess_group_site_presence


def test_exact_declared_directory_page_can_use_registry_contact_and_address():
    registry = {"organisation_number": "123456789", "mobil": "90 12 34 56", "epostadresse": "clinic@example.no"}
    address = {"adresse": ["Rosenvegen 7"], "postnummer": "1234"}
    declared = "https://directory.example.no/bedrift?clinic&id=15"
    entry = {"url": declared, "content_sha256": "a" * 64,
             "visible_text_excerpt": "Veterinary office. 90123456 / clinic@example.no. Rosenvegen 7, 1234."}
    options = {"declared_url": declared, "org": "123456789", "company": "NORDVIK VETERINÆR AS",
               "address": address, "registry": registry}
    assert assess_group_site_presence(entry, **options)["value"]["relationship"] == "local_company_listing_on_shared_domain"
    assert assess_group_site_presence({**entry, "url": declared.replace("=15", "=16")}, **options) is None
    assert assess_group_site_presence({**entry, "visible_text_excerpt": "90123456, Rosenvegen 7, 1234"}, **options) is None


ORG = "123456789"
DOMAIN = "https://group.example/"


def page(path, text, title=""):
    return {
        "url": DOMAIN + path,
        "content_sha256": "a" * 64,
        "retrieved_at": "2026-11-29T00:00:00Z",
        "title": title,
        "main_text_excerpt": text,
    }


def assess(source, *, declared=DOMAIN, company="NORDVIK BAKERI AS", street="Rosenvegen 7"):
    return assess_group_site_presence(
        source, declared_url=declared, org=ORG, company=company,
        address={"adresse": [street], "postnummer": "0183"},
    )


def test_shared_contact_page_matches_exact_company_and_address():
    record = assess(page("kontakt", "South AS Industriveien 14, 0666 Oslo\nNordvik Bakeri AS\nRosenvegen 7, 0183 Oslo"))
    assert record["value"] == {
        "url": f"{DOMAIN}kontakt", "organisation_number": ORG,
        "relationship": "local_company_listing_on_shared_domain",
    }
    assert record["literal_excerpt"] == "Nordvik Bakeri AS\nRosenvegen 7, 0183"


def test_scoped_branch_accepts_registered_street_spelling_variant():
    record = assess(page("shops/nordvik-bakeri", "Nordvik Bakeri\nRosenveien 7, 0183 Oslo"))
    assert record["value"]["url"].endswith("/shops/nordvik-bakeri")


def test_local_branch_matches_merged_brand_and_exact_address():
    record = assess(
        page("shops/eike", "Skogslia 7, 0183 Oslo. Velkommen til Nordvik Eike.", "Lokalt utsalg i Eike"),
        company="NORD VIK EIKE AS", street="Skogslien 7",
    )
    assert record["value"]["url"].endswith("/shops/eike")


def test_dedicated_page_can_transliterate_norwegian_legal_name_in_path():
    record = assess(
        page("soerenggaard", "Søreng Gård\nRosenvegen 7\n0183 Oslo", "Søreng Gård — Gruppe AS"),
        company="SØRENG GÅRD AS",
    )
    assert record["value"]["url"].endswith("/soerenggaard")


@pytest.mark.parametrize("source", [
    page("", "Nordvik Bakeri AS Rosenvegen 7, 0183 Oslo"),
    page("contact", "Nordvik Bakeri Rosenvegen 7, 0183 Oslo"),
    page("contact", "Nordvik Bakeri AS Rosenvegen 7, 0265 Oslo"),
    page("contact", "Nordvik Bakeri AS Rosenvegen 71, 0183 Oslo"),
    page("contact", "Nordvik Bakeri AS South Workshop AS Rosenvegen 7, 0183 Oslo"),
    page("contact", "Nordvik Bakeri AS serves South Workshop at Rosenvegen 7, 0183 Oslo"),
    page("shops/nordvik-bakeri", "South Workshop AS Rosenvegen 7, 0183 Oslo Nordvik Bakeri"),
])
def test_shared_domain_does_not_inherit_others_identity(source):
    assert assess(source) is None


def test_scoped_company_page_must_match_registry_domain():
    source = page("contact", "Nordvik Bakeri AS Rosenvegen 7, 0183 Oslo")
    assert assess(source, declared="https://separate.example/") is None


def test_bound_group_registration_cannot_be_taken_from_next_company():
    matching = page("our-group", f"Our group companies Nordvik Bakeri AS Registration: {ORG}")
    assert assess(matching)["value"]["relationship"] == "legal_entity_on_group_domain"
    matching["main_text_excerpt"] = f"Our group companies Nordvik Bakeri AS Other AS Registration: {ORG}"
    assert assess(matching) is None


def test_shared_invoice_section_binds_the_number_to_the_local_legal_name():
    company = "Nordvik Bakeri AS"
    entry = page("about", f"Fakturaadresser Nordvik Forbund/{company} Org.nr Nordvik Forbund 123 456 785 "
                           f"eller org.nr Nordvik Bakeri {ORG} Faktura ønskes som EHF.")
    options = {"declared_url": entry["url"], "org": ORG, "company": company,
               "registry": {"organisation_number": ORG}}
    assert assess_group_site_presence(entry, **options)["value"]["relationship"] == "legal_entity_on_group_domain"
    entry["main_text_excerpt"] = entry["main_text_excerpt"].replace(f"Nordvik Bakeri {ORG}", f"Nordvik Frakt {ORG}")
    assert assess_group_site_presence(entry, **options) is None


def test_evaluator_envelope_preserves_local_link_without_promoting_group_homepage():
    contact = page("contact", "Nordvik Bakeri AS Rosenvegen 7, 0183 Oslo")
    now = contact["retrieved_at"]
    registry = {
        "status": "available", "source_url": f"https://data.brreg.no/enhetsregisteret/api/enheter/{ORG}",
        "content_sha256": "b" * 64,
        "value": {
            "organisasjonsnummer": ORG, "navn": "Nordvik Bakeri AS", "hjemmeside": DOMAIN,
            "forretningsadresse": {"adresse": ["Rosenvegen 7"], "postnummer": "0183"},
        },
    }
    website = {"status": "available", "source_url": DOMAIN, "content_sha256": "c" * 64,
               "value": {"final_url": DOMAIN, "pages": [contact], "title": "Nordvik Holdings"}}
    profile = {"organisation_number": ORG, "name": "Nordvik Bakeri AS",
               "evidence": {"registry_live": registry, "website": website}}

    result = terminal_envelope(profile, run_id="local-listing", modules=[], started_at=now, completed_at=now,
                               require_legal_operator=True)
    claims = {claim["field"]: claim for claim in result["claims"]}
    assert "registry_declared_website" not in claims
    assert claims["official_website"]["availability"] != "available"
    scoped = claims["group_website_company_page"]
    assert scoped["value"]["url"] == contact["url"]
    assert set(scoped["evidence_ids"]) <= {entry["id"] for entry in result["evidence"]}
    assert result["profile"]["website_relationships"][0]["scope"] == "local_company_listing_on_shared_domain"
