"""The row footprint: the same save through the API and through the writer.

Step 5 of the skill has two checks. This module is the second one: the two entities
are compared row by row after masking the surrogate ids, the timestamps and the
per-run token. The first check, the order of the table touches, is a binlog
comparison and is run against a capture of both paths; a test cannot read the log
without a decoder on the machine.

The formulas are proved without a second write: the stored blob's PHP-serialize
size and base-36 sha1 are recomputed from ``text.old_text`` and compared with the
numbers MediaWiki stored beside it. That check cannot pass by agreeing with
itself.

Two differences are deliberate and masked here, both documented in ``FastWbi``:
``wb_changes.change_info`` gains ``"bot":0`` in the post-send block, and
``recentchanges.rc_ip``/``rc_patrolled`` come from the request (the writer uses
the maintenance-script values).
"""

import json
import re
from collections import Counter
from uuid import uuid4

import pymysql
import pymysql.cursors
import pytest
from support import write
from wikibaseintegrator import datatypes
from wikibaseintegrator.models.qualifiers import Qualifiers
from wikibaseintegrator.models.references import Reference, References
from wikibaseintegrator.wbi_enums import WikibaseDatatype

from arw.db.errors import FastWbiError
from arw.db.php import serialize, sha1_base36
from arw.settings import settings

pytestmark = pytest.mark.integration

API_TOKEN = uuid4().hex[:8]
WRITER_TOKEN = uuid4().hex[:8]
PROPERTY_API_TOKEN = uuid4().hex[:8]
PROPERTY_WRITER_TOKEN = uuid4().hex[:8]

# Values that do not carry a token, so the two blobs hold the same claim hashes.
CLAIM_VALUE = "The same claim value"
QUALIFIER = "The same qualifier"
REFERENCE = "The same reference"


@pytest.fixture(scope="module")
def written(wbi, string_property, qualifier_property, url_property):
    """One entity through each path, with an identical claim and its own token."""
    qualifiers = Qualifiers()
    qualifiers.add(datatypes.String(prop_nr=qualifier_property, value=QUALIFIER))
    references = References()
    reference = Reference()
    reference.add(datatypes.String(prop_nr=qualifier_property, value=REFERENCE))
    references.add(reference)

    def build(token: str):
        item = wbi.item.new()
        item.labels.set("en", f"Footprint item {token}")
        item.labels.set("fr", f"Élément empreinte {token}")
        item.descriptions.set("en", f"A footprint item {token}")
        item.aliases.set("en", f"Footprint {token}")
        item.claims.add(
            datatypes.String(
                prop_nr=string_property,
                value=CLAIM_VALUE,
                qualifiers=qualifiers,
                references=references,
            )
        )
        item.claims.add(
            datatypes.URL(
                prop_nr=url_property, value="https://example.org/footprint"
            )
        )

        return item

    api = build(API_TOKEN)
    api_id = api.write().id
    writer_id = write(build(WRITER_TOKEN).get_json())

    return api_id, writer_id


@pytest.fixture(scope="module")
def connection():
    connection = pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        autocommit=True,
    )
    try:
        yield connection
    finally:
        connection.close()


DROP = {
    "page": {
        "page_id",
        "page_random",
        "page_touched",
        "page_links_updated",
        "page_latest",
        "page_len",
    },
    "revision": {
        "rev_id",
        "rev_page",
        "rev_comment_id",
        "rev_actor",
        "rev_timestamp",
        "rev_len",
        "rev_sha1",
    },
    "revision_comment_temp": {"revcomment_rev"},
    "revision_actor_temp": {"revactor_rev", "revactor_timestamp", "revactor_page"},
    "content": {"content_id", "content_size", "content_sha1"},
    "text": {"old_id"},
    "slots": {"slot_revision_id", "slot_content_id", "slot_origin"},
    "wb_changes": {"change_id", "change_time", "change_revision_id"},
    "logging": {"log_id", "log_timestamp", "log_page"},
    "log_search": {"ls_log_id"},
    "watchlist": {"wl_id"},
    "pagelinks": {"pl_from"},
    "page_props": set(),
    "recentchanges": {
        "rc_id",
        "rc_timestamp",
        "rc_cur_id",
        "rc_this_oldid",
        "rc_last_oldid",
        "rc_new_len",
        "rc_ip",
        "rc_patrolled",
    },
    "externallinks": {"el_id"},
    "terms": set(),
    "wb_property_info": set(),
}


