"""The entry guards, before any connection is opened.

A writer that drops a field writes an entity that looks correct but is not. These
tests pin the whitelist and the claim shapes: every refusal here happens without
the database, so a wrong input costs nothing.
"""

import pytest

from arw.db.claims import normalize_claims, validate_entity
from arw.db.errors import FastWbiError


def item(**overrides) -> dict:
    entity = {
        "type": "item",
        "labels": {"en": {"language": "en", "value": "A label"}},
        "descriptions": {"en": {"language": "en", "value": "A description"}},
        "aliases": {},
        "claims": {},
        "sitelinks": {},
    }
    entity.update(overrides)

    return entity


def statement(**overrides) -> dict:
    claim = {
        "mainsnak": {
            "snaktype": "value",
            "property": "P1",
            "datatype": "string",
            "datavalue": {"value": "a value", "type": "string"},
        },
        "type": "statement",
        "rank": "normal",
    }
    claim.update(overrides)

    return claim


def test_an_entity_field_the_writer_does_not_reproduce_is_refused():
    with pytest.raises(FastWbiError) as refusal:
        validate_entity(item(datatype="string"))

    assert "datatype" in str(refusal.value)


def test_an_entity_carrying_an_id_is_refused():
    """A caller that passes ``wbi.item.get(id).get_json()`` would write a second item."""
    with pytest.raises(FastWbiError) as refusal:
        validate_entity(item(id="Q1"))

    assert "must not carry an id" in str(refusal.value)


def test_a_property_without_a_datatype_is_refused():
    with pytest.raises(FastWbiError) as refusal:
        validate_entity(
            {
                "type": "property",
                "labels": {"en": {"language": "en", "value": "A label"}},
                "descriptions": {},
                "aliases": {},
                "claims": {},
            }
        )

    assert refusal.value.code == "param-illegal"
    assert "wikibase-api-not-recognized-datatype" in refusal.value.messages_names


def test_a_term_must_hold_a_language_and_a_value():
    with pytest.raises(FastWbiError):
        validate_entity(
            item(labels={"en": {"language": "fr", "value": "A label"}})
        )


def test_a_statement_carrying_an_id_is_refused():
    with pytest.raises(FastWbiError) as refusal:
        normalize_claims({"P1": [statement(id="Q1$UUID")]}, "Q2")

    assert "must not carry an id" in str(refusal.value)


def test_a_snak_carrying_a_hash_is_refused():
    snak = dict(statement()["mainsnak"], hash="0" * 40)
    with pytest.raises(FastWbiError) as refusal:
        normalize_claims({"P1": [statement(mainsnak=snak)]}, "Q2")

    assert "must not carry a hash" in str(refusal.value)


def test_a_populated_qualifier_order_is_refused():
    with pytest.raises(FastWbiError) as refusal:
        normalize_claims(
            {"P1": [statement(**{"qualifiers-order": ["P2"]})]}, "Q2"
        )

    assert "populated" in str(refusal.value)


def test_a_novalue_snak_is_refused():
    snak = dict(statement()["mainsnak"], snaktype="novalue")
    snak.pop("datavalue")
    with pytest.raises(FastWbiError) as refusal:
        normalize_claims({"P1": [statement(mainsnak=snak)]}, "Q2")

    assert "novalue" in str(refusal.value)


def test_an_unknown_rank_is_refused_with_the_api_message():
    with pytest.raises(FastWbiError) as refusal:
        normalize_claims({"P1": [statement(rank="bogus")]}, "Q2")

    assert str(refusal.value) == "The rank bogus is not a valid rank."
