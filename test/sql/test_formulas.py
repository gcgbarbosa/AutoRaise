"""The formulas MediaWiki computes, against values a capture proved.

These are the vectors the method was derived from: the size and the sha1 of a
captured blob, and the hash of each kind of snak. Each expected value came from the
binlog capture of a real API save, or from the hash the API served back for the
claim it stored, and was reproduced here before it was written down. A change to a
formula that the wiki still accepts fails here first.

No database and no wiki are needed, so this file is unmarked.
"""

import json

import pytest

from arw.db import datavalues
from arw.db.serialization import (
    base36_sha1,
    php_json_encode,
    php_serialize,
    serialize_object,
    signed_crc32,
)

ITEM_BLOB = (
    '{"type":"item","id":"Q436","labels":[],"descriptions":[],'
    '"aliases":[],"claims":[],"sitelinks":[]}'
)
PROPERTY_BLOB = (
    '{"type":"property","datatype":"external-id","id":"P143","labels":[],'
    '"descriptions":[],"aliases":[],"claims":[]}'
)

# (property, datavalue as the stored blob holds it, hash the wiki served)
SNAK_VECTORS = [
    pytest.param(
        "P205",
        {"value": "the value f072246b", "type": "string"},
        "af50c51a46df4e21ec068d3a6c4723e153053128",
        id="string",
    ),
    pytest.param(
        "P146",
        {
            "value": {
                "time": "+2020-01-01T00:00:00Z",
                "timezone": 0,
                "before": 0,
                "after": 0,
                "precision": 11,
                "calendarmodel": "http://www.wikidata.org/entity/Q1985727",
            },
            "type": "time",
        },
        "8cd6635dd4873294e268094f8af716c7e31814a2",
        id="time",
    ),
    pytest.param(
        "P154",
        {
            "value": {
                "amount": "+42",
                "unit": "1",
                "upperBound": "+43",
                "lowerBound": "+41",
            },
            "type": "quantity",
        },
        "bc66a3a81792c72968c7aec9a32243483cdc1e38",
        id="quantity",
    ),
    pytest.param(
        "P154",
        {"value": {"amount": "+7.5", "unit": "1"}, "type": "quantity"},
        "931dfb55b891b58bcd368cd22da613c083c5a94b",
        id="quantity-without-bounds",
    ),
    pytest.param(
        "P155",
        {"value": {"text": "Texte é à", "language": "fr"}, "type": "monolingualtext"},
        "2909c5077a8d1d974c27191ad85bda15e87a8430",
        id="monolingualtext",
    ),
    pytest.param(
        "P156",
        {
            "value": {
                "latitude": 51.05,
                "longitude": 3.72,
                "altitude": None,
                "precision": 0.0001,
                "globe": "http://www.wikidata.org/entity/Q2",
            },
            "type": "globecoordinate",
        },
        "a77cb89d57bab3affb82663db3d4c2fba3405862",
        id="globecoordinate",
    ),
    pytest.param(
        "P147",
        {
            "value": {"entity-type": "item", "numeric-id": 435, "id": "Q435"},
            "type": "wikibase-entityid",
        },
        "1d261c8ee4d892bdd486d29475ec76280548c6c8",
        id="wikibase-entityid",
    ),
]


def test_the_blob_of_a_bare_item_has_the_captured_size_and_sha1():
    assert len(php_serialize(json.loads(ITEM_BLOB)).encode()) == 154
    assert base36_sha1(ITEM_BLOB) == "k9g6tlrredszphz5jrbk80suij4s6wf"


def test_the_blob_of_a_bare_property_has_the_captured_size_and_sha1():
    assert len(php_serialize(json.loads(PROPERTY_BLOB)).encode()) == 170
    assert base36_sha1(PROPERTY_BLOB) == "si6s1u5bji55zkw004tn73ai1wlofu9"


def test_the_encoder_escapes_a_slash_and_a_non_ascii_character():
    """The blob is `json_encode` with default flags: `\\/` and `\\uXXXX`."""
    assert php_json_encode({"g": "http://a/b", "t": "é"}) == (
        '{"g":"http:\\/\\/a\\/b","t":"\\u00e9"}'
    )


def test_an_empty_map_is_a_serialized_array():
    """An empty PHP array serializes as `a:0:{}` and encodes as `[]`."""
    assert php_serialize({"a": [], "b": {"en": "x"}}) == (
        'a:2:{s:1:"a";a:0:{}s:1:"b";a:1:{s:2:"en";s:1:"x";}}'
    )


def test_the_comment_hash_is_a_signed_crc32():
    assert signed_crc32("/* wbeditentity-create-item:0| */") == -1188182935


def test_a_reference_hashes_its_sorted_snak_hashes():
    assert (
        datavalues.reference_hash(["a13b59948b40685c3229291853b71a64f7b7422e"])
        == "dd5e37863f5adc08db4082c577f9531e2ad9df2a"
    )
    assert datavalues.reference_hash(["b" * 40, "a" * 40]) == datavalues.reference_hash(
        ["a" * 40, "b" * 40]
    )


def test_a_statement_id_starts_with_the_entity_id():
    assert datavalues.statement_id("Q1").startswith("Q1$")


def test_the_legacy_object_form_carries_both_lengths():
    assert serialize_object("A\\B", "x") == 'C:3:"A\\B":1:{x}'


@pytest.mark.parametrize(("property_id", "datavalue", "expected"), SNAK_VECTORS)
def test_a_snak_hash_matches_the_served_hash(property_id, datavalue, expected):
    assert datavalues.snak_hash(property_id, datavalues.canonical(datavalue)) == expected
