from copy import deepcopy

import pytest

from norway_company_agent.identity import apply_entity_identity_gate, published_website_url


ORG = "123456785"
HOME = "https://boreal.example/"


def registry_profile():
    return {
        "name": "Boreal Vev AS",
        "organisation_number": ORG,
        "evidence": {"registry_live": {"status": "available", "value": {
            "organisation_number": ORG, "website": HOME,
            "epostadresse": "post@boreal.example", "telefon": "22 11 44 77",
            "forretningsadresse": {"adresse": ["Vestre gate 15"], "postnummer": "1234"},
        }}},
    }


def gate_website(*, title="Boreal Vev", footer="", policy=None):
    value = {
        "title": title,
        "final_url": HOME,
        "identity_text_excerpt": footer,
        "content_sha256": "a" * 64,
        "pages": [],
    }
    if policy:
        value["pages"].append({
            "url": HOME + "pages/privacy-policy",
            "content_sha256": "b" * 64,
            "main_text_excerpt": policy,
        })
    record = {"status": "available", "source_url": HOME, "content_sha256": "a" * 64, "value": value}
    return apply_entity_identity_gate(registry_profile(), deepcopy(record), require_legal_operator=True)["website"]


@pytest.mark.parametrize("statement", [
    "Boreal Vev AS, Norway, is responsible for this website.",
    'Boreal Vev AS ("we", "us") operates the https://boreal.example/ website.',
])
def test_declared_policy_can_verify_exact_operator_without_org_number(statement):
    website = gate_website(policy=statement)
    assert published_website_url(website) == HOME
    proof = website["value"]["operator_proof"]
    assert proof["source_url"] == HOME + "pages/privacy-policy"
    assert proof["content_sha256"] == "b" * 64
    assert proof["method"] == "registered_site_operator_declaration"


def test_policy_declaring_operator_of_different_website_is_insufficient():
    website = gate_website(title="Webshop", policy="Boreal Vev AS operates https://other.example/ for its members.")
    assert published_website_url(website) is None


@pytest.mark.parametrize("footer", [
    "Boreal Vev, Vestre gate 15, 1234 Oslo.",
    "Boreal Vev, post@boreal.example, telefon 22 11 44 77.",
])
def test_contact_block_can_corroborate_exact_operator(footer):
    website = gate_website(footer=footer)
    assert published_website_url(website) == HOME
    assert website["value"]["operator_proof"]["method"] == "registered_site_contact_block"


@pytest.mark.parametrize("title,footer", [
    ("Other Group AS | Boreal Vev", "Boreal Vev, Vestre gate 15, 1234 Oslo."),
    ("Boreal Vev", "Boreal Vev, post@boreal.example, Org.nr 987 654 321, telefon 22 11 44 77."),
    ("Boreal Vev", "Boreal Vev, post@boreal.example. A directory page."),
])
def test_contact_block_rejects_shared_site_foreign_number_and_single_signal(title, footer):
    assert published_website_url(gate_website(title=title, footer=footer)) is None


@pytest.mark.parametrize("text, declared, result", [
    ("Boreal Vev AS leverer tekstiler. Kontaktinformasjon Vestre gate 15, 1234 Oslo.", False, True),
    ("Boreal Vev AS leverer tekstiler. Kontaktinformasjon Vestre gate 16, 1234 Oslo.", False, False),
    ("Boreal Vev AS er ledet av Dag Eksempel.", True, True),
    ("Boreal Vev AS er ledet av Per Eksempel.", True, False),
])
def test_exact_address_or_public_registry_role_can_verify_branded_site(text, declared, result):
    profile = registry_profile()
    url = "https://borealvev.no/"
    registry = profile["evidence"]["registry_live"]
    registry["source_type"] = "official_registry_live"
    registry["value"].update(navn=profile["name"], website=url if declared else None)
    profile["evidence"]["roles"] = {"status": "available", "value": {"roles": [
        {"role_code": "DAGL", "name": "Dag Eksempel", "inactive": False},
    ]}}
    page = {"url": url, "content_sha256": "a" * 64, "visible_text_excerpt": text}
    record = {"status": "available", "content_sha256": "a" * 64,
              "value": {"title": "Boreal Vev", "final_url": url, "pages": [page]}}
    website = apply_entity_identity_gate(profile, record, require_legal_operator=True)["website"]
    assert published_website_url(website) == (url if result else None)
    if result:
        proof = website["value"]["operator_proof"]
        assert proof["registry_modules"] == (["registry_live", "roles"] if declared else ["registry_live"])
        assert proof["literal_excerpt"] in text


def test_company_postbox_and_registry_phone_corroborate_branded_homepage():
    profile = registry_profile()
    registry = profile["evidence"]["registry_live"]
    registry["source_type"] = "official_registry_live"
    registry["value"].update(navn=profile["name"], website=None, postadresse={"adresse": ["Postboks 188"], "postnummer": "1234"})
    url = "https://borealvev.no/"
    page = {"url": url, "content_sha256": "a" * 64, "visible_text_excerpt": "Boreal Vev. Telefon 22 11 44 77. PB 188, 1234 Oslo."}
    record = {"status": "available", "content_sha256": "a" * 64,
              "value": {"title": "Boreal Vev", "final_url": url, "pages": [page]}}
    assert published_website_url(apply_entity_identity_gate(profile, record, require_legal_operator=True)["website"]) == url
    page["visible_text_excerpt"] = page["visible_text_excerpt"].replace("1234", "4321")
    assert published_website_url(apply_entity_identity_gate(profile, record, require_legal_operator=True)["website"]) is None
