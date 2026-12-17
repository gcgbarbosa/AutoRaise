#!/usr/bin/env python3
"""Compare the API capture and the writer capture of the same entity.

This is step 5 of the method, made repeatable. `parity.sh` captures one API save and
one writer save of the same fixture, and this script does the two checks:

* the operation sequence: the ordered list of `(op, table)` pairs, which proves that
  both paths touched the same tables in the same order;
* the row footprint: per `(op, table)`, the multiset of rows, which proves that the
  values agree.

The two saves carry different entity ids and different run tokens, and every table
assigns its own auto-increment ids, which collide across tables in one window. So the
comparison masks a surrogate with a label that says what it is, in the column that
holds it: `page.page_id` becomes `<page>`, `wbxl_text_id` becomes `<text …>`, and a
term id becomes `<term_in_lang …>` of the type and text it points at. Numeric ids are
never compared by value; the column's own map decides.

Two values are masked by name, because the writer states them as a divergence:
`recentchanges.rc_ip` and `rc_patrolled` come from the request, and the writer has no
request. Everything else is compared. It also recomputes, from each capture's own
stored blob, the size and the base-36 sha1 the save reported, so a formula that is
wrong cannot pass by agreeing with itself.

Exit status is 0 when the captures agree.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "src"))

from arw.db import datavalues
from arw.db.serialization import base36_sha1, php_serialize

UUID = re.compile(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}")
SHA1 = re.compile(r"\b[0-9a-f]{40}\b")
TIMESTAMP = re.compile(r"^\d{14}$")

# (table, column) -> which map labels the value.
SURROGATES = {
    ("page", "page_id"): "page",
    ("page", "page_latest"): "rev",
    ("revision", "rev_id"): "rev",
    ("revision", "rev_page"): "page",
    ("revision", "rev_comment_id"): "comment",
    ("text", "old_id"): "text",
    ("content", "content_id"): "content",
    ("slots", "slot_revision_id"): "rev",
    ("slots", "slot_content_id"): "content",
    ("slots", "slot_origin"): "rev",
    ("logging", "log_id"): "log",
    ("logging", "log_page"): "page",
    ("log_search", "ls_log_id"): "log",
    ("watchlist", "wl_id"): "watch",
    ("linktarget", "lt_id"): "linktarget",
    ("pagelinks", "pl_from"): "page",
    ("pagelinks", "pl_target_id"): "linktarget",
    ("page_props", "pp_page"): "page",
    ("wb_id_counters", "id_value"): "counter",
    ("wb_property_info", "pi_property_id"): "property",
    ("recentchanges", "rc_id"): "recentchanges",
    ("recentchanges", "rc_cur_id"): "page",
    ("recentchanges", "rc_this_oldid"): "rev",
    ("wbt_text", "wbx_id"): "text",
    ("wbt_text_in_lang", "wbxl_id"): "text_in_lang",
    ("wbt_text_in_lang", "wbxl_text_id"): "text",
    ("wbt_term_in_lang", "wbtl_id"): "term_in_lang",
    ("wbt_term_in_lang", "wbtl_text_in_lang_id"): "text_in_lang",
    ("wbt_item_terms", "wbit_id"): "entity_term",
    ("wbt_item_terms", "wbit_item_id"): "entity",
    ("wbt_item_terms", "wbit_term_in_lang_id"): "term_in_lang",
    ("wbt_property_terms", "wbpt_id"): "entity_term",
    ("wbt_property_terms", "wbpt_property_id"): "entity",
    ("wbt_property_terms", "wbpt_term_in_lang_id"): "term_in_lang",
}

# Values that change with the run: a blob hash covers the entity id, a title is the
# id, and a timestamp is the clock.
MASKED = {
    "rev_sha1",
    "content_sha1",
    "content_address",
    "log_title",
    "log_params",
    "ls_value",
    "page_title",
    "page_touched",
    "page_links_updated",
    "page_random",
    "rev_timestamp",
    "log_timestamp",
    "rc_timestamp",
    "rc_title",
    "rc_ip",
    "rc_patrolled",
    "wl_title",
}


def load(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as file:
        events = json.load(file)

    return events


def rows_of(events: list[dict]) -> list[tuple[str, str, dict]]:
    """One (op, table, columns) tuple per row, in window order."""
    rows = []
    for event in events:
        for key in ("values", "after", "before"):
            if key in event:
                rows.append((event["op"], event["table"], event[key]))
                break

    return rows


def value_of(events: list[dict], table: str, column: str, op: str = "INSERT"):
    for event_op, event_table, columns in rows_of(events):
        if event_op == op and event_table == table and column in columns:
            return columns[column]

    raise SystemExit(f"the capture holds no {op} row of {table}.{column}")


def build_maps(events: list[dict], entity: str, token: str) -> dict:
    """Label every surrogate id of one capture by what it refers to."""

    def clean(value) -> str:
        text = str(value)
        text = text.replace(entity, "<entity>").replace(token, "<token>")

        return UUID.sub("<uuid>", text)

    maps: dict[str, dict] = {name: {} for name in set(SURROGATES.values())}

    for op, table, columns in rows_of(events):
        if op != "INSERT":
            continue

        if table == "page":
            maps["page"][columns["page_id"]] = "<page>"
            maps["entity"][columns["page_id"]] = "<entity>"
        elif table == "revision":
            maps["rev"][columns["rev_id"]] = "<rev>"
        elif table == "text":
            maps["text"][columns["old_id"]] = "<text>"
        elif table == "content":
            maps["content"][columns["content_id"]] = "<content>"
        elif table == "logging":
            maps["log"][columns["log_id"]] = "<log>"
        elif table == "comment":
            maps["comment"][columns["comment_id"]] = (
                f"<comment {clean(columns['comment_text'])}>"
            )
        elif table == "watchlist":
            maps["watch"][columns["wl_id"]] = f"<watch {len(maps['watch']) + 1}>"
        elif table == "linktarget":
            maps["linktarget"][columns["lt_id"]] = (
                f"<linktarget {columns['lt_namespace']} {clean(columns['lt_title'])}>"
            )
        elif table == "wb_id_counters":
            maps["counter"][columns["id_value"]] = "<counter>"
        elif table == "wb_property_info":
            maps["property"][columns["pi_property_id"]] = "<property>"
        elif table == "recentchanges":
            maps["recentchanges"][columns["rc_id"]] = "<recentchanges>"
        elif table == "wbt_text":
            maps["text"][columns["wbx_id"]] = f"<text {clean(columns['wbx_text'])}>"
        elif table == "wbt_text_in_lang":
            text = maps["text"].get(columns["wbxl_text_id"], "<text?>")
            maps["text_in_lang"][columns["wbxl_id"]] = (
                f"<text_in_lang {columns['wbxl_language']} {text}>"
            )
        elif table == "wbt_term_in_lang":
            text = maps["text_in_lang"].get(columns["wbtl_text_in_lang_id"], "<text_in_lang?>")
            maps["term_in_lang"][columns["wbtl_id"]] = (
                f"<term_in_lang {columns['wbtl_type_id']} {text}>"
            )
        elif table in ("wbt_item_terms", "wbt_property_terms"):
            id_column = "wbit_id" if table == "wbt_item_terms" else "wbpt_id"
            entity_column = "wbit_item_id" if table == "wbt_item_terms" else "wbpt_property_id"
            maps["entity_term"][columns[id_column]] = (
                f"<entity_term {len(maps['entity_term']) + 1}>"
            )
            maps["entity"][columns[entity_column]] = "<entity>"

    def clean_label(value) -> str:
        text = value.decode() if isinstance(value, bytes) else str(value)
        text = text.replace(entity, "<entity>").replace(token, "<token>")

        return UUID.sub("<uuid>", text)

    targets = {
        columns["pl_target_id"]
        for op, table, columns in rows_of(events)
        if table == "pagelinks"
    }
    maps["linktarget"].update(
        lookup(
            sorted(targets - set(maps["linktarget"])),
            "SELECT lt_id, lt_namespace, lt_title FROM `linktarget` WHERE lt_id",
            lambda namespace, title: f"<linktarget {namespace} {clean_label(title)}>",
        )
    )

    comments = {
        columns["rev_comment_id"]
        for op, table, columns in rows_of(events)
        if table == "revision"
    }
    maps["comment"].update(
        lookup(
            sorted(comments - set(maps["comment"])),
            "SELECT comment_id, comment_text FROM `comment` WHERE comment_id",
            lambda text: f"<comment {clean_label(text)}>",
        )
    )

    return maps


def lookup(ids: list[int], sql: str, label) -> dict:
    """Resolve ids that the window does not insert, from the wiki itself.

    A get-or-create row is in the first capture only. The second capture names the
    same target or comment without writing it, so the window cannot label it; the
    table can. A wrong id then labels differently and the row difference shows.
    """
    if not ids:
        return {}

    import pymysql

    from arw.settings import settings

    connection = pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        charset="utf8mb4",
    )
    try:
        with connection.cursor() as cursor:
            placeholders = ", ".join(["%s"] * len(ids))
            cursor.execute(f"{sql} IN ({placeholders})", tuple(ids))
            return {int(row[0]): label(*row[1:]) for row in cursor.fetchall()}
    finally:
        connection.close()


def normalise_column(table: str, column: str, value, maps: dict, token: str, entity: str):
    if (table, column) in SURROGATES:
        label = maps[SURROGATES[(table, column)]].get(value)

        return label if label is not None else f"<unknown {SURROGATES[(table, column)]}>"

    if column in MASKED:
        return "<masked>"

    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value

    text = value.replace(entity, "<entity>").replace(token, "<token>")
    text = UUID.sub("<uuid>", text)
    if TIMESTAMP.match(text):
        return "<time>"

    # A snak hash covers the run token, so the token is not the only difference.
    # `verify_claims` recomputes each hash from the datavalue beside it.
    return SHA1.sub("<hash>", text) if column == "old_text" else text


def canonical(row: tuple[str, str, dict], maps: dict, token: str, entity: str) -> str:
    op, table, columns = row
    payload = {
        column: normalise_column(table, column, value, maps, token, entity)
        for column, value in columns.items()
    }

    return json.dumps({"op": op, "table": table, "values": payload}, sort_keys=True, ensure_ascii=False)


def verify_claims(blob: str, entity: str) -> bool:
    """Recompute every snak hash, reference hash and statement id of the blob.

    The blob holds the three computed values of each claim, so the capture proves
    the formulas without a second write. The token of a run is inside a snak hash,
    which is why the row comparison masks hashes and this check does not.
    """
    claims = json.loads(blob).get("claims") or {}
    ok = True
    for property_id, statements in claims.items():
        for statement in statements:
            expected = datavalues.snak_hash(property_id, statement["mainsnak"]["datavalue"])
            if expected != statement["mainsnak"]["hash"]:
                print(f"  snak hash of {property_id} DIFFERS: {expected} != {statement['mainsnak']['hash']}")
                ok = False

            if not re.fullmatch(rf"{re.escape(entity)}\$[0-9A-F-]{{36}}", statement["id"]):
                print(f"  statement id {statement['id']!r} is not <entity>$<uuid>")
                ok = False

            for reference in statement.get("references", []):
                hashes = [
                    snak["hash"]
                    for group in reference["snaks"].values()
                    for snak in group
                ]
                if datavalues.reference_hash(hashes) != reference["hash"]:
                    print("  reference hash DIFFERS")
                    ok = False

    return ok


def verify_blob(events: list[dict], side: str) -> bool:
    """Recompute the size and the sha1 of the captured blob, and compare them."""
    blob = value_of(events, "text", "old_text")
    entity = str(value_of(events, "page", "page_title"))
    content = next(columns for op, table, columns in rows_of(events) if table == "content")
    revision = next(columns for op, table, columns in rows_of(events) if table == "revision")
    size = len(php_serialize(json.loads(blob)).encode())
    sha1 = base36_sha1(blob)
    ok = (
        size == content["content_size"]
        and sha1 == content["content_sha1"]
        and sha1 == revision["rev_sha1"]
        and content["content_address"] == f"tt:{value_of(events, 'text', 'old_id')}"
        and revision["rev_len"] == size
    )
    print(
        f"{side}: blob {len(blob)} bytes, serialize {size} "
        f"(content_size {content['content_size']}), sha1 {sha1} "
        f"({'agrees' if ok else 'DIFFERS'})"
    )

    return ok and verify_claims(blob, entity)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("api", help="the capture of the API save")
    parser.add_argument("writer", help="the capture of the writer save")
    parser.add_argument("--api-token", required=True)
    parser.add_argument("--writer-token", required=True)
    arguments = parser.parse_args()

    api = load(arguments.api)
    writer = load(arguments.writer)

    entity_api = str(value_of(api, "page", "page_title"))
    entity_writer = str(value_of(writer, "page", "page_title"))
    print(f"entities: {entity_api} (api), {entity_writer} (writer); "
          f"{len(api)} and {len(writer)} events")

    ok = verify_blob(api, "api") and verify_blob(writer, "writer")

    sequence_api = [f"{op} {table}" for op, table, _ in rows_of(api)]
    sequence_writer = [f"{op} {table}" for op, table, _ in rows_of(writer)]
    if sequence_api == sequence_writer:
        print(f"sequence: equal ({len(sequence_api)} events)")
    else:
        ok = False
        print("sequence: DIFFERS")
        for index, (left, right) in enumerate(zip(sequence_api, sequence_writer)):
            if left != right:
                print(f"  first difference at {index}: api {left!r}, writer {right!r}")
                break
        if len(sequence_api) != len(sequence_writer):
            print(f"  lengths: api {len(sequence_api)}, writer {len(sequence_writer)}")

    maps_api = build_maps(api, entity_api, arguments.api_token)
    maps_writer = build_maps(writer, entity_writer, arguments.writer_token)

    groups: dict[tuple[str, str], tuple[Counter, Counter]] = {}
    for side, events, maps, token, entity in (
        ("api", api, maps_api, arguments.api_token, entity_api),
        ("writer", writer, maps_writer, arguments.writer_token, entity_writer),
    ):
        for row in rows_of(events):
            key = (row[0], row[1])
            groups.setdefault(key, (Counter(), Counter()))
            groups[key][0 if side == "api" else 1][canonical(row, maps, token, entity)] += 1

    differences = 0
    for (op, table), (left, right) in sorted(groups.items()):
        if left == right:
            continue
        differences += 1
        ok = False
        print(f"\n{op} {table}: api {sum(left.values())} row(s), "
              f"writer {sum(right.values())} row(s)")
        for row in left - right:
            print(f"- api:    {row}")
        for row in right - left:
            print(f"+ writer: {row}")

    if differences:
        print(f"\n{differences} (op, table) group(s) differ")
    else:
        print("rows: equal")

    print("\nparity: " + ("proved" if ok else "NOT proved"))

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
