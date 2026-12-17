"""The per-type values a Wikibase save writes, and the tables that differ.

Every value here was read from a capture of this instance (MediaWiki 1.36.3,
Wikibase 1.36.3-wmde.4), not from documentation. The namespace pair is the trap:
a property lives in 122, and 121 is the Item talk namespace. A writer that names
the property namespace 121 writes every property page into the item talk pages.

The compare in ``test_item_*`` reads the values back through the API, so a wrong
number fails those tests rather than staying silent.
"""

from dataclasses import dataclass

ITEM = "item"
PROPERTY = "property"


@dataclass(frozen=True)
class EntityType:
    """What changes between an item and a property, and what does not."""

    name: str
    namespace: int
    talk_namespace: int
    content_model: str
    id_type: str
    id_prefix: str
    summary: str
    term_table: str
    # The entity-number column of the term table, and its term-in-lang column.
    term_id_column: str
    term_in_lang_column: str
    term_id_is_unique: str

    def page_props(self, claims: int, identifiers: int, sitelinks: int):
        """The ``page_props`` rows, in the order a capture shows them.

        An item writes three rows on this instance; a property writes one. The
        ``unexpectedUnconnectedPage`` row of newer Wikibase versions is absent
        here, and the capture is the authority: adding it would be a difference
        the API never writes.
        """
        rows = [("wb-claims", str(claims), claims)]
        if self.name == ITEM:
            rows.append(("wb-sitelinks", str(sitelinks), sitelinks))
            rows.append(("wb-identifiers", str(identifiers), identifiers))

        return rows


ITEM_TYPE = EntityType(
    name=ITEM,
    namespace=120,
    talk_namespace=121,
    content_model="wikibase-item",
    id_type="wikibase-item",
    id_prefix="Q",
    summary="/* wbeditentity-create-item:0| */",
    term_table="wbt_item_terms",
    term_id_column="wbit_item_id",
    term_in_lang_column="wbit_term_in_lang_id",
    term_id_is_unique="wbit_id",
)

PROPERTY_TYPE = EntityType(
    name=PROPERTY,
    namespace=122,
    talk_namespace=123,
    content_model="wikibase-property",
    id_type="wikibase-property",
    id_prefix="P",
    summary="/* wbeditentity-create-property:0| */",
    term_table="wbt_property_terms",
    term_id_column="wbpt_property_id",
    term_in_lang_column="wbpt_term_in_lang_id",
    term_id_is_unique="wbpt_id",
)

BY_NAME = {ITEM: ITEM_TYPE, PROPERTY: PROPERTY_TYPE}

# ``wbt_term_in_lang.wbtl_type_id``: label, description, alias.
LABEL = 1
DESCRIPTION = 2
ALIAS = 3

# A claim on a property whose datatype is one of these writes ``imagelinks`` rows
# beside the page or needs a ``Data:`` page on the shared repository. Until a
# capture of each exists, the writer refuses them by name instead of writing a
# claim whose link rows are missing. A ``url`` claim is not here: the writer
# reproduces its ``externallinks`` rows.
CLAIM_DATATYPES_WITH_SIDE_ROWS = frozenset(
    {"commonsMedia", "localMedia", "geo-shape", "tabular-data"}
)

# The datavalue type a property datatype carries. ``edtf`` is stored as a string
# on this version, and both entity datatypes store a ``wikibase-entityid``.
DATAVALUE_BY_DATATYPE = {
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

# The entity type a ``wikibase-entityid`` value names, by its id prefix.
ENTITY_TYPE_BY_PREFIX = {"Q": ITEM, "P": PROPERTY}

# Datatypes the API of this instance refused at create time. The writer can put
# them on the wiki because the list lives in ``LocalSettings.php``; that is a
# real divergence, named in the docstring of ``FastWbi``.
API_REFUSED_DATATYPES = frozenset(
    {"form", "lexeme", "math", "musical-notation", "sense"}
)