def rows(connection, title: str, token: str, kind: str = "item") -> dict[str, Counter]:
    """Every row the save wrote, with the surrogate ids masked out."""
    term_table = "wbt_item_terms" if kind == "item" else "wbt_property_terms"
    number_column = "wbit_item_id" if kind == "item" else "wbpt_property_id"
    term_in_lang_column = (
        "wbit_term_in_lang_id" if kind == "item" else "wbpt_term_in_lang_id"
    )

    with connection.cursor(pymysql.cursors.DictCursor) as cursor:
        cursor.execute("SELECT page_id FROM page WHERE page_title = %s", (title,))
        page_id = cursor.fetchone()["page_id"]
        cursor.execute("SELECT rev_id FROM revision WHERE rev_page = %s", (page_id,))
        rev_id = cursor.fetchone()["rev_id"]

        def read(sql, params=()):
            cursor.execute(sql, params)
            return cursor.fetchall()

        found = {
            "page": read("SELECT * FROM page WHERE page_id = %s", (page_id,)),
            "revision": read("SELECT * FROM revision WHERE rev_id = %s", (rev_id,)),
            "revision_comment_temp": read(
                "SELECT * FROM revision_comment_temp WHERE revcomment_rev = %s",
                (rev_id,),
            ),
            "revision_actor_temp": read(
                "SELECT * FROM revision_actor_temp WHERE revactor_rev = %s", (rev_id,)
            ),
            "content": read(
                "SELECT c.* FROM content c JOIN slots s ON s.slot_content_id = c.content_id "
                "WHERE s.slot_revision_id = %s",
                (rev_id,),
            ),
            "text": read(
                "SELECT t.* FROM text t "
                "JOIN content c ON c.content_address = CONCAT('tt:', t.old_id) "
                "JOIN slots s ON s.slot_content_id = c.content_id "
                "WHERE s.slot_revision_id = %s",
                (rev_id,),
            ),
            "slots": read("SELECT * FROM slots WHERE slot_revision_id = %s", (rev_id,)),
            "wb_changes": read(
                "SELECT * FROM wb_changes WHERE change_object_id = %s", (title,)
            ),
            "logging": read("SELECT * FROM logging WHERE log_page = %s", (page_id,)),
            "log_search": read(
                "SELECT ls.* FROM log_search ls JOIN logging l ON l.log_id = ls.ls_log_id "
                "WHERE l.log_page = %s",
                (page_id,),
            ),
            "watchlist": read(
                "SELECT * FROM watchlist WHERE wl_title = %s", (title,)
            ),
            "pagelinks": read(
                "SELECT * FROM pagelinks WHERE pl_from = %s", (page_id,)
            ),
            "page_props": read(
                "SELECT * FROM page_props WHERE pp_page = %s", (page_id,)
            ),
            "recentchanges": read(
                "SELECT * FROM recentchanges WHERE rc_cur_id = %s", (page_id,)
            ),
            "externallinks": read(
                "SELECT * FROM externallinks WHERE el_from = %s", (page_id,)
            ),
            "terms": read(
                f"""
                SELECT term.wbtl_type_id, lang.wbxl_language, text.wbx_text
                  FROM {term_table} AS terms
                  JOIN wbt_term_in_lang AS term
                    ON term.wbtl_id = terms.{term_in_lang_column}
                  JOIN wbt_text_in_lang AS lang
                    ON lang.wbxl_id = term.wbtl_text_in_lang_id
                  JOIN wbt_text AS text ON text.wbx_id = lang.wbxl_text_id
                 WHERE terms.{number_column} = %s
                """,
                (int(title[1:]),),
            ),
        }
        if kind == "property":
            found["wb_property_info"] = read(
                "SELECT * FROM wb_property_info WHERE pi_property_id = %s",
                (int(title[1:]),),
            )

    normalized = {}
    for table, table_rows in found.items():
        dropped = DROP[table]
        normalized[table] = Counter(
            tuple(
                sorted(
                    (column, mask(value, token, title))
                    for column, value in row.items()
                    if column not in dropped
                )
            )
            for row in table_rows
        )

    return normalized


def mask(value, token: str, title: str) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    text = str(value).replace(token, "TOKEN").replace(title, "TITLE")
    text = re.sub(r"Q\d+", "QID", text)
    text = re.sub(
        r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}", "UUID", text
    )
    text = re.sub(r"(?<![0-9A-Za-z])\d{14}(?![0-9A-Za-z])", "TIMESTAMP", text)
    text = re.sub(r"i:\d+;", "i:ID;", text)
    text = re.sub(r"tt:\d+", "tt:ID", text)
    text = re.sub(r'"(page_id|rev_id|parent_id)":\d+', r'"\1":ID', text)
    text = re.sub(r"^(\d+)$", "ID", text)
    if text.startswith('{"compactDiff"'):
        # The post-send block adds "bot":0 and re-serializes the change info,
        # which escapes the comment's slashes a second time; the writer's
        # transaction row carries neither difference.
        text = text.replace("\\\\\\/", "\\/")
        text = text.replace(',"bot":0', "")

    return text


