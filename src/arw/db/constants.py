"""The database members of one entity type.

Every value here came from ``scripts/inventory.py`` and a capture of an API save
on this wiki. A Wikibase release can move a table or a namespace, so re-derive
these values when the wiki version changes; do not treat them as constants of
MediaWiki.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class EntityKind:
    """What differs between an item and a property, in one place."""

    name: str
    prefix: str
    namespace: int
    content_model: str
    counter_type: str
    summary: str
    term_table: str
    term_entity_column: str
    page_props: tuple[str, ...]
    has_sitelinks: bool
    has_datatype: bool


ITEM = EntityKind(
    name="item",
    prefix="Q",
    namespace=120,
    content_model="wikibase-item",
    counter_type="wikibase-item",
    summary="/* wbeditentity-create-item:0| */",
    term_table="wbt_item_terms",
    term_entity_column="wbit_item_id",
    page_props=("wb-claims", "wb-sitelinks", "wb-identifiers"),
    has_sitelinks=True,
    has_datatype=False,
)

PROPERTY = EntityKind(
    name="property",
    prefix="P",
    namespace=122,
    content_model="wikibase-property",
    counter_type="wikibase-property",
    summary="/* wbeditentity-create-property:0| */",
    term_table="wbt_property_terms",
    term_entity_column="wbpt_property_id",
    page_props=("wb-claims",),
    has_sitelinks=False,
    has_datatype=True,
)

KINDS = {"item": ITEM, "property": PROPERTY}
KINDS_BY_PREFIX = {kind.prefix: kind for kind in KINDS.values()}

# The term-store type column: 1 label, 2 description, 3 alias.
LABEL, DESCRIPTION, ALIAS = 1, 2, 3

# The property datatype of a snak decides the datavalue it carries. The three
# string datatypes store the same datavalue, which the API serves as "string".
DATATYPE_TO_DATAVALUE = {
    "string": "string",
    "external-id": "string",
    "edtf": "string",
    "url": "string",
    "time": "time",
    "quantity": "quantity",
    "monolingualtext": "monolingualtext",
    "globe-coordinate": "globecoordinate",
    "wikibase-item": "wikibase-entityid",
    "wikibase-property": "wikibase-entityid",
}

# A claim of one of these datatypes writes a row beside the page that no capture
# of this skill reproduces (imagelinks, or a shared Data: page). A url claim is
# reproduced: it writes one externallinks row, and the capture of this wiki
# showed its two values.
REFUSED_CLAIM_DATATYPES = {
    "commonsMedia": "imagelinks",
    "localMedia": "imagelinks",
    "geo-shape": "a Data: page",
    "tabular-data": "a Data: page",
}

RANKS = ("deprecated", "normal", "preferred")

# The comment of a create, keyed by the entity type name.
CREATE_SUMMARIES = {kind.name: kind.summary for kind in KINDS.values()}
