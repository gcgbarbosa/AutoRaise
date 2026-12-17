"""The entry-point guards the writer makes before it opens the database.

A writer that drops a field writes an entity that looks correct and is not. The
whitelist refuses every field the writer does not reproduce, and the three computed
values of a claim are refused when a caller passes them: an entity id, a statement
id, and a snak hash. These checks are pure, so this file is unmarked.
"""

import pytest
from wikibaseintegrator.wbi_exceptions import MWApiError

from arw.db import entities


def item(**overrides) -> dict:
    """An item JSON the writer accepts, with the given fields replaced."""
    data = {
        "type": "item",
        "labels": {"en": {"language": "en", "value": "Guard item"}},
        "descriptions": {"en": {"language": "en", "value": "A guard item"}},
        "aliases": {},
        "sitelinks": {},
        "claims": {},
    }
    data.update(overrides)

    return data


def statement(*, snak: dict | None = None, **fields) -> dict:
    """One claim on P1 with a string value, plus the fields that were given."""
    mainsnak = {
        "snaktype": "value",
        "property": "P1",
        "datavalue": {"value": "x", "type": "string"},
    }
    mainsnak.update(snak or {})
    data = {"mainsnak": mainsnak, "type": "statement", "rank": "normal"}
    data.update(fields)

    return data


def test_the_accepted_item_parses():
    assert entities.parse(item()).labels == {"en": "Guard item"}


def test_an_entity_id_is_refused():
    with pytest.raises(ValueError, match="carries an id"):
        entities.parse(item(id="Q1"))


def test_an_unknown_top_level_key_is_refused_by_name():
    with pytest.raises(ValueError, match="pageid"):
        entities.parse(item(pageid=1))


def test_a_statement_id_is_refused():
    claim = statement(id="Q1$00000000-0000-0000-0000-000000000000")
    with pytest.raises(ValueError, match="statement id"):
        entities.parse(item(claims={"P1": [claim]}))


def test_a_snak_hash_is_refused():
    claim = statement(snak={"hash": "a" * 40})
    with pytest.raises(ValueError, match="snak hash"):
        entities.parse(item(claims={"P1": [claim]}))


def test_a_populated_qualifiers_order_is_refused():
    claim = statement()
    claim["qualifiers"] = {}
    claim["qualifiers-order"] = ["P2"]
    with pytest.raises(ValueError, match="qualifiers-order"):
        entities.parse(item(claims={"P1": [claim]}))


def test_a_novalue_snak_is_refused_by_name():
    claim = statement(snak={"snaktype": "novalue"})
    with pytest.raises(ValueError, match="novalue"):
        entities.parse(item(claims={"P1": [claim]}))


def test_a_non_empty_sitelinks_map_is_refused():
    with pytest.raises(ValueError, match="sitelinks"):
        entities.parse(item(sitelinks={"enwiki": {"site": "enwiki", "title": "X"}}))


def test_a_property_without_a_datatype_is_refused():
    data = {
        "type": "property",
        "labels": {},
        "descriptions": {},
        "aliases": {},
        "claims": {},
    }

    with pytest.raises(MWApiError) as refusal:
        entities.parse(data)

    assert refusal.value.code == "param-illegal"


def test_a_property_with_sitelinks_is_refused_by_name():
    data = {
        "type": "property",
        "datatype": "string",
        "labels": {},
        "descriptions": {},
        "aliases": {},
        "claims": {},
        "sitelinks": {},
    }

    with pytest.raises(ValueError, match="sitelinks"):
        entities.parse(data)