def test_the_two_paths_write_the_same_rows(wbi, written, connection):
    api_id, writer_id = written
    api_rows = rows(connection, api_id, API_TOKEN)
    writer_rows = rows(connection, writer_id, WRITER_TOKEN)

    assert set(api_rows) == set(writer_rows)
    for table in sorted(api_rows):
        assert api_rows[table] == writer_rows[table], (
            f"{table}: api {api_rows[table]} != writer {writer_rows[table]}"
        )


def test_the_stored_formulas_are_the_blob_formulas(wbi, written, connection):
    _, writer_id = written
    with connection.cursor(pymysql.cursors.DictCursor) as cursor:
        cursor.execute(
            "SELECT t.old_id, t.old_text, c.content_size, c.content_sha1, "
            "c.content_address, r.rev_id, r.rev_len, r.rev_sha1, p.page_len, p.page_latest "
            "FROM page p JOIN revision r ON r.rev_id = p.page_latest "
            "JOIN slots s ON s.slot_revision_id = r.rev_id "
            "JOIN content c ON c.content_id = s.slot_content_id "
            "JOIN text t ON c.content_address = CONCAT('tt:', t.old_id) "
            "WHERE p.page_title = %s",
            (writer_id,),
        )
        row = cursor.fetchone()

    blob = row["old_text"]
    if isinstance(blob, str):
        blob = blob.encode()
    parsed = json.loads(blob)

    def text_of(value) -> str:
        return value.decode() if isinstance(value, bytes) else value

    assert row["content_size"] == len(serialize(parsed))
    assert row["rev_len"] == row["content_size"]
    assert row["page_len"] == row["content_size"]
    assert text_of(row["content_sha1"]) == sha1_base36(blob)
    assert text_of(row["rev_sha1"]) == text_of(row["content_sha1"])
    assert text_of(row["content_address"]) == f"tt:{row['old_id']}"
    assert row["page_latest"] == row["rev_id"]


@pytest.fixture(scope="module")
def written_properties(wbi, string_property):
    """One property with a claim, written through each path."""

    def build(token: str):
        new_property = wbi.property.new()
        new_property.datatype = WikibaseDatatype.STRING
        new_property.labels.set("en", f"Footprint property {token}")
        new_property.labels.set("fr", f"Propriété empreinte {token}")
        new_property.descriptions.set("en", f"A footprint property {token}")
        new_property.aliases.set("en", f"Footprint property alias {token}")
        new_property.claims.add(
            datatypes.String(prop_nr=string_property, value=CLAIM_VALUE)
        )

        return new_property

    api = build(PROPERTY_API_TOKEN)
    api_id = api.write().id
    writer_id = write(build(PROPERTY_WRITER_TOKEN).get_json())

    return api_id, writer_id


def test_the_two_paths_write_the_same_property_rows(wbi, written_properties, connection):
    api_id, writer_id = written_properties
    api_rows = rows(connection, api_id, PROPERTY_API_TOKEN, kind="property")
    writer_rows = rows(connection, writer_id, PROPERTY_WRITER_TOKEN, kind="property")

    assert set(api_rows) == set(writer_rows)
    for table in sorted(api_rows):
        assert api_rows[table] == writer_rows[table], (
            f"{table}: api {api_rows[table]} != writer {writer_rows[table]}"
        )


def test_a_refused_entity_rolls_back_the_whole_call(wbi, connection, string_property):
    """One refused entity means no entity of that call is written, id and all."""
    token = uuid4().hex[:8]
    first = wbi.item.new()
    first.labels.set("en", f"Rollback first {token}")
    first.descriptions.set("en", f"A rollback first {token}")
    second = wbi.item.new()
    second.labels.set("en", f"Rollback second {token}")
    second.descriptions.set("en", f"A rollback second {token}")
    second.claims.add(
        datatypes.String(prop_nr="P99999", value=f"A value {token}")
    )

    def counters():
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM page WHERE page_namespace = 120")
            pages = cursor.fetchone()[0]
            cursor.execute(
                "SELECT id_value FROM wb_id_counters WHERE id_type = 'wikibase-item'"
            )
            number = cursor.fetchone()[0]

        return pages, number

    before = counters()
    with pytest.raises(FastWbiError) as refusal:
        write([first.get_json(), second.get_json()])

    assert refusal.value.info == "Property [[Property:P99999|P99999]] not found"
    assert counters() == before
