"""Write new Wikibase entities as SQL rows, in one transaction per call.

This is the fast path of ``references/worked-example.md`` in the skill: the same
tables, the same order, the same values as ``wbeditentity``, without PHP, hooks,
the job queue or a round trip per entity. The API stays the specification — the
tables are what moves between Wikibase versions. Every constant and formula here
was checked against a binlog capture of this instance (MediaWiki 1.36.3,
Wikibase 1.36.3-wmde.4), and ``test/sql`` proves the write again on every run.

What the writer does not reproduce, and why:

- the post-send block: the two or three ``job`` rows, the ``user`` edit count,
  ``site_stats`` and the ``querycache_info`` invalidation. The job rows carry the
  request id and are deduplicated by ``job_sha1``, so no writer without a request
  can queue them faithfully. The capture of this instance also shows a
  ``wb_changes`` update that only adds ``"bot":0``; the writer keeps the row the
  transaction inserted, without that key.
- ``rc_ip`` and ``rc_patrolled``: they come from the request. The writer uses the
  values of a maintenance script, ``127.0.0.1`` and ``0``.
- hooks, ``wb_changes`` dispatch, parser-cache invalidation and every extension
  that would have listened to the save.
- edits. This writer creates entities; a claim is written with its entity.
- the datatype whitelist of the instance: the API refuses a datatype the
  extensions do not offer, and that list lives in ``LocalSettings.php``. The
  writer writes the datatype it is given, and the API serves it back.

The transaction boundary is the whole call: one refused entity means no entity of
that call is written and no entity number of it is taken.
"""

from __future__ import annotations

import random
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime

import asyncmy
from loguru import logger

from arw.db import claims as claims_module
from arw.db.claims import (
    build_blob,
    datavalue_type,
    entity_json,
    normalize_claims,
    term_rows,
    validate_entity,
)
from arw.db.constants import (
    BY_NAME,
    CLAIM_DATATYPES_WITH_SIDE_ROWS,
    ENTITY_TYPE_BY_PREFIX,
    ITEM,
    PROPERTY,
    EntityType,
)
from arw.db.errors import FastWbiError
from arw.db.external_links import index_60, make_indexes
from arw.db.php import json_compact, serialize, sha1_base36
from arw.settings import settings

# A few hundred rows per statement: a bounded packet, one round trip.
CHUNK = 300

# The two comment rows of a create, keyed by the type that writes them.
CREATE_COMMENTS = {kind: spec.summary for kind, spec in BY_NAME.items()}


@dataclass
class Pending:
    """One entity of a call, between validation and the last row."""

    spec: EntityType
    entity: dict
    claims: dict = field(default_factory=dict)
    number: int = 0
    entity_id: str = ""
    page_id: int = 0
    rev_id: int = 0
    text_id: int = 0
    content_id: int = 0
    log_id: int = 0
    comment_id: int = 0
    blob_json: str = ""
    size: int = 0
    sha1: str = ""
    terms: list = field(default_factory=list)


