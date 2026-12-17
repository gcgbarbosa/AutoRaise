"""The values that differ between an item and a property, and the shared tables.

No value here is a contract of Wikibase. Each one is a fact of the wiki that
`inventory.py` and a binlog capture reported, on one day:

* the namespaces, from the page and watchlist rows of the capture, and from
  `inventory.py` for a wiki that holds no entity of the type yet;
* the content model name and the counter key, from `inventory.py`;
* the create summary, from the `comment` row of the capture;
* the term table of each type, from `inventory.py`;
* the `page_props` names, from the capture and `inventory.py`.

A wiki upgrade can move any of them. `inventory.py` reports them again, and a fresh
capture confirms them. The one value that is not in a table is the namespace: it
comes from `entitySources` in `LocalSettings.php`, so it is read from the wiki's
`siteinfo` when the writer is constructed (`arw.db.namespaces`), with the four `.env`
values as the fallback for a wiki whose API cannot be reached. A wiki that moves an entity
type to another namespace keeps serving its old pages as missing entities, so a
wrong namespace here is silent until a read-back.
"""

from dataclasses import dataclass

from arw.db import namespaces as namespaces_module
from arw.db.namespaces import Namespaces


@dataclass(eq=False)
class EntityKind:
    """One entity type: the ten values an item and a property do not share.

    Not frozen, and compared by identity: `namespace` and `talk_namespace` are
    rewritten in place by `configure` once, before the first write, because the
    wiki names them and every module that holds this object must see the same value.
    """

    name: str
    """`item` or `property`, as the entity JSON spells it."""

    prefix: str
    """The id prefix: `Q` for an item and `P` for a property."""

    namespace: int
    """The entity namespace the wiki serves this type from: `siteinfo`'s
    `defaultcontentmodel` entry, or the `ITEM_NAMESPACE` / `PROPERTY_NAMESPACE`
    fallback."""

    talk_namespace: int
    """The talk namespace beside it, as `siteinfo` registers the pair. It is written
    to `watchlist` beside the page."""

    content_model: str
    """`content_models.model_name`, from `inventory.py`."""

    counter_type: str
    """`wb_id_counters.id_type`, from `inventory.py`. One counter per type, so a
    property number never interleaves with an item number."""

    summary: str
    """The create summary of the API, from the `comment` row of a capture."""

    term_table: str
    """The item/property term table, from `inventory.py`."""

    term_entity_column: str
    """The entity column of `term_table`, from `inventory.py`."""

    term_in_lang_column: str
    """The term-in-lang column of `term_table`: the join to the term store."""

    page_props: tuple[tuple[str, str], ...]
    """The `page_props` names, in the order the capture writes them.

    The second member is how the value is computed: `claims`, `sitelinks`,
    `identifiers`, or `unconnected`.
    """


# Wikibase's own pair, used until `configure` reads the wiki's, and the fallback for
# a wiki whose `siteinfo` cannot be read and whose `.env` pins nothing.
DEFAULT_NAMESPACES = Namespaces(item=120, item_talk=121, property=122, property_talk=123)

_initial = namespaces_module.from_settings() or DEFAULT_NAMESPACES


ITEM = EntityKind(
    name="item",
    prefix="Q",
    namespace=_initial.item,
    talk_namespace=_initial.item_talk,
    content_model="wikibase-item",
    counter_type="wikibase-item",
    summary="/* wbeditentity-create-item:0| */",
    term_table="wbt_item_terms",
    term_entity_column="wbit_item_id",
    term_in_lang_column="wbit_term_in_lang_id",
    page_props=(
        ("wb-claims", "claims"),
        ("wb-sitelinks", "sitelinks"),
        ("wb-identifiers", "identifiers"),
        ("unexpectedUnconnectedPage", "unconnected"),
    ),
)

