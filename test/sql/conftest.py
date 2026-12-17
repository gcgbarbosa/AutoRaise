"""Support entities for the SQL suite, written through the writer itself.

The API suite writes its support properties and target item through the API. This
suite must not: the writer's guards read ``wbt_*`` and ``wb_property_info``, and
the API reaches both in a deferred update (30-113 ms later on this instance). A
test that writes a claim before those rows land is a race, and the writer would
report a property it cannot see.

Only the entities the tests read back still come from the API, which is what
proves Wikibase accepts the rows.
"""

from uuid import uuid4

import pytest
from support import write
from wikibaseintegrator.wbi_enums import WikibaseDatatype

# A property label is unique across properties in a language, so every support
# property carries the token of the run.
TOKEN = uuid4().hex[:8]


@pytest.fixture(scope="session")
def make_property(wbi):
    """A property of one datatype and one name, written once through the writer.

    The writer writes ``wb_property_info`` inside the same transaction, so the
    next guard in this suite sees the datatype without waiting.
    """
    written = {}

    def make(datatype: WikibaseDatatype, name: str) -> str:
        if (datatype, name) not in written:
            new_property = wbi.property.new()
            new_property.datatype = datatype
            new_property.labels.set(
                "en", f"SQL claim {name} property {datatype.value} {TOKEN}"
            )
            new_property.descriptions.set(
                "en", f"A SQL claim {name} property of {datatype.value} {TOKEN}"
            )
            written[(datatype, name)] = write(new_property.get_json())

        return written[(datatype, name)]

    return make


@pytest.fixture(scope="session")
def value_item(wbi) -> str:
    """The item an item-valued claim points at, written through the writer."""
    new_item = wbi.item.new()
    new_item.labels.set("en", f"SQL claim target item {TOKEN}")
    new_item.descriptions.set("en", f"A SQL claim target item {TOKEN}")

    return write(new_item.get_json())