class FastWbi:
    """The SQL write path: ``await FastWbi().write(entity)``.

    ``entity`` is the JSON of an unsaved entity (``entity.get_json()``), or a
    list of them. One call is one transaction. A dict returns the new id; a list
    returns the ids in input order.
    """

    def __init__(self, *, chunk: int = CHUNK) -> None:
        self.chunk = chunk
        self.increment = 1

    async def write(self, data):
        if isinstance(data, dict):
            return (await self.write_many([data]))[0]

        return await self.write_many(list(data))

    async def write_many(self, entities: list[dict]) -> list[str]:
        if not entities:
            return []

        pending = []
        for entity in entities:
            kind, _ = validate_entity(entity)
            # Structural validation and the hashes run before the connection:
            # an input that carries an id or a hash is refused for free.
            claims_module.normalize_claims(
                entity.get("claims", {}), "Q0"
            )
            pending.append(Pending(spec=BY_NAME[kind], entity=entity))

        connection = await asyncmy.connect(
            host=settings.db_host,
            port=settings.db_port,
            user=settings.db_user,
            password=settings.db_password,
            db=settings.db_name,
            autocommit=False,
            charset="utf8mb4",
        )
        try:
            async with connection.cursor() as cursor:
                await self._write(cursor, pending)
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
        finally:
            await connection.ensure_closed()

        ids = [item.entity_id for item in pending]
        logger.debug("wrote {} entities: {}", len(ids), ids)

        return ids

    # -- the transaction ---------------------------------------------------

    async def _write(self, cursor, pending: list[Pending]) -> None:
        await self._read_increment(cursor)
        now = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        actor_id, user_id, user_name = await self._actor(cursor)
        model_ids = await self._models(cursor, pending)
        role_id = await self._slot_role(cursor)
        comments = await self._comments(cursor)
        datatypes = await self._guard_claims(cursor, pending)
        await self._guard_terms(cursor, pending)
        await self._allocate(cursor, pending)

        for item in pending:
            item.comment_id = comments[item.spec.summary]
            item.claims = normalize_claims(
                item.entity.get("claims", {}), item.entity_id
            )
            blob = build_blob(
                item.spec.name, item.entity, item.entity_id, item.claims
            )
            item.blob_json = entity_json(blob)
            item.size = len(serialize(blob))
            item.sha1 = sha1_base36(item.blob_json.encode())
            item.terms = term_rows(item.entity)
            self._shape(item)

        await self._pages(cursor, pending, now)
        await self._revisions(cursor, pending, now, comments, actor_id)
        await self._texts(cursor, pending)
        await self._contents(cursor, pending, model_ids)
        await self._slots(cursor, pending, role_id)
        await self._page_identity(cursor, pending)
        await self._changes(cursor, pending, now, user_id, user_name)
        await self._logging(cursor, pending, now, actor_id)
        await self._watchlist(cursor, pending, user_id)
        await self._pagelinks(cursor, pending)
        await self._externallinks(cursor, pending, datatypes)
        await self._page_props(cursor, pending, datatypes)
        await self._page_links_updated(cursor, pending, now)
        await self._property_info(cursor, pending)
        await self._terms(cursor, pending)
        await self._recentchanges(cursor, pending, now, actor_id, user_id)
        self._log_rows(pending)

    async def _read_increment(self, cursor) -> None:
        await cursor.execute("SELECT @@auto_increment_increment")
        row = await cursor.fetchone()
        self.increment = int(row[0]) if row else 1
        if self.increment != 1:
            logger.warning(
                "auto_increment_increment is {}: INSERTs run one row per statement",
                self.increment,
            )

    async def _actor(self, cursor) -> tuple[int, int, str]:
        """The actor and the user of the save, resolved the way MediaWiki does.

        MediaWiki capitalizes the first letter of a user name, so a configuration
        value of ``admin`` is ``Admin`` in ``user`` and ``actor``.
        """
        name = settings.wikibase_username
        name = name[:1].upper() + name[1:]
        await cursor.execute(
            "SELECT user_id, user_name FROM user WHERE user_name = %s", (name,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise FastWbiError(
                f"the wiki has no user {name!r}: the save needs an account that owns the row"
            )
        user_id = int(row[0])
        user_name = _text(row[1])

        await cursor.execute(
            "SELECT actor_id FROM actor WHERE actor_name = %s", (name,)
        )
        row = await cursor.fetchone()
        if row is None:
            await cursor.execute(
                "INSERT INTO actor (actor_user, actor_name) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE actor_id = LAST_INSERT_ID(actor_id)",
                (user_id, name),
            )
            actor_id = int(cursor.lastrowid)
            if not actor_id:
                await cursor.execute(
                    "SELECT actor_id FROM actor WHERE actor_name = %s", (name,)
                )
                actor_id = int((await cursor.fetchone())[0])
        else:
            actor_id = int(row[0])

        return actor_id, user_id, user_name

    async def _models(self, cursor, pending: list[Pending]) -> dict[str, int]:
        models = {}
        for name in sorted({item.spec.content_model for item in pending}):
            models[name] = await self._dimension(
                cursor, "content_models", "model_name", "model_id", name
            )

        return models

    async def _slot_role(self, cursor) -> int:
        return await self._dimension(cursor, "slot_roles", "role_name", "role_id", "main")

    async def _dimension(
        self, cursor, table: str, name_column: str, id_column: str, name: str
    ) -> int:
        await cursor.execute(
            f"INSERT INTO {table} ({name_column}) VALUES (%s) "
            f"ON DUPLICATE KEY UPDATE {id_column} = LAST_INSERT_ID({id_column})",
            (name,),
        )
        identifier = int(cursor.lastrowid or 0)
        if not identifier:
            await cursor.execute(
                f"SELECT {id_column} FROM {table} WHERE {name_column} = %s", (name,)
            )
            identifier = int((await cursor.fetchone())[0])

        return identifier

    async def _comments(self, cursor) -> dict[str, int]:
        comments = {}
        for summary in CREATE_COMMENTS.values():
            identifier = await self._comment(cursor, summary)
            comments[summary] = identifier

        return comments

    async def _comment(self, cursor, text: str) -> int:
        digest = _comment_hash(text)
        await cursor.execute(
            "SELECT comment_id FROM comment WHERE comment_hash = %s "
            "AND comment_text = %s LIMIT 1",
            (digest, text),
        )
        row = await cursor.fetchone()
        if row is not None:
            return int(row[0])

        await cursor.execute(
            "INSERT INTO comment (comment_hash, comment_text, comment_data) "
            "VALUES (%s, %s, NULL)",
            (digest, text),
        )

        return int(cursor.lastrowid)

    # -- guards ------------------------------------------------------------

    async def _guard_claims(self, cursor, pending: list[Pending]) -> dict[int, str]:
        """Resolve every claimed property, and refuse what the API refuses."""
        properties: set[str] = set()
        entity_values: dict[str, set[str]] = {"Q": set(), "P": set()}
        for item in pending:
            for statement in _statements(item.entity):
                for snak in _snaks(statement):
                    properties.add(snak["property"])
                    value = snak["datavalue"]["value"]
                    if snak["datavalue"]["type"] == "wikibase-entityid":
                        entity_values[value["id"][0]].add(value["id"])

        datatypes = await self._property_datatypes(cursor, properties)
        for property_id in properties:
            datatype = datatypes.get(int(property_id[1:]))
            if datatype is None:
                raise FastWbiError(
                    f"Property [[Property:{property_id}|{property_id}]] not found",
                    code="modification-failed",
                    info=f"Property [[Property:{property_id}|{property_id}]] not found",
                )
            if datatype in CLAIM_DATATYPES_WITH_SIDE_ROWS:
                raise FastWbiError(
                    f"the writer does not write a {datatype} claim: its rows beside "
                    "the page (imagelinks or a Data: page) have no capture"
                )

        await self._guard_entities(cursor, entity_values)
        self._check_types(pending, datatypes)

        return datatypes

    async def _property_datatypes(
        self, cursor, properties: set[str]
    ) -> dict[int, str]:
        if not properties:
            return {}
        numbers = [int(property_id[1:]) for property_id in properties]
        resolved = {}
        for chunk in _chunks(numbers, self.chunk):
            placeholders = ", ".join(["%s"] * len(chunk))
            await cursor.execute(
                "SELECT pi_property_id, pi_type FROM wb_property_info "
                f"WHERE pi_property_id IN ({placeholders})",
                chunk,
            )
            resolved.update(
                {int(row[0]): _text(row[1]) for row in await cursor.fetchall()}
            )

        return resolved

    async def _guard_entities(
        self, cursor, entity_values: dict[str, set[str]]
    ) -> None:
        for prefix, identifiers in entity_values.items():
            if not identifiers:
                continue
            namespace = 120 if prefix == "Q" else 122
            found: set[str] = set()
            for chunk in _chunks(sorted(identifiers), self.chunk):
                placeholders = ", ".join(["%s"] * len(chunk))
                await cursor.execute(
                    f"SELECT page_title FROM page WHERE page_namespace = %s "
                    f"AND page_title IN ({placeholders})",
                    (namespace, *chunk),
                )
                found.update(_text(row[0]) for row in await cursor.fetchall())
            for identifier in sorted(identifiers - found):
                kind = ENTITY_TYPE_BY_PREFIX[prefix]
                raise FastWbiError(
                    f"[[{kind.capitalize()}:{identifier}|{identifier}]] not found",
                    code="modification-failed",
                    info=f"[[{kind.capitalize()}:{identifier}|{identifier}]] not found",
                )

    def _check_types(self, pending: list[Pending], datatypes: dict[int, str]) -> None:
        for item in pending:
            for statement in _statements(item.entity):
                for snak in _snaks(statement):
                    datatype = datatypes[int(snak["property"][1:])]
                    expected = datavalue_type(datatype)
                    actual = snak["datavalue"]["type"]
                    if actual != expected:
                        raise FastWbiError(
                            f"Bad value type {actual}, expected {expected}",
                            code="modification-failed",
                            info=f"Bad value type {actual}, expected {expected}",
                        )
                    if actual == "wikibase-entityid":
                        value = snak["datavalue"]["value"]
                        expected_type = (
                            ITEM if datatype == "wikibase-item" else PROPERTY
                        )
                        if value.get("entity-type") != expected_type:
                            raise FastWbiError(
                                f"Bad value type {value.get('entity-type')}, expected {expected_type}"
                            )

    async def _guard_terms(self, cursor, pending: list[Pending]) -> None:
        """The term checks of the API, before the first INSERT.

        An item clashes on a label and description pair; a property clashes on
        the label alone, because a property is referenced by its label. Both
        clash when a language's label equals its description. A label without a
        description is not checked for an item.

        One query per language for the whole call: the candidates of that
        language go in one ``IN`` list, and the pairs are matched in Python.
        """
        for item in pending:
            entity = item.entity
            for language, label in entity.get("labels", {}).items():
                description = entity.get("descriptions", {}).get(language)
                if description and label["value"] == description["value"]:
                    info = (
                        f"Label and description for language code {language} "
                        "can not have the same value."
                    )
                    raise FastWbiError(
                        info,
                        code="modification-failed",
                        info=info,
                        messages=[
                            {
                                "name": "wikibase-validator-label-equals-description",
                                "parameters": [language],
                            }
                        ],
                    )

        for kind in (ITEM, PROPERTY):
            await self._guard_term_group(cursor, kind, pending)

    async def _guard_term_group(
        self, cursor, kind: str, pending: list[Pending]
    ) -> None:
        groups: dict[str, list[tuple[Pending, str, str | None]]] = {}
        for item in pending:
            if item.spec.name != kind:
                continue
            for language, label in item.entity.get("labels", {}).items():
                description = item.entity.get("descriptions", {}).get(language)
                value = description["value"] if description else None
                if kind == ITEM and value is None:
                    continue
                groups.setdefault(language, []).append(
                    (item, label["value"], value)
                )

        seen: set[tuple] = set()
        for language, candidates in groups.items():
            existing = await self._label_conflicts(
                cursor, kind, language, {candidate[1] for candidate in candidates}
            )
            for item, label, description in candidates:
                if kind == ITEM:
                    holder = existing.get((label, description))
                    key = (language, label, description)
                else:
                    holder = existing.get(label)
                    key = (language, label)

                if holder:
                    raise _term_conflict(kind, holder, language, key)
                if key in seen:
                    raise _term_conflict(
                        kind, "the entity earlier in this call", language, key
                    )
                seen.add(key)

    async def _label_conflicts(
        self, cursor, kind: str, language: str, labels: set[str]
    ) -> dict[tuple | str, str]:
        """The rows that already hold a label of this language, by their terms."""
        if kind == ITEM:
            sql = """
                SELECT terms.wbit_item_id, label_text.wbx_text,
                       description_text.wbx_text
                  FROM wbt_item_terms AS terms
                  JOIN wbt_term_in_lang AS label_term
                    ON label_term.wbtl_id = terms.wbit_term_in_lang_id
                  JOIN wbt_text_in_lang AS label_lang
                    ON label_lang.wbxl_id = label_term.wbtl_text_in_lang_id
                  JOIN wbt_text AS label_text
                    ON label_text.wbx_id = label_lang.wbxl_text_id
                  JOIN wbt_item_terms AS description_terms
                    ON description_terms.wbit_item_id = terms.wbit_item_id
                  JOIN wbt_term_in_lang AS description_term
                    ON description_term.wbtl_id = description_terms.wbit_term_in_lang_id
                  JOIN wbt_text_in_lang AS description_lang
                    ON description_lang.wbxl_id = description_term.wbtl_text_in_lang_id
                  JOIN wbt_text AS description_text
                    ON description_text.wbx_id = description_lang.wbxl_text_id
                 WHERE label_term.wbtl_type_id = 1
                   AND label_lang.wbxl_language = %s
                   AND label_text.wbx_text IN ({placeholders})
                   AND description_term.wbtl_type_id = 2
                   AND description_lang.wbxl_language = %s
            """
            conflicts = {}
            for chunk in _chunks(list(labels), self.chunk):
                placeholders = ", ".join(["%s"] * len(chunk))
                await cursor.execute(
                    sql.format(placeholders=placeholders),
                    (language, *chunk, language),
                )
                conflicts.update(
                    {
                        (_text(label), _text(description)): f"Q{int(number)}"
                        for number, label, description in await cursor.fetchall()
                    }
                )

            return conflicts

        sql = """
            SELECT terms.wbpt_property_id, label_text.wbx_text
              FROM wbt_property_terms AS terms
              JOIN wbt_term_in_lang AS label_term
                ON label_term.wbtl_id = terms.wbpt_term_in_lang_id
              JOIN wbt_text_in_lang AS label_lang
                ON label_lang.wbxl_id = label_term.wbtl_text_in_lang_id
              JOIN wbt_text AS label_text
                ON label_text.wbx_id = label_lang.wbxl_text_id
             WHERE label_term.wbtl_type_id = 1
               AND label_lang.wbxl_language = %s
               AND label_text.wbx_text IN ({placeholders})
        """
        conflicts = {}
        for chunk in _chunks(list(labels), self.chunk):
            placeholders = ", ".join(["%s"] * len(chunk))
            await cursor.execute(
                sql.format(placeholders=placeholders), (language, *chunk)
            )
            conflicts.update(
                {_text(label): f"P{int(number)}" for number, label in await cursor.fetchall()}
            )

        return conflicts

    async def _allocate(self, cursor, pending: list[Pending]) -> None:
        for kind in (ITEM, PROPERTY):
            group = [item for item in pending if item.spec.name == kind]
            if not group:
                continue
            await cursor.execute(
                "INSERT INTO wb_id_counters (id_type, id_value) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE id_value = LAST_INSERT_ID(id_value + %s)",
                (group[0].spec.id_type, len(group), len(group)),
            )
            highest = int(cursor.lastrowid or 0)
            if not highest:
                await cursor.execute(
                    "SELECT id_value FROM wb_id_counters WHERE id_type = %s",
                    (group[0].spec.id_type,),
                )
                highest = int((await cursor.fetchone())[0])
            first = highest - len(group) + 1
            for offset, item in enumerate(group):
                item.number = first + offset
                item.entity_id = f"{item.spec.id_prefix}{item.number}"

    # -- rows --------------------------------------------------------------

    def _shape(self, item: Pending) -> None:
        if item.size == 0:
            raise FastWbiError("an entity blob must not be empty")

    async def _pages(self, cursor, pending: list[Pending], now: str) -> None:
        rows = [
            (
                item.spec.namespace,
                item.entity_id,
                "",
                0,
                1,
                random.random(),
                now,
                None,
                0,
                0,
                None,
                None,
            )
            for item in pending
        ]
        first = await self._insert(
            cursor,
            "page",
            (
                "page_namespace",
                "page_title",
                "page_restrictions",
                "page_is_redirect",
                "page_is_new",
                "page_random",
                "page_touched",
                "page_links_updated",
                "page_latest",
                "page_len",
                "page_content_model",
                "page_lang",
            ),
            rows,
        )
        for offset, item in enumerate(pending):
            item.page_id = first + offset

    async def _revisions(
        self, cursor, pending: list[Pending], now: str, comments, actor_id: int
    ) -> None:
        rows = [
            (
                item.page_id,
                0,
                0,
                now,
                0,
                0,
                item.size,
                0,
                item.sha1,
            )
            for item in pending
        ]
        first = await self._insert(
            cursor,
            "revision",
            (
                "rev_page",
                "rev_comment_id",
                "rev_actor",
                "rev_timestamp",
                "rev_minor_edit",
                "rev_deleted",
                "rev_len",
                "rev_parent_id",
                "rev_sha1",
            ),
            rows,
        )
        for offset, item in enumerate(pending):
            item.rev_id = first + offset

        # MediaWiki 1.36 keeps the comment and the actor in the temp tables
        # beside the revision, and leaves the revision's own columns at 0.
        await self._insert(
            cursor,
            "revision_comment_temp",
            ("revcomment_rev", "revcomment_comment_id"),
            [(item.rev_id, item.comment_id) for item in pending],
        )
        await self._insert(
            cursor,
            "revision_actor_temp",
            ("revactor_rev", "revactor_actor", "revactor_timestamp", "revactor_page"),
            [(item.rev_id, actor_id, now, item.page_id) for item in pending],
        )

    async def _texts(self, cursor, pending: list[Pending]) -> None:
        first = await self._insert(
            cursor,
            "text",
            ("old_text", "old_flags"),
            [(item.blob_json, "utf-8") for item in pending],
        )
        for offset, item in enumerate(pending):
            item.text_id = first + offset

    async def _contents(
        self, cursor, pending: list[Pending], models: dict[str, int]
    ) -> None:
        rows = [
            (
                item.size,
                item.sha1,
                models[item.spec.content_model],
                f"tt:{item.text_id}",
            )
            for item in pending
        ]
        first = await self._insert(
            cursor,
            "content",
            ("content_size", "content_sha1", "content_model", "content_address"),
            rows,
        )
        for offset, item in enumerate(pending):
            item.content_id = first + offset

    async def _slots(
        self, cursor, pending: list[Pending], role_id: int
    ) -> None:
        await self._insert(
            cursor,
            "slots",
            ("slot_revision_id", "slot_role_id", "slot_content_id", "slot_origin"),
            [
                (item.rev_id, role_id, item.content_id, item.rev_id)
                for item in pending
            ],
        )

    async def _page_identity(self, cursor, pending: list[Pending]) -> None:
        for chunk in _chunks(pending, self.chunk):
            assignments, where = self._case(
                chunk,
                (
                    ("page_latest", lambda item: item.rev_id),
                    ("page_len", lambda item: item.size),
                    ("page_content_model", lambda item: item.spec.content_model),
                ),
            )
            await cursor.execute(
                f"UPDATE page SET {assignments} WHERE page_id IN ({where[1]})",
                where[0],
            )

    async def _changes(
        self, cursor, pending: list[Pending], now: str, user_id: int, user_name: str
    ) -> None:
        rows = []
        for item in pending:
            rows.append(
                (
                    f"{item.spec.content_model}~add",
                    now,
                    item.entity_id,
                    item.rev_id,
                    user_id,
                    claims_module.change_info(
                        item.entity,
                        claims=item.claims,
                        page_id=item.page_id,
                        rev_id=item.rev_id,
                        comment=item.spec.summary,
                        user_text=user_name,
                    ),
                )
            )
        await self._insert(
            cursor,
            "wb_changes",
            (
                "change_type",
                "change_time",
                "change_object_id",
                "change_revision_id",
                "change_user_id",
                "change_info",
            ),
            rows,
        )

    async def _logging(
        self, cursor, pending: list[Pending], now: str, actor_id: int
    ) -> None:
        first = await self._insert(
            cursor,
            "logging",
            (
                "log_type",
                "log_action",
                "log_timestamp",
                "log_actor",
                "log_namespace",
                "log_title",
                "log_page",
                "log_comment_id",
                "log_params",
                "log_deleted",
            ),
            [
                (
                    "create",
                    "create",
                    now,
                    actor_id,
                    item.spec.namespace,
                    item.entity_id,
                    item.page_id,
                    item.comment_id,
                    f'a:1:{{s:17:"associated_rev_id";i:{item.rev_id};}}',
                    0,
                )
                for item in pending
            ],
        )
        for offset, item in enumerate(pending):
            item.log_id = first + offset

        await self._insert(
            cursor,
            "log_search",
            ("ls_field", "ls_value", "ls_log_id"),
            [
                ("associated_rev_id", str(item.rev_id), item.log_id)
                for item in pending
            ],
        )

    async def _watchlist(self, cursor, pending: list[Pending], user_id: int) -> None:
        rows = []
        for item in pending:
            rows.append((user_id, item.spec.namespace, item.entity_id, None))
            rows.append((user_id, item.spec.talk_namespace, item.entity_id, None))
        await self._insert(
            cursor,
            "watchlist",
            ("wl_user", "wl_namespace", "wl_title", "wl_notificationtimestamp"),
            rows,
        )

    async def _pagelinks(self, cursor, pending: list[Pending]) -> None:
        rows = []
        seen = set()
        for item in pending:
            for namespace, title in _link_targets(item):
                key = (item.page_id, namespace, title)
                if key in seen:
                    continue
                seen.add(key)
                rows.append((item.page_id, namespace, title, item.spec.namespace))
        if rows:
            await self._insert(
                cursor,
                "pagelinks",
                ("pl_from", "pl_namespace", "pl_title", "pl_from_namespace"),
                rows,
            )

    async def _externallinks(
        self, cursor, pending: list[Pending], datatypes: dict[int, str]
    ) -> None:
        """The URL claims of a page, one row per URL and index.

        MediaWiki's ``LinkFilter::makeIndexes`` reverses the host labels into
        ``el_index``; a protocol-relative URL produces two indexes. The rows are a
        set: the same URL in a main snak, a qualifier and a reference writes one row.
        """
        rows = []
        seen = set()
        for item in pending:
            for url in _external_urls(item.entity, datatypes):
                for index in make_indexes(url):
                    key = (item.page_id, url, index)
                    if key in seen:
                        continue
                    seen.add(key)
                    rows.append((item.page_id, url, index, index_60(index)))
        if rows:
            await self._insert(
                cursor,
                "externallinks",
                ("el_from", "el_to", "el_index", "el_index_60"),
                rows,
            )

    async def _page_props(
        self, cursor, pending: list[Pending], datatypes: dict[int, str]
    ) -> None:
        rows = []
        for item in pending:
            counts = _page_prop_counts(item, datatypes)
            for name, value, sortkey in item.spec.page_props(*counts):
                rows.append((item.page_id, name, value, sortkey))
        if rows:
            await self._insert(
                cursor,
                "page_props",
                ("pp_page", "pp_propname", "pp_value", "pp_sortkey"),
                rows,
            )

    async def _page_links_updated(
        self, cursor, pending: list[Pending], now: str
    ) -> None:
        for chunk in _chunks(pending, self.chunk):
            placeholders = ", ".join(["%s"] * len(chunk))
            await cursor.execute(
                "UPDATE page SET page_links_updated = %s "
                f"WHERE page_id IN ({placeholders})",
                (now, *(item.page_id for item in chunk)),
            )

    async def _property_info(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (
                item.number,
                item.entity["datatype"],
                json_compact({"type": item.entity["datatype"]}),
            )
            for item in pending
            if item.spec.name == PROPERTY
        ]
        if rows:
            await self._insert(
                cursor,
                "wb_property_info",
                ("pi_property_id", "pi_type", "pi_info"),
                rows,
            )

    async def _terms(self, cursor, pending: list[Pending]) -> None:
        """The shared term store, one statement per level per chunk of the call.

        Every level is a get-or-create: an upsert that reports no id of its own
        for a row that already existed, then a read back by the unique key. Two
        statements per level per chunk, not two per term.
        """
        texts: dict[str, None] = {}
        text_in_lang: dict[tuple[str, str], None] = {}
        term_in_lang: dict[tuple[str, str, int], None] = {}
        for item in pending:
            for language, type_id, text in item.terms:
                texts.setdefault(text)
                text_in_lang.setdefault((language, text))
                term_in_lang.setdefault((language, text, type_id))

        if not texts:
            return

        text_ids: dict[str, int] = {}
        for chunk in _chunks(list(texts), self.chunk):
            values = ", ".join(["(%s)"] * len(chunk))
            await cursor.execute(
                f"INSERT INTO wbt_text (wbx_text) VALUES {values} "
                "ON DUPLICATE KEY UPDATE wbx_id = LAST_INSERT_ID(wbx_id)",
                chunk,
            )
            placeholders = ", ".join(["%s"] * len(chunk))
            await cursor.execute(
                f"SELECT wbx_id, wbx_text FROM wbt_text "
                f"WHERE wbx_text IN ({placeholders})",
                chunk,
            )
            text_ids.update(
                {_text(row[1]): int(row[0]) for row in await cursor.fetchall()}
            )
        text_by_id = {identifier: text for text, identifier in text_ids.items()}

        text_in_lang_ids: dict[tuple[str, str], int] = {}
        for chunk in _chunks(list(text_in_lang), self.chunk):
            pairs = [(text_ids[text], language) for language, text in chunk]
            await cursor.execute(
                "INSERT INTO wbt_text_in_lang (wbxl_text_id, wbxl_language) "
                f"VALUES {_row_placeholders(len(pairs))} "
                "ON DUPLICATE KEY UPDATE wbxl_id = LAST_INSERT_ID(wbxl_id)",
                _flatten(pairs),
            )
            await cursor.execute(
                "SELECT wbxl_text_id, wbxl_language, wbxl_id FROM wbt_text_in_lang "
                f"WHERE (wbxl_text_id, wbxl_language) IN "
                f"({_row_placeholders(len(pairs))})",
                _flatten(pairs),
            )
            text_in_lang_ids.update(
                {
                    (_text(row[1]), text_by_id[int(row[0])]): int(row[2])
                    for row in await cursor.fetchall()
                }
            )

        term_ids: dict[tuple[int, int], int] = {}
        for chunk in _chunks(list(term_in_lang), self.chunk):
            pairs = [
                (text_in_lang_ids[(language, text)], type_id)
                for language, text, type_id in chunk
            ]
            await cursor.execute(
                "INSERT INTO wbt_term_in_lang (wbtl_text_in_lang_id, wbtl_type_id) "
                f"VALUES {_row_placeholders(len(pairs))} "
                "ON DUPLICATE KEY UPDATE wbtl_id = LAST_INSERT_ID(wbtl_id)",
                _flatten(pairs),
            )
            await cursor.execute(
                "SELECT wbtl_text_in_lang_id, wbtl_type_id, wbtl_id "
                "FROM wbt_term_in_lang "
                f"WHERE (wbtl_text_in_lang_id, wbtl_type_id) IN "
                f"({_row_placeholders(len(pairs))})",
                _flatten(pairs),
            )
            term_ids.update(
                {
                    (int(row[0]), int(row[1])): int(row[2])
                    for row in await cursor.fetchall()
                }
            )

        by_table: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
        for item in pending:
            key = (
                item.spec.term_table,
                item.spec.term_id_column,
                item.spec.term_in_lang_column,
            )
            rows = by_table.setdefault(key, [])
            for language, type_id, text in item.terms:
                rows.append(
                    (
                        item.number,
                        term_ids[(text_in_lang_ids[(language, text)], type_id)],
                    )
                )

        for (table, number_column, term_column), rows in by_table.items():
            await self._insert(
                cursor, table, (number_column, term_column), rows
            )

    async def _recentchanges(
        self, cursor, pending: list[Pending], now: str, actor_id: int, user_id: int
    ) -> None:
        await self._insert(
            cursor,
            "recentchanges",
            (
                "rc_timestamp",
                "rc_actor",
                "rc_namespace",
                "rc_title",
                "rc_comment_id",
                "rc_minor",
                "rc_bot",
                "rc_new",
                "rc_cur_id",
                "rc_this_oldid",
                "rc_last_oldid",
                "rc_type",
                "rc_source",
                "rc_patrolled",
                "rc_ip",
                "rc_old_len",
                "rc_new_len",
                "rc_deleted",
                "rc_logid",
                "rc_log_type",
                "rc_log_action",
                "rc_params",
            ),
            [
                (
                    now,
                    actor_id,
                    item.spec.namespace,
                    item.entity_id,
                    item.comment_id,
                    0,
                    0,
                    1,
                    item.page_id,
                    item.rev_id,
                    0,
                    1,
                    "mw.new",
                    0,
                    "127.0.0.1",
                    0,
                    item.size,
                    0,
                    0,
                    None,
                    "",
                    "",
                )
                for item in pending
            ],
        )

    # -- statements --------------------------------------------------------

    async def _insert(self, cursor, table: str, columns, rows) -> int:
        """INSERT every row of a table, and return the first id it wrote.

        A multi-row statement reports the first id only; the rows behind it take
        the next ones while the server hands out consecutive ids. When
        ``auto_increment_increment`` is not 1, the rows go one statement each.
        """
        if not rows:
            return 0
        names = ", ".join(columns)
        placeholders = "(" + ", ".join(["%s"] * len(columns)) + ")"
        first = 0
        if self.increment != 1:
            for row in rows:
                await cursor.execute(
                    f"INSERT INTO {table} ({names}) VALUES {placeholders}", row
                )
                first = first or int(cursor.lastrowid or 0)
            return first

        for start in range(0, len(rows), self.chunk):
            block = rows[start : start + self.chunk]
            values = ", ".join([placeholders] * len(block))
            await cursor.execute(
                f"INSERT INTO {table} ({names}) VALUES {values}",
                [value for row in block for value in row],
            )
            if not first:
                first = int(cursor.lastrowid or 0)

        return first

    def _case(self, pending: list[Pending], assignments) -> tuple[str, tuple]:
        """A batched UPDATE: one CASE per column, one id list."""
        parts = []
        params: list = []
        for column, getter in assignments:
            when = " ".join(
                "WHEN %s THEN %s" for _ in pending
            )
            parts.append(f"{column} = CASE page_id {when} END")
            for item in pending:
                params.extend([item.page_id, getter(item)])
        placeholders = ", ".join(["%s"] * len(pending))
        params.extend(item.page_id for item in pending)

        return ", ".join(parts), (params, placeholders)

    def _log_rows(self, pending: list[Pending]) -> None:
        for item in pending:
            logger.debug(
                "{} -> page {} rev {} ({} bytes)",
                item.entity_id,
                item.page_id,
                item.rev_id,
                item.size,
            )


def _chunks(values: list, size: int):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _row_placeholders(count: int) -> str:
    return ", ".join(["(%s, %s)"] * count)


def _flatten(pairs: list[tuple]) -> list:
    return [value for pair in pairs for value in pair]


def _statements(entity: dict):
    for statements in entity.get("claims", {}).values():
        yield from statements


def _snaks(statement: dict):
    yield statement["mainsnak"]
    for values in statement.get("qualifiers", {}).values():
        yield from values
    for reference in statement.get("references", []):
        for values in reference.get("snaks", {}).values():
            yield from values


def _external_urls(entity: dict, datatypes: dict[int, str]):
    """Every URL value of the entity, in claim, qualifier, reference order."""
    seen = set()
    for statement in _statements(entity):
        for snak in _snaks(statement):
            if datatypes.get(int(snak["property"][1:])) != "url":
                continue
            value = snak["datavalue"]["value"]
            if snak["datavalue"]["type"] == "string" and value not in seen:
                seen.add(value)
                yield value


def _link_targets(item: Pending):
    """The distinct pages a claim names: properties, and entity values."""
    targets = []
    seen = set()
    for statement in _statements(item.entity):
        for snak in _snaks(statement):
            target = (122, snak["property"])
            if target not in seen:
                seen.add(target)
                targets.append(target)
            value = snak["datavalue"]["value"]
            if snak["datavalue"]["type"] == "wikibase-entityid":
                identifier = value["id"]
                namespace = 120 if identifier.startswith("Q") else 122
                target = (namespace, identifier)
                if target not in seen:
                    seen.add(target)
                    targets.append(target)

    return targets


def _page_prop_counts(item: Pending, datatypes: dict[int, str]) -> tuple[int, int, int]:
    identifiers = 0
    for property_id in item.claims:
        if datatypes.get(int(property_id[1:])) == "external-id":
            identifiers += 1

    return len(item.claims), identifiers, len(item.entity.get("sitelinks", {}))


def _comment_hash(text: str) -> int:
    digest = zlib.crc32(text.encode())
    return digest - (1 << 32) if digest >= (1 << 31) else digest


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


def item_prefix(kind: str) -> str:
    return "Q" if kind == ITEM else "P"


def _term_conflict(kind: str, holder: str, language: str, key: tuple) -> FastWbiError:
    label = key[1]
    if kind == ITEM:
        info = (
            f'Item [[Item:{holder}|{holder}]] already has label "{label}" '
            f"associated with language code {language}, using the same description text."
        )
        messages = [
            {
                "name": "wikibase-validator-label-with-description-conflict",
                "parameters": [label, language, f"[[Item:{holder}|{holder}]]"],
            }
        ]
    else:
        info = (
            f'Property [[Property:{holder}|{holder}]] already has label "{label}" '
            f"associated with language code {language}."
        )
        messages = [
            {
                "name": "wikibase-validator-label-conflict",
                "parameters": [label, language, f"[[Property:{holder}|{holder}]]"],
            }
        ]

    return FastWbiError(info, code="modification-failed", info=info, messages=messages)