PROPERTY = EntityKind(
    name="property",
    prefix="P",
    namespace=_initial.property,
    talk_namespace=_initial.property_talk,
    content_model="wikibase-property",
    counter_type="wikibase-property",
    summary="/* wbeditentity-create-property:0| */",
    term_table="wbt_property_terms",
    term_entity_column="wbpt_property_id",
    term_in_lang_column="wbpt_term_in_lang_id",
    page_props=(
        ("wb-claims", "claims"),
        ("unexpectedUnconnectedPage", "unconnected"),
    ),
)

KINDS = {"item": ITEM, "property": PROPERTY}


def configure(namespaces: Namespaces) -> None:
    """Point both kinds at the namespaces the wiki serves them from.

    Called by `FastWbi`'s constructor: the kinds are the module singletons every
    other module holds, so rewriting them in place is what makes the one answer
    visible everywhere.
    """
    ITEM.namespace = namespaces.item
    ITEM.talk_namespace = namespaces.item_talk
    PROPERTY.namespace = namespaces.property
    PROPERTY.talk_namespace = namespaces.property_talk


# `recentchanges.rc_patrolled`: MediaWiki marks a save autopatrolled when the
# account holds the `autopatrol` right, and leaves it unpatrolled otherwise. The
# `!` marker of Special:RecentChanges is the unpatrolled value.
RC_PATROLLED_NONE = 0
RC_PATROLLED_AUTO = 2

# The term store levels, shared by both entity types. A label, a description and an
# alias of any entity meet in these tables, so every write is a get-or-create.
TEXT_TABLE = "wbt_text"
TEXT_COLUMN = "wbx_text"
TEXT_ID_COLUMN = "wbx_id"

TEXT_IN_LANG_TABLE = "wbt_text_in_lang"
TEXT_IN_LANG_LANGUAGE = "wbxl_language"
TEXT_IN_LANG_TEXT_ID = "wbxl_text_id"
TEXT_IN_LANG_ID_COLUMN = "wbxl_id"

TERM_IN_LANG_TABLE = "wbt_term_in_lang"
TERM_IN_LANG_TYPE = "wbtl_type_id"
TERM_IN_LANG_TEXT_IN_LANG_ID = "wbtl_text_in_lang_id"
TERM_IN_LANG_ID_COLUMN = "wbtl_id"

# `wbt_term_in_lang.wbtl_type_id`, the three types a term can have.
LABEL = 1
DESCRIPTION = 2
ALIAS = 3

# `wb_id_counters` and `wb_property_info`.
COUNTER_TABLE = "wb_id_counters"
PROPERTY_INFO_TABLE = "wb_property_info"

# The datavalue type the wiki stores for a claim whose property carries a datatype.
# `external-id` and `edtf` are strings; `url` would be too, but its claims write
# `externallinks`, and this writer refuses it by name.
DATATYPE_DATAVALUE = {
    "string": "string",
    "external-id": "string",
    "edtf": "string",
    "time": "time",
    "quantity": "quantity",
    "monolingualtext": "monolingualtext",
    "globe-coordinate": "globecoordinate",
    "wikibase-item": "wikibase-entityid",
    "wikibase-property": "wikibase-entityid",
}

# A claim of one of these datatypes writes a table beside the page: `url` writes
# `externallinks`, `commonsMedia` and `localMedia` write `imagelinks`, and
# `geo-shape` and `tabular-data` need a `Data:` page on the shared repository. No
# capture of those rows exists here, so the writer refuses them by name instead of
# writing a claim whose link rows are missing.
REFUSED_CLAIM_DATATYPES = frozenset(
    {"url", "commonsMedia", "localMedia", "geo-shape", "tabular-data"}
)

# A claim of one of these datatypes has no value model this writer reproduces. The
# API may accept the datatype on a wiki where the extension is loaded.
UNWRITABLE_CLAIM_DATATYPES = frozenset(
    {"math", "musical-notation", "wikibase-lexeme", "wikibase-form", "wikibase-sense", "entity-schema"}
)
