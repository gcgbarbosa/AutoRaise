"""Write new Wikibase entities as SQL rows, in one transaction per call.

The API is the specification. Every row this module writes was derived from a
capture of a real API save on the target wiki, and ``test/sql`` writes the same
entities as ``test/api`` so a divergence fails a test.

What this path does not do: hooks, change dispatch, edit conflicts, the job queue,
and every extension that listens to a save. It writes new entities only. A refused
entity rolls back the whole call, so no entity of a batch is written and no entity
number is taken.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import asyncmy

from arw.db import serialization
from arw.db.constants import (
    ALIAS,
    DATATYPE_TO_DATAVALUE,
    DESCRIPTION,
    ITEM,
    KINDS,
    LABEL,
    PROPERTY,
    RANKS,
    REFUSED_CLAIM_DATATYPES,
    EntityKind,
)
from arw.db.links import claim_targets, external_links
from arw.settings import settings

CHUNK = 500


class EntityWriteError(ValueError):
    """A create the writer refuses, with the message the API would give.

    ``code`` and ``messages_names`` mirror ``wikibaseintegrator``'s exceptions so a
    caller can move between the two write paths without changing its error
    handling.
    """

    def __init__(
        self,
        info: str,
        *,
        code: str = "modification-failed",
        messages_names: tuple[str, ...] = (),
        conflicting_entity_ids: tuple[str, ...] = (),
        languages: tuple[str, ...] = (),
    ):
        super().__init__(info)
        self.info = info
        self.code = code
        self.messages_names = list(messages_names)
        self.get_conflicting_entity_ids = list(conflicting_entity_ids)
        self.get_languages = list(languages)


@dataclass(frozen=True)
class Written:
    """The id the writer allocated, in the shape ``written.id`` has over the API."""

    id: str


@dataclass
class _Prepared:
    """One validated entity, before the counter gives it a number."""

    kind: EntityKind
    datatype: str | None
    labels: dict[str, str]
    descriptions: dict[str, str]
    aliases: dict[str, list[str]]
    claims: dict[str, list[dict]]
    timestamp: str
    entity_id: str = ""
    blob: str = ""
    size: int = 0
    sha1: str = ""
    link_targets: list[tuple[int, str]] = field(default_factory=list)


class FastWbi:
    """The writer. ``write`` is a coroutine; a caller bounds the calls in flight."""

    def __init__(self, config=settings):
        self.config = config

    async def write(self, data: dict | list[dict]) -> Written | list[Written]:
        """Write one entity or a list of them. One transaction covers the call.

        A batch is atomic: a refused entity rolls back the whole call, and no
        entity number of the call is taken.
        """
        single = isinstance(data, dict)
        entities = [data] if single else list(data)
        if not entities:
            raise EntityWriteError("No entity to write.")

        prepared = [self._prepare(entity) for entity in entities]

        connection = await asyncmy.connect(
            host=self.config.db_host,
            port=self.config.db_port,
            user=self.config.db_user,
            password=self.config.db_password,
            db=self.config.db_name,
            autocommit=False,
            charset="utf8mb4",
        )
        try:
            async with connection.cursor() as cursor:
                await self._write_all(cursor, prepared)
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise
        finally:
            connection.close()

        written = [Written(plan.entity_id) for plan in prepared]

        return written[0] if single else written

    # ------------------------------------------------------------------ guards

    def _prepare(self, entity: dict) -> _Prepared:
        if not isinstance(entity, dict):
            raise EntityWriteError(
                f"An entity must be a dict, not {type(entity).__name__}."
            )

        kind_name = entity.get("type")
        if kind_name not in KINDS:
            raise EntityWriteError(
                f"Entity type {kind_name!r} is not item or property."
            )
        kind = KINDS[kind_name]

        allowed = {"type", "labels", "descriptions", "aliases", "claims"}
        allowed |= {"sitelinks"} if kind.has_sitelinks else {"datatype"}
        unknown = set(entity) - allowed
        if unknown:
            raise EntityWriteError(
                f"{kind.name} does not accept the field(s) "
                f"{', '.join(sorted(unknown))}."
            )
        if "id" in entity:
            raise EntityWriteError(
                "A create must not name an entity id: the counter allocates it."
            )

        if kind.has_datatype:
            datatype = entity.get("datatype")
            if not isinstance(datatype, str) or not datatype:
                raise EntityWriteError("A property needs a datatype.")
        else:
            datatype = None

        if kind.has_sitelinks and entity.get("sitelinks"):
            raise EntityWriteError("Sitelinks are not reproduced by the SQL writer.")

        labels = self._term_map(entity.get("labels"), "labels")
        descriptions = self._term_map(entity.get("descriptions"), "descriptions")
        aliases = self._alias_map(entity.get("aliases"))
        for language in set(labels) & set(descriptions):
            if labels[language] == descriptions[language]:
                raise EntityWriteError(
                    f"Label and description for language code {language} "
                    "can not have the same value.",
                    messages_names=("wikibase-validator-label-equals-description",),
                    languages=(language,),
                )

        claims = self._claims(entity.get("claims") or {})

        return _Prepared(
            kind=kind,
            datatype=datatype,
            labels=labels,
            descriptions=descriptions,
            aliases=aliases,
            claims=claims,
            timestamp=datetime.now(UTC).strftime("%Y%m%d%H%M%S"),
        )

    @staticmethod
    def _term_map(raw, field_name: str) -> dict[str, str]:
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise EntityWriteError(f"{field_name} must be a map of language to term.")

        terms: dict[str, str] = {}
        for language, term in raw.items():
            if not isinstance(term, dict) or set(term) != {"language", "value"}:
                raise EntityWriteError(
                    f"{field_name}[{language!r}] must hold language and value."
                )
            if term["language"] != language or not isinstance(term["value"], str):
                raise EntityWriteError(
                    f"{field_name}[{language!r}] does not describe that language."
                )
            terms[language] = term["value"]

        return terms

    @staticmethod
    def _alias_map(raw) -> dict[str, list[str]]:
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise EntityWriteError(
                "aliases must be a map of language to a list of aliases."
            )

        aliases: dict[str, list[str]] = {}
        for language, group in raw.items():
            if not isinstance(group, list):
                raise EntityWriteError(f"aliases[{language!r}] must be a list.")
            values = []
            for alias in group:
                if not isinstance(alias, dict) or set(alias) != {"language", "value"}:
                    raise EntityWriteError(
                        f"aliases[{language!r}] must hold language and value."
                    )
                if alias["language"] != language or not isinstance(alias["value"], str):
                    raise EntityWriteError(
                        f"aliases[{language!r}] does not describe that language."
                    )
                values.append(alias["value"])
            aliases[language] = values

        return aliases

    def _claims(self, raw) -> dict[str, list[dict]]:
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise EntityWriteError("claims must be a map of property to statements.")

        claims: dict[str, list[dict]] = {}
        for property_id, statements in raw.items():
            if not isinstance(statements, list) or not statements:
                raise EntityWriteError(
                    f"claims[{property_id!r}] must be a non-empty list."
                )
            claims[property_id] = [
                self._statement(property_id, statement) for statement in statements
            ]

        return claims

    def _statement(self, property_id: str, statement: dict) -> dict:
        if not isinstance(statement, dict):
            raise EntityWriteError(f"claims[{property_id!r}] holds a non-statement.")
        if "id" in statement:
            raise EntityWriteError(
                "A statement must not name an id: it starts with the allocated id."
            )
        if statement.get("type") != "statement":
            raise EntityWriteError("A claim must be of type 'statement'.")
        allowed = {
            "mainsnak",
            "type",
            "rank",
            "qualifiers",
            "qualifiers-order",
            "references",
        }
        unknown = set(statement) - allowed
        if unknown:
            raise EntityWriteError(
                f"A statement does not accept the field(s) "
                f"{', '.join(sorted(unknown))}."
            )

        rank = statement.get("rank") or "normal"
        if rank not in RANKS:
            raise EntityWriteError(f"The rank {rank} is not a valid rank.")

        if statement.get("qualifiers-order"):
            raise EntityWriteError(
                "A qualifiers-order is derived from the map; do not send one."
            )

        mainsnak = self._snak(statement.get("mainsnak"), property_id)
        qualifiers_raw = statement.get("qualifiers") or {}
        if not isinstance(qualifiers_raw, dict):
            raise EntityWriteError("qualifiers must be a map of property to snaks.")
        qualifiers = {
            pid: [self._snak(snak, pid) for snak in snaks]
            for pid, snaks in qualifiers_raw.items()
            if snaks
        }

        references = []
        for reference in statement.get("references") or []:
            if not isinstance(reference, dict):
                raise EntityWriteError("A reference must be a dict.")
            if reference.get("snaks-order"):
                raise EntityWriteError(
                    "A snaks-order is derived from the map; do not send one."
                )
            snaks_raw = reference.get("snaks") or {}
            if not isinstance(snaks_raw, dict):
                raise EntityWriteError("A reference's snaks must be a map.")
            snaks = {
                pid: [self._snak(snak, pid) for snak in group]
                for pid, group in snaks_raw.items()
                if group
            }
            if not snaks:
                # The API drops a reference that holds no snak.
                continue
            references.append(snaks)

        return {
            "mainsnak": mainsnak,
            "type": "statement",
            "rank": rank,
            "qualifiers": qualifiers,
            "references": references,
        }

    @staticmethod
    def _snak(snak, property_id: str) -> dict:
        if not isinstance(snak, dict):
            raise EntityWriteError(f"The snak of {property_id} is not a dict.")
        if "hash" in snak:
            raise EntityWriteError("A snak must not carry a hash: the writer computes it.")
        if snak.get("snaktype") != "value":
            raise EntityWriteError(
                f"The snak type {snak.get('snaktype')!r} is not reproduced; only value."
            )
        if snak.get("property") != property_id:
            raise EntityWriteError(
                f"A snak names {snak.get('property')!r} under {property_id!r}."
            )
        if not isinstance(snak.get("datavalue"), dict):
            raise EntityWriteError(f"The snak of {property_id} holds no datavalue.")

        # The wiki drops a snak's datatype, and the hash is computed without it;
        # the writer keeps it only to check the property it belongs to.
        return {
            "property": property_id,
            "datatype": snak.get("datatype"),
            "datavalue": snak["datavalue"],
        }

    # ------------------------------------------------------------------- write

    async def _write_all(self, cursor, plans: list[_Prepared]) -> None:
        property_datatypes = await self._property_datatypes(cursor, plans)
        self._check_claims(plans, property_datatypes)
        await self._check_entity_values(cursor, plans)
        await self._check_term_conflicts(cursor, plans)

        actor_id, actor_user = await self._actor(cursor)
        model_ids = await self._content_models(cursor, plans)
        role_id = await self._slot_role(cursor)
        comment_ids = await self._comments(cursor, plans)
        await self._allocate_ids(cursor, plans)

        for plan in plans:
            plan.blob = self._blob(plan)
            plan.size = serialization.content_size(plan.blob)
            plan.sha1 = serialization.content_sha1(plan.blob)
            plan.link_targets = claim_targets(plan.claims)

        page_ids = await self._insert(
            cursor,
            "page",
            (
                "page_namespace",
                "page_title",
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
            [
                (
                    plan.kind.namespace,
                    plan.entity_id,
                    0,
                    1,
                    random.random(),
                    plan.timestamp,
                    None,
                    0,
                    0,
                    None,
                    None,
                )
                for plan in plans
            ],
        )

        await self._insert_missing_comments(cursor, plans, comment_ids)

        revision_ids = await self._insert(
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
            ),
            [
                (
                    page_id,
                    comment_ids[plan.kind.name],
                    actor_id,
                    plan.timestamp,
                    0,
                    0,
                    plan.size,
                    0,
                )
                for page_id, plan in zip(page_ids, plans)
            ],
        )

        text_ids = await self._insert(
            cursor,
            "text",
            ("old_text", "old_flags"),
            [(plan.blob, "utf-8") for plan in plans],
        )

        content_ids = await self._insert(
            cursor,
            "content",
            ("content_size", "content_sha1", "content_model", "content_address"),
            [
                (plan.size, plan.sha1, model_ids[plan.kind.name], f"tt:{text_id}")
                for plan, text_id in zip(plans, text_ids)
            ],
        )

        await self._insert(
            cursor,
            "slots",
            ("slot_revision_id", "slot_role_id", "slot_content_id", "slot_origin"),
            [
                (revision_id, role_id, content_id, revision_id)
                for revision_id, content_id in zip(revision_ids, content_ids)
            ],
        )

        await self._update_pages(
            cursor,
            [
                (page_id, revision_id, plan.size, plan.kind.content_model)
                for page_id, revision_id, plan in zip(page_ids, revision_ids, plans)
            ],
            columns=("page_latest", "page_len", "page_content_model"),
        )

        log_ids = await self._insert(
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
                    plan.timestamp,
                    actor_id,
                    plan.kind.namespace,
                    plan.entity_id,
                    page_id,
                    comment_ids[plan.kind.name],
                    f'a:1:{{s:17:"associated_rev_id";i:{revision_id};}}',
                    0,
                )
                for page_id, revision_id, plan in zip(page_ids, revision_ids, plans)
            ],
        )

        await self._insert(
            cursor,
            "log_search",
            ("ls_field", "ls_value", "ls_log_id"),
            [
                ("associated_rev_id", str(revision_id), log_id)
                for revision_id, log_id in zip(revision_ids, log_ids)
            ],
        )

        await self._insert(
            cursor,
            "watchlist",
            ("wl_user", "wl_namespace", "wl_title", "wl_notificationtimestamp"),
            [
                (actor_user, namespace, plan.entity_id, None)
                for plan in plans
                for namespace in (plan.kind.namespace, plan.kind.namespace + 1)
            ],
        )

        await self._external_links(cursor, plans, page_ids, property_datatypes)
        await self._links(cursor, plans, page_ids)
        await self._page_props(cursor, plans, page_ids, property_datatypes)
        await self._update_pages(
            cursor,
            [(page_id, plan.timestamp) for page_id, plan in zip(page_ids, plans)],
            columns=("page_links_updated",),
        )
        await self._property_info(cursor, plans)
        await self._write_terms(cursor, plans)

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
                "rc_cur_id",
                "rc_this_oldid",
                "rc_last_oldid",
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
                    plan.timestamp,
                    actor_id,
                    plan.kind.namespace,
                    plan.entity_id,
                    comment_ids[plan.kind.name],
                    0,
                    0,
                    page_id,
                    revision_id,
                    0,
                    "mw.new",
                    # The API save records the request's IP and the autopatrol
                    # right of the account. With no request, a maintenance script
                    # writes 127.0.0.1; this wiki's capture shows the account is
                    # autopatrolled, and the writer keeps that value.
                    2,
                    "127.0.0.1",
                    0,
                    plan.size,
                    0,
                    0,
                    None,
                    "",
                    "",
                )
                for page_id, revision_id, plan in zip(page_ids, revision_ids, plans)
            ],
        )

    # ----------------------------------------------------------------- lookups

    async def _property_datatypes(
        self, cursor, plans: list[_Prepared]
    ) -> dict[str, str]:
        wanted = {
            snak["property"]
            for plan in plans
            for statements in plan.claims.values()
            for statement in statements
            for snak in _all_snaks(statement)
        }
        if not wanted:
            return {}

        placeholders = ",".join(["%s"] * len(wanted))
        await cursor.execute(
            "SELECT pi_property_id, pi_type FROM wb_property_info "
            f"WHERE pi_property_id IN ({placeholders})",
            [int(entity_id[1:]) for entity_id in wanted],
        )

        return {
            f"P{property_id}": _text(datatype)
            for property_id, datatype in await cursor.fetchall()
        }

    def _check_claims(
        self, plans: list[_Prepared], datatypes: dict[str, str]
    ) -> None:
        for plan in plans:
            for statements in plan.claims.values():
                for statement in statements:
                    for snak in _all_snaks(statement):
                        property_id = snak["property"]
                        if property_id not in datatypes:
                            raise EntityWriteError(
                                f"Property [[Property:{property_id}|{property_id}]] "
                                "not found"
                            )
                        datatype = datatypes[property_id]
                        if datatype in REFUSED_CLAIM_DATATYPES:
                            raise EntityWriteError(
                                f"A claim of datatype {datatype} writes "
                                f"{REFUSED_CLAIM_DATATYPES[datatype]}, which the "
                                "writer does not reproduce."
                            )
                        expected = DATATYPE_TO_DATAVALUE.get(datatype)
                        if expected is None:
                            raise EntityWriteError(
                                f"No claim serialization for datatype {datatype}."
                            )
                        if snak["datatype"] is None:
                            # The caller dropped it, as ``datatypes.*`` may; the
                            # property carries the one the hash is computed over.
                            snak["datatype"] = datatype
                        if snak["datatype"] != datatype:
                            raise EntityWriteError(
                                f"Bad value type {snak['datatype']}, expected {datatype}"
                            )
                        self._check_datavalue(snak, datatype, expected)

    @staticmethod
    def _check_datavalue(snak: dict, datatype: str, expected: str) -> None:
        datavalue = snak["datavalue"]
        value = datavalue.get("value")
        if datavalue.get("type") != expected:
            raise EntityWriteError(
                f"Bad value type {datavalue.get('type')}, expected {expected}"
            )

        required = {
            "string": None,
            "time": {"time", "timezone", "before", "after", "precision", "calendarmodel"},
            "quantity": {"amount", "unit", "upperBound", "lowerBound"},
            "monolingualtext": {"text", "language"},
            "globecoordinate": {"latitude", "longitude", "altitude", "precision", "globe"},
            "wikibase-entityid": {"id", "entity-type"},
        }[expected]
        if required is None:
            if not isinstance(value, str):
                raise EntityWriteError(
                    f"Bad value for datatype {datatype}: expected a string."
                )
            return
        if not isinstance(value, dict) or not required <= set(value):
            raise EntityWriteError(
                f"Bad value for datatype {datatype}: expected {sorted(required)}."
            )
        if expected == "wikibase-entityid":
            entity_id = value["id"]
            if not isinstance(entity_id, str) or not entity_id[1:].isdigit():
                raise EntityWriteError(f"Bad entity id {entity_id!r}.")
            prefix = "P" if value["entity-type"] == "property" else "Q"
            if not entity_id.startswith(prefix):
                raise EntityWriteError(
                    f"Bad entity type {value['entity-type']} for {entity_id}."
                )

    async def _check_entity_values(self, cursor, plans: list[_Prepared]) -> None:
        items: set[str] = set()
        properties: set[str] = set()
        for plan in plans:
            for statements in plan.claims.values():
                for statement in statements:
                    for snak in _all_snaks(statement):
                        datavalue = snak["datavalue"]
                        if datavalue.get("type") != "wikibase-entityid":
                            continue
                        value = datavalue["value"]
                        if value["entity-type"] == "item":
                            items.add(value["id"])
                        else:
                            properties.add(value["id"])

        if items:
            placeholders = ",".join(["%s"] * len(items))
            await cursor.execute(
                "SELECT page_title FROM page WHERE page_namespace = %s "
                f"AND page_title IN ({placeholders})",
                [ITEM.namespace, *items],
            )
            missing = sorted(items - {_text(row[0]) for row in await cursor.fetchall()})
            if missing:
                raise EntityWriteError(f"[[Item:{missing[0]}|{missing[0]}]] not found")

        if properties:
            placeholders = ",".join(["%s"] * len(properties))
            await cursor.execute(
                "SELECT pi_property_id FROM wb_property_info "
                f"WHERE pi_property_id IN ({placeholders})",
                [int(entity_id[1:]) for entity_id in properties],
            )
            missing = sorted(
                properties - {f"P{row[0]}" for row in await cursor.fetchall()}
            )
            if missing:
                raise EntityWriteError(
                    f"Property [[Property:{missing[0]}|{missing[0]}]] not found"
                )

    async def _check_term_conflicts(self, cursor, plans: list[_Prepared]) -> None:
        await self._check_item_term_conflicts(cursor, plans)
        await self._check_property_term_conflicts(cursor, plans)

    async def _check_item_term_conflicts(self, cursor, plans: list[_Prepared]) -> None:
        wanted: dict[str, list[tuple[str, str]]] = {}
        for plan in plans:
            if plan.kind is not ITEM:
                continue
            for language in set(plan.labels) & set(plan.descriptions):
                wanted.setdefault(language, []).append(
                    (plan.labels[language], plan.descriptions[language])
                )
        if not wanted:
            return

        for language, pairs in wanted.items():
            placeholders = ",".join(["(%s, %s)"] * len(pairs))
            await cursor.execute(
                f"""
                SELECT label_text.wbx_text, description_text.wbx_text,
                       label_terms.wbit_item_id
                  FROM wbt_item_terms AS label_terms
                  JOIN wbt_term_in_lang AS label_term
                    ON label_term.wbtl_id = label_terms.wbit_term_in_lang_id
                  JOIN wbt_text_in_lang AS label_lang
                    ON label_lang.wbxl_id = label_term.wbtl_text_in_lang_id
                  JOIN wbt_text AS label_text
                    ON label_text.wbx_id = label_lang.wbxl_text_id
                  JOIN wbt_item_terms AS description_terms
                    ON description_terms.wbit_item_id = label_terms.wbit_item_id
                  JOIN wbt_term_in_lang AS description_term
                    ON description_term.wbtl_id = description_terms.wbit_term_in_lang_id
                  JOIN wbt_text_in_lang AS description_lang
                    ON description_lang.wbxl_id = description_term.wbtl_text_in_lang_id
                  JOIN wbt_text AS description_text
                    ON description_text.wbx_id = description_lang.wbxl_text_id
                 WHERE label_term.wbtl_type_id = 1
                   AND label_lang.wbxl_language = %s
                   AND description_term.wbtl_type_id = 2
                   AND description_lang.wbxl_language = %s
                   AND (label_text.wbx_text, description_text.wbx_text)
                       IN ({placeholders})
                 LIMIT 1
                """,
                [language, language, *[value for pair in pairs for value in pair]],
            )
            row = await cursor.fetchone()
            if row is not None:
                label, _description, item_number = row
                label = _text(label)
                holder = f"Q{item_number}"
                raise EntityWriteError(
                    f'Item [[Item:{holder}|{holder}]] already has label "{label}" '
                    f"associated with language code {language}, using the same "
                    "description text.",
                    messages_names=("wikibase-validator-label-with-description-conflict",),
                    conflicting_entity_ids=(holder,),
                    languages=(language,),
                )

    async def _check_property_term_conflicts(
        self, cursor, plans: list[_Prepared]
    ) -> None:
        wanted: dict[str, list[str]] = {}
        for plan in plans:
            if plan.kind is not PROPERTY:
                continue
            for language, label in plan.labels.items():
                wanted.setdefault(language, []).append(label)
        if not wanted:
            return

        for language, labels in wanted.items():
            placeholders = ",".join(["%s"] * len(labels))
            await cursor.execute(
                f"""
                SELECT label_text.wbx_text, label_terms.wbpt_property_id
                  FROM wbt_property_terms AS label_terms
                  JOIN wbt_term_in_lang AS label_term
                    ON label_term.wbtl_id = label_terms.wbpt_term_in_lang_id
                  JOIN wbt_text_in_lang AS label_lang
                    ON label_lang.wbxl_id = label_term.wbtl_text_in_lang_id
                  JOIN wbt_text AS label_text
                    ON label_text.wbx_id = label_lang.wbxl_text_id
                 WHERE label_term.wbtl_type_id = 1
                   AND label_lang.wbxl_language = %s
                   AND label_text.wbx_text IN ({placeholders})
                 LIMIT 1
                """,
                [language, *labels],
            )
            row = await cursor.fetchone()
            if row is not None:
                label, property_number = row
                label = _text(label)
                holder = f"P{property_number}"
                raise EntityWriteError(
                    f'Property [[Property:{holder}|{holder}]] already has label '
                    f'"{label}" associated with language code {language}.',
                    code="failed-save",
                    messages_names=("wikibase-validator-label-conflict",),
                    conflicting_entity_ids=(holder,),
                    languages=(language,),
                )

    async def _actor(self, cursor) -> tuple[int, int]:
        name = self.config.wikibase_username
        name = name[:1].upper() + name[1:]
        await cursor.execute(
            "SELECT actor_id, actor_user FROM actor WHERE actor_name = %s", [name]
        )
        row = await cursor.fetchone()
        if row is None:
            raise EntityWriteError(f"The actor {name!r} does not exist in the wiki.")
        actor_id, actor_user = row
        if actor_user is None:
            raise EntityWriteError(f"The actor {name!r} is not a user.")

        return actor_id, actor_user

    async def _content_models(self, cursor, plans: list[_Prepared]) -> dict[str, int]:
        names = {plan.kind.content_model for plan in plans}
        placeholders = ",".join(["%s"] * len(names))
        await cursor.execute(
            "SELECT model_id, model_name FROM content_models "
            f"WHERE model_name IN ({placeholders})",
            list(names),
        )
        found = {_text(name): model_id for model_id, name in await cursor.fetchall()}

        missing = [name for name in names if name not in found]
        if missing:
            ids = await self._insert(
                cursor, "content_models", ("model_name",), [(name,) for name in missing]
            )
            found.update(dict(zip(missing, ids)))

        return {plan.kind.name: found[plan.kind.content_model] for plan in plans}

    async def _slot_role(self, cursor) -> int:
        await cursor.execute(
            "SELECT role_id FROM slot_roles WHERE role_name = %s", ["main"]
        )
        row = await cursor.fetchone()
        if row is None:
            raise EntityWriteError("The slot role 'main' does not exist.")

        return row[0]

    async def _comments(self, cursor, plans: list[_Prepared]) -> dict[str, int]:
        names = {plan.kind.name for plan in plans}
        found: dict[str, int] = {}
        for name in names:
            summary = KINDS[name].summary
            await cursor.execute(
                "SELECT comment_id FROM comment WHERE comment_hash = %s "
                "AND comment_text = %s LIMIT 1",
                [serialization.comment_hash(summary), summary],
            )
            row = await cursor.fetchone()
            if row is not None:
                found[name] = row[0]

        return found

    async def _insert_missing_comments(
        self, cursor, plans: list[_Prepared], found: dict[str, int]
    ) -> None:
        missing = sorted({plan.kind.name for plan in plans} - set(found))
        if not missing:
            return

        ids = await self._insert(
            cursor,
            "comment",
            ("comment_hash", "comment_text", "comment_data"),
            [
                (
                    serialization.comment_hash(KINDS[name].summary),
                    KINDS[name].summary,
                    None,
                )
                for name in missing
            ],
        )
        found.update(dict(zip(missing, ids)))

    async def _allocate_ids(self, cursor, plans: list[_Prepared]) -> None:
        counts: dict[str, int] = {}
        for plan in plans:
            counts[plan.kind.counter_type] = counts.get(plan.kind.counter_type, 0) + 1

        for counter, count in counts.items():
            await cursor.execute(
                "INSERT INTO wb_id_counters (id_type, id_value) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE id_value = id_value + %s",
                [counter, count, count],
            )
            await cursor.execute(
                "SELECT id_value FROM wb_id_counters WHERE id_type = %s FOR UPDATE",
                [counter],
            )
            last = (await cursor.fetchone())[0]
            first = last - count + 1

            for plan, number in zip(
                [plan for plan in plans if plan.kind.counter_type == counter],
                range(first, last + 1),
            ):
                plan.entity_id = f"{plan.kind.prefix}{number}"

    # ------------------------------------------------------------------- blob

    def _blob(self, plan: _Prepared) -> str:
        entity: dict[str, Any] = {"type": plan.kind.name}
        if plan.kind.has_datatype:
            entity["datatype"] = plan.datatype
        entity["id"] = plan.entity_id
        entity["labels"] = {
            language: {"language": language, "value": value}
            for language, value in plan.labels.items()
        }
        entity["descriptions"] = {
            language: {"language": language, "value": value}
            for language, value in plan.descriptions.items()
        }
        entity["aliases"] = {
            language: [{"language": language, "value": value} for value in values]
            for language, values in plan.aliases.items()
        }
        entity["claims"] = {
            property_id: [
                self._blob_statement(plan.entity_id, statement)
                for statement in statements
            ]
            for property_id, statements in plan.claims.items()
        }
        if plan.kind.has_sitelinks:
            entity["sitelinks"] = []

        # The API writes an empty term map as an empty array, not as an object.
        for key in ("labels", "descriptions", "aliases", "claims"):
            if not entity[key]:
                entity[key] = []

        return serialization.json_blob(entity)

    def _blob_statement(self, entity_id: str, statement: dict) -> dict:
        blob: dict[str, Any] = {
            "mainsnak": self._blob_snak(statement["mainsnak"]),
            "type": "statement",
        }
        qualifiers = statement["qualifiers"]
        if qualifiers:
            blob["qualifiers"] = {
                property_id: [self._blob_snak(snak) for snak in snaks]
                for property_id, snaks in qualifiers.items()
            }
            blob["qualifiers-order"] = list(qualifiers)
        blob["id"] = serialization.statement_id(entity_id)
        blob["rank"] = statement["rank"]
        references = statement["references"]
        if references:
            blob["references"] = [
                {
                    "hash": serialization.reference_hash(
                        [
                            self._snak_hash(snak)
                            for snaks in reference.values()
                            for snak in snaks
                        ]
                    ),
                    "snaks": {
                        property_id: [self._blob_snak(snak) for snak in snaks]
                        for property_id, snaks in reference.items()
                    },
                    "snaks-order": list(reference),
                }
                for reference in references
            ]

        return blob

    @staticmethod
    def _snak_hash(snak: dict) -> str:
        return serialization.snak_hash(
            snak["property"], snak["datatype"], snak["datavalue"]["value"]
        )

    def _blob_snak(self, snak: dict) -> dict:
        datavalue = snak["datavalue"]

        return {
            "snaktype": "value",
            "property": snak["property"],
            "hash": self._snak_hash(snak),
            "datavalue": {
                "value": self._blob_value(datavalue["type"], datavalue["value"]),
                "type": datavalue["type"],
            },
        }

    @staticmethod
    def _blob_value(datavalue_type: str, value):
        if datavalue_type == "time":
            return {
                "time": value["time"],
                "timezone": value["timezone"],
                "before": value["before"],
                "after": value["after"],
                "precision": value["precision"],
                "calendarmodel": value["calendarmodel"],
            }
        if datavalue_type == "quantity":
            return {
                "amount": value["amount"],
                "unit": value["unit"],
                "upperBound": value["upperBound"],
                "lowerBound": value["lowerBound"],
            }
        if datavalue_type == "monolingualtext":
            return {"text": value["text"], "language": value["language"]}
        if datavalue_type == "globecoordinate":
            return {
                "latitude": value["latitude"],
                "longitude": value["longitude"],
                "altitude": value.get("altitude"),
                "precision": value["precision"],
                "globe": value["globe"],
            }
        if datavalue_type == "wikibase-entityid":
            entity_id = value["id"]
            return {
                "entity-type": value["entity-type"],
                "numeric-id": int(entity_id[1:]),
                "id": entity_id,
            }

        return value

    # ------------------------------------------------------------------- rows

    async def _external_links(
        self,
        cursor,
        plans: list[_Prepared],
        page_ids: list[int],
        datatypes: dict[str, str],
    ) -> None:
        rows = [
            (page_id, index, path)
            for page_id, plan in zip(page_ids, plans)
            for index, path in external_links(plan.claims, datatypes)
        ]
        if rows:
            await self._insert(
                cursor,
                "externallinks",
                ("el_from", "el_to_domain_index", "el_to_path"),
                rows,
            )

    async def _links(self, cursor, plans: list[_Prepared], page_ids: list[int]) -> None:
        targets: dict[tuple[int, str], None] = {}
        for plan in plans:
            for target in plan.link_targets:
                targets.setdefault(target, None)

        if not targets:
            return

        ids = await self._get_or_create(
            cursor,
            "linktarget",
            ("lt_namespace", "lt_title"),
            "lt_id",
            list(targets),
        )

        await self._insert(
            cursor,
            "pagelinks",
            ("pl_from", "pl_target_id", "pl_from_namespace"),
            [
                (page_id, ids[target], plan.kind.namespace)
                for page_id, plan in zip(page_ids, plans)
                for target in plan.link_targets
            ],
        )

    async def _page_props(
        self,
        cursor,
        plans: list[_Prepared],
        page_ids: list[int],
        datatypes: dict[str, str],
    ) -> None:
        rows: list[tuple] = []
        for page_id, plan in zip(page_ids, plans):
            rows.append((page_id, "wb-claims", str(len(plan.claims)), len(plan.claims)))
            if plan.kind.has_sitelinks:
                rows.append((page_id, "wb-sitelinks", "0", 0))
                identifiers = sum(
                    1
                    for property_id in plan.claims
                    if datatypes.get(property_id) == "external-id"
                )
                rows.append((page_id, "wb-identifiers", str(identifiers), identifiers))
            namespace = -plan.kind.namespace
            rows.append(
                (page_id, "unexpectedUnconnectedPage", str(namespace), namespace)
            )

        await self._insert(
            cursor,
            "page_props",
            ("pp_page", "pp_propname", "pp_value", "pp_sortkey"),
            rows,
        )

    async def _property_info(self, cursor, plans: list[_Prepared]) -> None:
        rows = [
            (
                int(plan.entity_id[1:]),
                plan.datatype,
                serialization.json_blob({"type": plan.datatype}),
            )
            for plan in plans
            if plan.kind is PROPERTY
        ]
        if rows:
            await self._insert(
                cursor,
                "wb_property_info",
                ("pi_property_id", "pi_type", "pi_info"),
                rows,
            )

    async def _write_terms(self, cursor, plans: list[_Prepared]) -> None:
        # Text rows: labels, then descriptions, then aliases.
        texts: dict[str, None] = {}
        for plan in plans:
            for value in plan.labels.values():
                texts.setdefault(value, None)
            for value in plan.descriptions.values():
                texts.setdefault(value, None)
            for values in plan.aliases.values():
                for value in values:
                    texts.setdefault(value, None)

        text_ids = await self._get_or_create(
            cursor,
            "wbt_text",
            ("wbx_text",),
            "wbx_id",
            [(text,) for text in texts],
        )

        # Text-in-language rows: per language, aliases, descriptions, labels.
        pairs: dict[tuple[str, str], None] = {}
        for plan in plans:
            languages = list(plan.labels)
            languages += [language for language in plan.descriptions if language not in languages]
            languages += [language for language in plan.aliases if language not in languages]
            for language in languages:
                for value in plan.aliases.get(language, []):
                    pairs.setdefault((value, language), None)
                if language in plan.descriptions:
                    pairs.setdefault((plan.descriptions[language], language), None)
                if language in plan.labels:
                    pairs.setdefault((plan.labels[language], language), None)

        text_in_lang_ids = await self._get_or_create(
            cursor,
            "wbt_text_in_lang",
            ("wbxl_text_id", "wbxl_language"),
            "wbxl_id",
            [(text_ids[(text,)], language) for text, language in pairs],
        )

        # Term-in-language rows: all labels, then all descriptions, then aliases.
        terms: dict[tuple[int, int], None] = {}
        for plan in plans:
            for language, value in plan.labels.items():
                terms.setdefault((LABEL, text_in_lang_ids[(text_ids[(value,)], language)]), None)
            for language, value in plan.descriptions.items():
                terms.setdefault((DESCRIPTION, text_in_lang_ids[(text_ids[(value,)], language)]), None)
            for language, values in plan.aliases.items():
                for value in values:
                    terms.setdefault((ALIAS, text_in_lang_ids[(text_ids[(value,)], language)]), None)

        term_ids = await self._get_or_create(
            cursor,
            "wbt_term_in_lang",
            ("wbtl_type_id", "wbtl_text_in_lang_id"),
            "wbtl_id",
            list(terms),
        )

        by_table: dict[str, list[tuple]] = {}
        for plan in plans:
            ordered: list[tuple[int, str, str]] = []
            ordered += [(LABEL, language, value) for language, value in plan.labels.items()]
            ordered += [
                (DESCRIPTION, language, value)
                for language, value in plan.descriptions.items()
            ]
            ordered += [
                (ALIAS, language, value)
                for language, values in plan.aliases.items()
                for value in values
            ]
            table_rows = by_table.setdefault(plan.kind.term_table, [])
            for term_type, language, value in ordered:
                table_rows.append(
                    (
                        int(plan.entity_id[1:]),
                        term_ids[(term_type, text_in_lang_ids[(text_ids[(value,)], language)])],
                    )
                )

        for table, table_rows in by_table.items():
            kind = ITEM if table == ITEM.term_table else PROPERTY
            await self._insert(
                cursor,
                table,
                (kind.term_entity_column, "wbit_term_in_lang_id" if kind is ITEM else "wbpt_term_in_lang_id"),
                table_rows,
            )

    # -------------------------------------------------------------------- sql

    async def _insert(
        self, cursor, table: str, columns: tuple[str, ...], rows: list[tuple]
    ) -> list[int]:
        """Insert rows and return the id of each, read from the first id.

        A multi-row insert reserves a block of ids on InnoDB. When the server
        increments by something other than one, each row is inserted alone.
        """
        if not rows:
            return []

        await cursor.execute("SELECT @@auto_increment_increment")
        step = (await cursor.fetchone())[0]
        ids: list[int] = []
        for chunk in _chunks(rows, CHUNK):
            if step == 1:
                await cursor.execute(
                    _insert_sql(table, columns, len(chunk)),
                    [value for row in chunk for value in row],
                )
                first = cursor.lastrowid
                ids.extend(first + index for index in range(len(chunk)))
            else:
                for row in chunk:
                    await cursor.execute(_insert_sql(table, columns, 1), list(row))
                    ids.append(cursor.lastrowid)

        return ids

    async def _get_or_create(
        self,
        cursor,
        table: str,
        key_columns: tuple[str, ...],
        id_column: str,
        keys: list[tuple],
    ) -> dict[tuple, int]:
        """Return the id of each key, inserting the ones the table lacks.

        The shared term tables are written with ``INSERT IGNORE`` and read back,
        the way MediaWiki writes them: a row that already exists writes nothing,
        and a matched upsert reports no id.
        """
        found: dict[tuple, int] = {}
        for chunk in _chunks(keys, CHUNK):
            rows = await self._select_by_keys(cursor, table, key_columns, id_column, chunk)
            found.update(rows)

        missing = [key for key in keys if key not in found]
        if missing:
            for chunk in _chunks(missing, CHUNK):
                sql = _insert_sql(table, key_columns, len(chunk)).replace(
                    "INSERT INTO", "INSERT IGNORE INTO", 1
                )
                await cursor.execute(sql, [value for key in chunk for value in key])
            for chunk in _chunks(missing, CHUNK):
                rows = await self._select_by_keys(
                    cursor, table, key_columns, id_column, chunk, lock=True
                )
                found.update(rows)

        return found

    async def _select_by_keys(
        self,
        cursor,
        table: str,
        key_columns: tuple[str, ...],
        id_column: str,
        keys: list[tuple],
        *,
        lock: bool = False,
    ) -> dict[tuple, int]:
        if len(key_columns) == 1:
            placeholders = ",".join(["%s"] * len(keys))
            where = f"{key_columns[0]} IN ({placeholders})"
            parameters = [key[0] for key in keys]
        else:
            placeholders = ",".join(["(" + ", ".join(["%s"] * len(key_columns)) + ")"] * len(keys))
            where = f"({', '.join(key_columns)}) IN ({placeholders})"
            parameters = [value for key in keys for value in key]

        await cursor.execute(
            f"SELECT {id_column}, {', '.join(key_columns)} FROM {table} "
            f"WHERE {where}" + (" FOR UPDATE" if lock else ""),
            parameters,
        )

        return {
            tuple(_text(value) for value in row[1:]): row[0]
            for row in await cursor.fetchall()
        }

    async def _update_pages(
        self, cursor, rows: list[tuple], columns: tuple[str, ...]
    ) -> None:
        """Set one column per page, for every page of the call, in one statement."""
        if not rows:
            return

        assignments = []
        parameters: list[Any] = []
        for offset, column in enumerate(columns, start=1):
            cases = " ".join("WHEN %s THEN %s" for _ in rows)
            assignments.append(f"{column} = CASE page_id {cases} END")
            for row in rows:
                parameters.extend((row[0], row[offset]))
        page_ids = [row[0] for row in rows]
        placeholders = ",".join(["%s"] * len(page_ids))
        await cursor.execute(
            f"UPDATE page SET {', '.join(assignments)} "
            f"WHERE page_id IN ({placeholders})",
            [*parameters, *page_ids],
        )


def _text(value):
    """A varbinary column comes back as bytes; the writer compares text."""
    return value.decode() if isinstance(value, bytes) else value


def _all_snaks(statement: dict):
    yield statement["mainsnak"]
    for snaks in statement["qualifiers"].values():
        yield from snaks
    for reference in statement["references"]:
        for snaks in reference.values():
            yield from snaks


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _insert_sql(table: str, columns: tuple[str, ...], count: int) -> str:
    one = "(" + ", ".join(["%s"] * len(columns)) + ")"
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES " + ", ".join(
        [one] * count
    )
