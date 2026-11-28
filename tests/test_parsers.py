"""Offline synthetic parser tests: these fixtures do not establish live site compatibility."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from innpred.parsers import (MAX_JSON_DEPTH, MAX_JSON_NODES, MAX_SCRIPT_BYTES, coordinates,
                             offers, parse_amount, property_type, records, type_key)


FIXTURES = Path(__file__).parent / "fixtures" / "parse"


def script(value):
    return '<script type="application/ld+json">' + json.dumps(value) + '</script>'


def test_synthetic_cards_are_isolated_and_diagnosed():
    html = (FIXTURES / "synthetic-cards.html").read_text(encoding="utf-8")
    diagnostics = []
    cards, links = records(html, diagnostics=diagnostics)
    assert [card["name"] for card in cards] == ["First Inn", "Second"]
    assert [card["property_id"] for card in cards] == ["first", "second"]
    assert cards[0]["url"] in links and cards[1]["url"] in links
    assert "offers" not in cards[1]
    offer_diagnostics = []
    result = offers(cards[0], diagnostics=offer_diagnostics)
    assert result == []  # Synthetic attributes do not establish a nightly pricing convention.
    assert offer_diagnostics[0]["reason"] == "unverified_price_components"
    assert offer_diagnostics[0]["parser"] == "property_card_attributes"
    assert offer_diagnostics[0]["property_reference"] == "first"
    assert offer_diagnostics[0]["inferred_fields"] == []
    assert all(d["parser"] == "property_card" for d in diagnostics)


def test_unclosed_nested_cards_never_share_title_url_or_offers():
    html = '''<div data-testid="property-card" data-property-id="a">
        <a href="/hotel/us/a.html"><span data-testid="title">Alpha
        <div data-testid="property-card" data-property-id="b">
        <a href="/hotel/us/b.html"><span data-testid="title">Beta</span></a>'''
    diagnostics = []
    cards, _ = records(html, diagnostics=diagnostics)
    assert [(c["property_id"], c["name"], c["url"]) for c in cards] == [
        ("a", "Alpha", "/hotel/us/a.html"), ("b", "Beta", "/hotel/us/b.html")]
    assert diagnostics[0]["reason"] == "unclosed_before_next_card"
    assert diagnostics[1]["reason"] == "unclosed_at_end_of_document"


def test_json_ld_limits_malformed_and_staged_output():
    valid = {"@type": "Hotel", "name": "One", "url": "/hotel/us/one.html"}
    nested = valid
    for _ in range(MAX_JSON_DEPTH + 2):
        nested = {"mainEntity": nested}
    diagnostics = []
    html = (script({"@graph": [valid, nested]}) + '<script type="application/ld+json">{bad</script>'
            + '<script type="application/ld+json">' + ' ' * (MAX_SCRIPT_BYTES + 1) + '</script>'
            + script(valid))
    found, _ = records(html, diagnostics=diagnostics)
    assert found == [valid]
    assert {d.get("reason") for d in diagnostics} >= {"depth_limit", "invalid_json", "script_size_limit"}
    diagnostics = []
    found, _ = records(script({"@graph": [None] * (MAX_JSON_NODES + 1)}), diagnostics=diagnostics)
    assert found == [] and diagnostics[-1]["reason"] == "node_limit"


def test_unclosed_json_ld_is_rejected_with_diagnostics():
    diagnostics = []
    found, _ = records('<script type="application/ld+json">{"@type":"Hotel"}', diagnostics=diagnostics)
    assert found == []
    assert diagnostics[-1]["reason"] == "unclosed_script"


def test_schema_graph_itemlist_and_candidate_links():
    doc = {"@graph": [{"@type": "ItemList", "itemListElement": [
        {"item": {"@type": "Hotel", "name": "One", "url": "/hotel/us/one.html"}},
        {"name": "Two", "item": "/hotel/us/two.html"}]}]}
    result, _ = records(script(doc))
    assert any(row.get("@type") == "Hotel" for row in result)
    assert any(row.get("url") == "/hotel/us/two.html" for row in result)


@pytest.mark.parametrize("value,locale,currency,expected", [
    ("1234.56", None, "USD", 1234.56), ("$1,234.56", "en-US", "USD", 1234.56),
    ("1.234,56 €", "de-DE", "EUR", 1234.56), ("1\u202f234,56 EUR", "fr-FR", "EUR", 1234.56),
    ("£ 42.00", "en-GB", "GBP", 42.0), ("1,234", None, "USD", None),
    ("1.234", None, "EUR", None), ("1,23", None, "EUR", None),
    ("1,23", "en-US", "USD", None), ("1.23", "de-DE", "EUR", None),
    ("$100", None, None, None), ("€100", None, "USD", None),
    ("USD 100 EUR", None, "USD", None), ("1e3", None, "USD", None),
    ("1$20", None, "USD", None), ("1USD20", None, "USD", None),
    ("-1", None, "USD", None), (True, None, "USD", None),
    ("12.00", "xx-XX", "USD", None), ("NaN", None, "USD", None),
])
def test_amount_parsing(value, locale, currency, expected):
    assert parse_amount(value, locale=locale, currency=currency) == expected


def test_explicit_offer_semantics_and_direct_field_provenance():
    record = json.loads((FIXTURES / "synthetic-offers.json").read_text(encoding="utf-8"))
    diagnostics = []
    result = offers(record, diagnostics=diagnostics)
    assert result[0]["price"] == 1234.56
    assert diagnostics[0]["status"] == "recognized"
    assert diagnostics[0]["direct_fields"] >= ["available"]
    assert "currency" in diagnostics[0]["direct_fields"]
    assert diagnostics[0]["property_provenance"] == "enclosing_record"
    assert diagnostics[0]["inferred_fields"] == []
    assert diagnostics[0]["missing_fields"] == []


@pytest.mark.parametrize("mutation,reason", [
    ({"price_semantics": None}, "unspecified_price_semantics"),
    ({"price_semantics": "per_person"}, "incompatible_price_semantics"),
    ({"price_semantics": "minimum"}, "incompatible_price_semantics"),
    ({"@type": "AggregateOffer"}, "aggregate_offer"),
    ({"price": "1,234", "locale": None}, "missing_invalid_or_ambiguous_price"),
    ({"currency": None}, "missing_or_invalid_currency"),
    ({"checkin": None}, "missing_or_invalid_stay"),
    ({"guests": None}, "missing_or_invalid_party_size"),
    ({"available": None}, "missing_or_invalid_availability"),
    ({"available": False}, "unavailable_with_price"),
    ({"availability": "https://schema.org/OutOfStock"}, "conflicting_availability"),
    ({"priceCurrency": "USD"}, "conflicting_offer_fields"),
    ({"checkinDate": "2030-06-15"}, "missing_or_invalid_stay"),
    ({"discount": "10%"}, "ambiguous_price_components"),
    ({"mandatory_fees": 10}, "ambiguous_price_components"),
    ({"tax_included": False}, "excluded_or_conflicting_price_components"),
    ({"tax_included": None}, "excluded_or_conflicting_price_components"),
    ({"taxIncluded": False}, "excluded_or_conflicting_price_components"),
    ({"priceUnit": "per person"}, "unsupported_price_unit"),
])
def test_offer_rejections_are_diagnostic(mutation, reason):
    record = json.loads((FIXTURES / "synthetic-offers.json").read_text(encoding="utf-8"))
    record["offers"][0].update(mutation)
    diagnostics = []
    assert offers(record, diagnostics=diagnostics) == []
    assert diagnostics[0]["reason"] == reason
    assert diagnostics[0]["status"] == "rejected"


def test_no_identity_or_fabricated_request_context():
    record = json.loads((FIXTURES / "synthetic-offers.json").read_text(encoding="utf-8"))
    del record["url"]
    diagnostics = []
    assert offers(record, diagnostics=diagnostics) == []
    assert diagnostics[0]["reason"] == "missing_property_identity"
    assert diagnostics[0]["property_reference"] is None


def test_offer_traversal_is_bounded_and_cycles_are_safe():
    record = {"url": "/hotel/us/one.html"}
    record["offers"] = [record]
    assert offers(record) == []
    diagnostics = []
    record["offers"] = [None] * 10001
    assert offers(record, diagnostics=diagnostics) == []
    assert diagnostics[-1]["reason"] == "node_limit"


def test_taxonomy_aliases_do_not_collapse_distinct_lodging_types():
    assert type_key("Bed & Breakfast") == type_key("BedAndBreakfast")
    assert type_key("holiday home") == type_key("VacationRental")
    assert type_key("Guest House") == type_key("GuestHouse")
    assert type_key("Hotel") != type_key("LodgingBusiness")
    assert property_type({"@type": ["LodgingBusiness", "GuestHouse"]}) == "GuestHouse"
    assert coordinates({"latitude": float("nan"), "longitude": 0}) is None
    assert coordinates({"latitude": True, "longitude": 0}) is None


def test_explicit_rate_terms_are_preserved_without_inference():
    record = json.loads((FIXTURES / "synthetic-offers.json").read_text(encoding="utf-8"))
    record["offers"][0].update(roomCategory="suite", ratePlan="flexible", refundable=True,
                                breakfastIncluded=False, taxIncluded=True)
    del record["offers"][0]["tax_included"]
    quote = offers(record)[0]
    assert (quote["room_category"], quote["rate_plan"], quote["refundable"],
            quote["breakfast_included"], quote["tax_included"]) == ("suite", "flexible", True, False, True)
    record["offers"][0]["breakfast_included"] = True
    diagnostics = []
    assert offers(record, diagnostics=diagnostics) == []
    assert diagnostics[0]["reason"] == "conflicting_offer_fields"


def test_crossed_out_card_offer_is_not_harvested():
    html = '''<div data-testid="property-card" data-property-id="a">
        <del><span data-testid="nightly-offer" data-checkin="2030-06-14"
        data-checkout="2030-06-15" data-price="100" data-currency="USD"
        data-guests="2" data-available="true"></span></del></div>'''
    card = records(html)[0][0]
    assert "offers" not in card
