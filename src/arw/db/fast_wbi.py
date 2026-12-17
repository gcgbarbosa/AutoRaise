"""Write new Wikibase entities as SQL rows, one transaction per call.

The API sends a save through PHP, the hooks, the job queue and one HTTP round trip.
This writes the rows those hooks would have written. The API is the specification:
`test/api` and `test/sql` hold the same assertions, one line apart, and the binlog
capture of an API save and of a writer save must produce the same rows.

The writer is for **new entities only**. An edit has to operate on `rev_parent_id`,
`page_latest` chaining, term-store differences and edit conflicts, which is a
different problem. A claim is written with its entity, never added to one that
exists.

The rules the captures proved are in the other modules: `serialization` for the
sizes and hashes, `datavalues` for the three hashes of a claim, `entities` for the
blob, `external_links` for the link rows. What is left here is the sequence and the
transaction.

One value is not a row and not a constant: the namespaces the wiki serves its items
and properties from. The constructor reads them from the wiki's `siteinfo`
(`arw.db.namespaces`) once per process, because every write needs the answer and a
wiki that moved an entity type keeps serving the pages of the old namespace as
missing entities. The `.env` values are only the fallback for a wiki whose API
cannot be reached.

A batch is one transaction: one refused entity writes none of the call, and takes no
entity number. A caller used to one entity per call must know that. The statements
are grouped by table, so the call pays one lookup and one insert per table rather
than per entity; the rows are the same as one call per entity, but the interleaving
is not, and the sequence check of the method applies to the single-entity call.

Divergences this writer states instead of hiding, all of them checked against a
capture:

* `recentchanges` is written here, though MediaWiki writes it after the response.
  `rc_ip` comes from the request, and there is no request: it holds a maintenance
  script's address, `127.0.0.1`. `rc_patrolled` is not a request value: the writer
  reads the account's rights once and writes what the API would, `2` for an
  account with `autopatrol` and `0` without it.
* The post-send block is not reproduced: the job rows carry a request id and a root
  job signature, and MediaWiki deduplicates them by `job_sha1`. The edit counters
  (`user.user_editcount`, `site_stats`) are left to the wiki.
* Hooks, the parser cache, the change table, extension notifications and each
  extension that listens to `PageContentSave` see nothing.
* A property is written with the datatype it is given. The list of datatypes the
  instance offers lives in `LocalSettings.php`, not in the tables, so the writer
  cannot check it; the API refuses a create for one it does not know.
"""

import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache

import asyncmy
import pymysql
from loguru import logger

from arw.db import constants, entities, errors, external_links
from arw.db import namespaces as namespace_config
from arw.db.constants import ITEM, PROPERTY, EntityKind
from arw.db.namespaces import Namespaces
from arw.db.serialization import (
    base36_sha1,
    php_json_encode,
    php_serialize,
    signed_crc32,
)
from arw.settings import Settings
from arw.settings import settings as default_settings

# A multi-row statement stays well inside the default `max_allowed_packet`, and the
# ids of one statement stay consecutive, which is what reading only its first id
# depends on.
CHUNK = 200


@dataclass
class Pending:
    """One entity between its id and its rows."""

    entity: entities.Entity
    number: int
    page_id: int = 0
    revision_id: int = 0
    text_id: int = 0
    content_id: int = 0
    log_id: int = 0
    blob: str = ""
    size: int = 0
    sha1: str = ""
    comment_id: int = 0
    timestamp: str = ""
    targets: list[tuple[int, str]] = field(default_factory=list)

    @property
    def kind(self) -> EntityKind:
        return self.entity.kind

    @property
    def id(self) -> str:
        return f"{self.kind.prefix}{self.number}"

    @property
    def title(self) -> str:
        return self.id


def _canonical_username(name: str) -> str:
    """MediaWiki capitalizes the first letter of an account name.

    A configuration value of `admin` is `Admin` in the `actor` table, and an
    underscore is a space there, as it is on a wiki page.
    """
    spaced = name.replace("_", " ").strip()

    return spaced[:1].upper() + spaced[1:]


@lru_cache(maxsize=4)
def _preflight(
    host: str, port: int, user: str, password: str, database: str, account: str
) -> tuple[int, int]:
    """The account's `actor_id` and `user_id`, read once so a wrong login fails early.

    Read at construction so an account with no actor row, a wrong database name or an
    unreachable server raises before the caller has built a batch, and the write
    reuses the ids instead of looking them up again. `slot_roles` is read too: a
    schema without it is not one this writer can write, and the row the write needs
    is the one this read proves exists.

    The cache key is the connection and the account, password included: two writers
    that name different credentials must not share one answer.
    """
    connection = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT actor_id, actor_user FROM `actor` WHERE actor_name = %s",
                (_canonical_username(account),),
            )
            row = cursor.fetchone()
            if row is None or row[1] is None:
                raise ValueError(
                    f"the account {account!r} has no actor row with a user: "
                    "the login and the writer must name the same account"
                )

            cursor.execute("SELECT role_id FROM `slot_roles` WHERE role_name = %s", ("main",))
            cursor.fetchone()

            return int(row[0]), int(row[1])
    finally:
        connection.close()


@lru_cache(maxsize=1)
def _autopatrol() -> bool:
    """Whether the configured account may autopatrol, so `rc_patrolled` matches.

    MediaWiki marks a save autopatrolled when the account holds the right, and
    `Special:RecentChanges` shows `!` for one that does not. The rights read is an
    API call; if it fails the writer keeps the unpatrolled value and says so, since
    the flag is cosmetic and must not stop a write.
    """
    from arw.authenticator import WikibaseAuthenticator

    try:
        rights = WikibaseAuthenticator.rights()
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        logger.warning(
            f"the account's rights could not be read ({error}); "
            "writing rc_patrolled as unpatrolled"
        )

        return False

    return "autopatrol" in rights


def _text(value) -> str:
    """A column that arrives as bytes, decoded: text columns hold UTF-8."""
    return value.decode() if isinstance(value, bytes) else str(value)


class FastWbi:
    """The writer. `write` takes the entity JSON that `get_json()` builds."""

    def __init__(
        self, database: Settings | None = None, namespaces: Namespaces | None = None
    ):
        self.settings = database or default_settings
        constants.configure(namespaces or namespace_config.resolve())
        self._actor_id, self._user_id = _preflight(
            self.settings.db_host,
            self.settings.db_port,
            self.settings.db_user,
            self.settings.db_password,
            self.settings.db_name,
            self.settings.wikibase_username,
        )
        self._autopatrol = _autopatrol()
        self._increment = 1
        self._role_id = 0
        self._content_models: dict[str, int] = {}

    async def write(self, data: dict | list[dict]) -> str | list[str]:
        """Write one entity or a list of them, and return the new id or ids.

        The whole call is one transaction. A refusal raises before the term rows and
        the entity rows are written; the counter move of the call is rolled back
        with them, so no entity number is taken.
        """
        single = isinstance(data, dict)
        batch = [data] if single else list(data)
        entity_list = [entities.parse(item) for item in batch]

        if not entity_list:
            return []

        ids = await self._write(entity_list)

        return ids[0] if single else ids

    async def _write(self, entity_list: list[entities.Entity]) -> list[str]:
        connection = await asyncmy.connect(
            host=self.settings.db_host,
            port=self.settings.db_port,
            user=self.settings.db_user,
            password=self.settings.db_password,
            db=self.settings.db_name,
            charset="utf8mb4",
            autocommit=False,
        )

        try:
            async with connection.cursor() as cursor:
                await cursor.execute("SELECT @@auto_increment_increment")
                self._increment = int((await cursor.fetchone())[0])
                await self._resolve_content_models(cursor, {item.kind for item in entity_list})
                await self._resolve_slot_role(cursor)

                datatypes = await self._property_datatypes(cursor, entity_list)
                self._check_claims(entity_list, datatypes)
                await self._check_entities_exist(cursor, entity_list)

                pending = await self._allocate(cursor, entity_list)
                await self._check_terms(cursor, pending)

                now = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
                for item in pending:
                    self._prepare(item, now)
                    logger.debug(f"{item.id}: {item.size} bytes, sha1 {item.sha1}")

                await self._write_pages(cursor, pending)
                await self._write_comments(cursor, pending)
                await self._write_revisions(cursor, pending)
                await self._write_texts(cursor, pending)
                await self._write_contents(cursor, pending)
                await self._write_slots(cursor, pending)
                await self._update_pages(cursor, pending)
                await self._write_logs(cursor, pending)
                await self._write_watchlist(cursor, pending)
                await self._write_links(cursor, pending)
                await self._write_page_props(cursor, pending, datatypes)
                await self._touch_pages(cursor, pending)
                await self._write_property_info(cursor, pending)
                await self._write_terms(cursor, pending)
                await self._write_recent_changes(cursor, pending)

            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
        finally:
            connection.close()

        return [item.id for item in pending]

    # --- the facts the rows need from the wiki -------------------------------------

    async def _resolve_content_models(self, cursor, kinds: set[EntityKind]) -> None:
        """`content_models` ids by name. The API ensures the row exists; so does this."""
        names = {kind.content_model for kind in kinds}
        placeholders = ", ".join(["%s"] * len(names))
        await cursor.execute(
            f"SELECT model_name, model_id FROM `content_models` WHERE model_name IN ({placeholders})",
            tuple(names),
        )
        for name, model_id in await cursor.fetchall():
            self._content_models[_text(name)] = int(model_id)

        for name in sorted(names - set(self._content_models)):
            logger.warning(f"content_models held no row for {name}; adding it")
            await cursor.execute("INSERT INTO `content_models` (model_name) VALUES (%s)", (name,))
            self._content_models[name] = int(cursor.lastrowid)

    async def _resolve_slot_role(self, cursor) -> None:
        """The `main` slot role, which every revision of an entity uses."""
        await cursor.execute("SELECT role_id FROM `slot_roles` WHERE role_name = %s", ("main",))
        row = await cursor.fetchone()
        if row is None:
            logger.warning("slot_roles held no `main` role; adding it")
            await cursor.execute("INSERT INTO `slot_roles` (role_name) VALUES (%s)", ("main",))
            row = (cursor.lastrowid,)

        self._role_id = int(row[0])

    async def _property_datatypes(
        self, cursor, entity_list: list[entities.Entity]
    ) -> dict[str, str]:
        """The datatype of every property a claim names, from `wb_property_info`.

        That row lands in a deferred update, a few milliseconds behind the response
        of a property create. A property written through this writer is on disk
        before the transaction commits, so its row is there for the next call.
        """
        property_ids = sorted(
            {
                snak["property"]
                for item in entity_list
                for statements in item.claims.values()
                for snak in _snaks_of(statements)
            }
        )
        if not property_ids:
            return {}

        numbers = [int(property_id[1:]) for property_id in property_ids]
        placeholders = ", ".join(["%s"] * len(numbers))
        await cursor.execute(
            f"SELECT pi_property_id, pi_type FROM `{constants.PROPERTY_INFO_TABLE}` "
            f"WHERE pi_property_id IN ({placeholders})",
            tuple(numbers),
        )

        return {f"P{number}": _text(datatype) for number, datatype in await cursor.fetchall()}

    def _check_claims(
        self, entity_list: list[entities.Entity], datatypes: dict[str, str]
    ) -> None:
        """Refuse a claim the API would refuse, with the API's own message.

        Every snak is checked against its **own** property: a qualifier and the snaks
        of a reference name properties of their own, so a reference to a time on a
        time property is correct inside a claim on a string property.
        """
        for item in entity_list:
            for statements in item.claims.values():
                for snak in _snaks_of(statements):
                    property_id = snak["property"]
                    datatype = datatypes.get(property_id)
                    if datatype is None:
                        raise errors.no_such_property(property_id)

                    if datatype in constants.REFUSED_CLAIM_DATATYPES:
                        raise ValueError(
                            f"a snak on {property_id}, a {datatype} property, writes a link row "
                            "beside the page (externallinks or imagelinks), and this writer has "
                            "no capture of it; refuse it or capture it first"
                        )
                    if datatype in constants.UNWRITABLE_CLAIM_DATATYPES:
                        raise ValueError(
                            f"a snak on {property_id} carries a {datatype} datavalue, which this "
                            "writer does not reproduce"
                        )

                    expected = constants.DATATYPE_DATAVALUE[datatype]
                    held = snak["datavalue"]["type"]
                    if held != expected:
                        raise errors.bad_value_type(held, expected)
                    if expected == "wikibase-entityid":
                        wanted = datatype.removeprefix("wikibase-")
                        if snak["datavalue"]["value"]["entity-type"] != wanted:
                            raise errors.bad_value_type(
                                snak["datavalue"]["value"]["entity-type"], wanted
                            )

    async def _check_entities_exist(self, cursor, entity_list: list[entities.Entity]) -> None:
        """An entity a value names must exist, and the API names the one it does not."""
        named: dict[str, str] = {}
        for item in entity_list:
            for statements in item.claims.values():
                for snak in _snaks_of(statements):
                    datavalue = snak["datavalue"]
                    if datavalue["type"] == "wikibase-entityid":
                        value = datavalue["value"]
                        named[value["id"]] = value["entity-type"]

        if not named:
            return

        rows = []
        for entity_id, entity_type in named.items():
            kind = ITEM if entity_type == "item" else PROPERTY
            rows.append((kind.namespace, entity_id))

        placeholders = ", ".join(["(%s, %s)"] * len(rows))
        await cursor.execute(
            f"SELECT page_namespace, page_title FROM `page` "
            f"WHERE (page_namespace, page_title) IN ({placeholders})",
            [value for row in rows for value in row],
        )
        found = {_text(title): int(namespace) for namespace, title in await cursor.fetchall()}

        for entity_id, entity_type in sorted(named.items()):
            kind = ITEM if entity_type == "item" else PROPERTY
            if found.get(entity_id) != kind.namespace:
                raise errors.no_such_entity(entity_type, entity_id)

    # --- the term guards the API makes ---------------------------------------------

    async def _check_terms(self, cursor, pending: list[Pending]) -> None:
        """Refuse the term clashes the API refuses.

        An item keeps the label-and-description pair unique per language; a
        property keeps its label unique per language, whatever the description. An
        item with a label and no description is not checked: the pair check has
        nothing to pair, and this wiki accepted two such items.

        An entity also clashes with an earlier entity of the same call, so the
        entities are walked in input order. The earlier one has an id by now, and a
        refusal rolls the whole call back, counter included.
        """
        seen_item: dict[tuple[str, str, str], str] = {}
        seen_property: dict[tuple[str, str], str] = {}

        for item in pending:
            if item.kind is ITEM:
                for language, label in item.entity.labels.items():
                    description = item.entity.descriptions.get(language)
                    if description is None:
                        continue
                    held = seen_item.get((language, label, description))
                    if held is not None:
                        raise errors.label_with_description_conflict(label, language, held)
                    seen_item[(language, label, description)] = item.id
            else:
                for language, label in item.entity.labels.items():
                    held = seen_property.get((language, label))
                    if held is not None:
                        raise errors.label_conflict(label, language, held)
                    seen_property[(language, label)] = item.id

        existing = await self._existing_terms(cursor, pending)
        for item in pending:
            for language, label in item.entity.labels.items():
                if item.kind is ITEM:
                    description = item.entity.descriptions.get(language)
                    if description is None:
                        continue
                    held = existing.get((ITEM.name, language, label, description))
                    if held is not None:
                        raise errors.label_with_description_conflict(label, language, held)
                else:
                    held = existing.get((PROPERTY.name, language, label, None))
                    if held is not None:
                        raise errors.label_conflict(label, language, held)

    async def _existing_terms(
        self, cursor, pending: list[Pending]
    ) -> dict[tuple[str, str, str, str | None], str]:
        """The entities of the wiki that already carry one of these terms."""
        found: dict[tuple[str, str, str, str | None], str] = {}

        for kind in (ITEM, PROPERTY):
            languages: dict[str, set[str]] = {}
            for item in pending:
                if item.kind is not kind:
                    continue
                for language, label in item.entity.labels.items():
                    if kind is ITEM and item.entity.descriptions.get(language) is None:
                        continue
                    languages.setdefault(language, set()).add(label)

            if not languages:
                continue

            term = kind.term_table
            entity_column = kind.term_entity_column
            term_column = kind.term_in_lang_column

            for language, labels in sorted(languages.items()):
                placeholders = ", ".join(["%s"] * len(labels))
                label_join = f"""
                      FROM `{term}` AS label_terms
                      JOIN `{constants.TERM_IN_LANG_TABLE}` AS label_term
                        ON label_term.{constants.TERM_IN_LANG_ID_COLUMN} = label_terms.{term_column}
                      JOIN `{constants.TEXT_IN_LANG_TABLE}` AS label_lang
                        ON label_lang.{constants.TEXT_IN_LANG_ID_COLUMN} = label_term.{constants.TERM_IN_LANG_TEXT_IN_LANG_ID}
                      JOIN `{constants.TEXT_TABLE}` AS label_text
                        ON label_text.{constants.TEXT_ID_COLUMN} = label_lang.{constants.TEXT_IN_LANG_TEXT_ID}
                """
                conditions = (
                    f"label_term.{constants.TERM_IN_LANG_TYPE} = %s "
                    f"AND label_lang.{constants.TEXT_IN_LANG_LANGUAGE} = %s "
                    f"AND label_text.{constants.TEXT_COLUMN} IN ({placeholders})"
                )
                arguments: list = [constants.LABEL, language, *sorted(labels)]

                if kind is ITEM:
                    query = (
                        f"SELECT label_text.{constants.TEXT_COLUMN}, "
                        f"description_text.{constants.TEXT_COLUMN}, label_terms.{entity_column}"
                        f"{label_join}"
                        f"  JOIN `{term}` AS description_terms"
                        f"    ON description_terms.{entity_column} = label_terms.{entity_column}"
                        f"  JOIN `{constants.TERM_IN_LANG_TABLE}` AS description_term"
                        f"    ON description_term.{constants.TERM_IN_LANG_ID_COLUMN} = "
                        f"description_terms.{term_column}"
                        f"  JOIN `{constants.TEXT_IN_LANG_TABLE}` AS description_lang"
                        f"    ON description_lang.{constants.TEXT_IN_LANG_ID_COLUMN} = "
                        f"description_term.{constants.TERM_IN_LANG_TEXT_IN_LANG_ID}"
                        f"  JOIN `{constants.TEXT_TABLE}` AS description_text"
                        f"    ON description_text.{constants.TEXT_ID_COLUMN} = "
                        f"description_lang.{constants.TEXT_IN_LANG_TEXT_ID}"
                        f" WHERE {conditions}"
                        f"   AND description_term.{constants.TERM_IN_LANG_TYPE} = %s"
                        f"   AND description_lang.{constants.TEXT_IN_LANG_LANGUAGE} = %s"
                    )
                    arguments += [constants.DESCRIPTION, language]
                else:
                    query = (
                        f"SELECT label_text.{constants.TEXT_COLUMN}, label_terms.{entity_column}"
                        f"{label_join}"
                        f" WHERE {conditions}"
                    )

                await cursor.execute(query, tuple(arguments))
                for row in await cursor.fetchall():
                    label = _text(row[0])
                    number = int(row[-1])
                    description = _text(row[1]) if kind is ITEM else None
                    found[(kind.name, language, label, description)] = (
                        f"{kind.prefix}{number}"
                    )

        return found

    # --- the ids -------------------------------------------------------------------

    async def _allocate(self, cursor, entity_list: list[entities.Entity]) -> list[Pending]:
        """Move each counter by the number of entities of its type, and read it back.

        The counter moves before an entity id can appear in a blob, a page, or a
        statement id. `wb_id_counters` has no auto-increment column, so the new value
        comes from a `SELECT` and not from `lastrowid`.
        """
        counts: dict[str, int] = {}
        for item in entity_list:
            counts[item.kind.counter_type] = counts.get(item.kind.counter_type, 0) + 1

        highest: dict[str, int] = {}
        for counter_type, count in sorted(counts.items()):
            await cursor.execute(
                f"INSERT INTO `{constants.COUNTER_TABLE}` (id_type, id_value) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE id_value = id_value + %s",
                (counter_type, count, count),
            )
            await cursor.execute(
                f"SELECT id_value FROM `{constants.COUNTER_TABLE}` WHERE id_type = %s",
                (counter_type,),
            )
            highest[counter_type] = int((await cursor.fetchone())[0])

        pending = []
        taken: dict[str, int] = {}
        for item in entity_list:
            counter = item.kind.counter_type
            first = highest[counter] - counts[counter] + 1
            number = first + taken.get(counter, 0)
            taken[counter] = taken.get(counter, 0) + 1
            pending.append(Pending(entity=item, number=number))

        return pending

    def _prepare(self, item: Pending, now: str) -> None:
        """The values that come from the id and the blob, computed before any `INSERT`."""
        item.timestamp = now
        item.blob = item.entity.text(item.id)
        item.size = item.entity.size(item.id)
        item.sha1 = base36_sha1(item.blob)
        item.targets = external_links.link_targets(item.entity.claims)

    # --- the rows, in the order the capture writes them ----------------------------

    async def _insert(
        self, cursor, table: str, columns: tuple[str, ...], rows: list[tuple]
    ) -> list[int]:
        """Insert rows and return their auto-increment ids.

        One statement carries up to `CHUNK` rows, and its first id is reported. The
        ids that follow are consecutive only if `auto_increment_increment` is 1, so
        a server with another value gets one statement per row.
        """
        if not rows:
            return []

        identifiers: list[int] = []
        names = ", ".join(f"`{column}`" for column in columns)
        placeholders = "(" + ", ".join(["%s"] * len(columns)) + ")"

        if self._increment != 1:
            statement = f"INSERT INTO `{table}` ({names}) VALUES {placeholders}"
            for row in rows:
                await cursor.execute(statement, row)
                identifiers.append(int(cursor.lastrowid))

            return identifiers

        for start in range(0, len(rows), CHUNK):
            chunk = rows[start : start + CHUNK]
            statement = (
                f"INSERT INTO `{table}` ({names}) VALUES "
                + ", ".join([placeholders] * len(chunk))
            )
            await cursor.execute(statement, [value for row in chunk for value in row])
            first = int(cursor.lastrowid)
            identifiers.extend(range(first, first + len(chunk)))

        return identifiers

    async def _write_pages(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (
                item.kind.namespace,
                item.title,
                0,
                1,
                random.random(),
                item.timestamp,
                None,
                0,
                0,
                None,
                None,
            )
            for item in pending
        ]
        ids = await self._insert(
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
            rows,
        )
        for item, page_id in zip(pending, ids):
            item.page_id = page_id

    async def _write_comments(self, cursor, pending: list[Pending]) -> None:
        """The create summary, get-or-create.

        The comment store's hash index is not unique, so it selects and then
        inserts, which is what `CommentStore` does.
        """
        summaries = {item.kind.summary for item in pending}
        placeholders = ", ".join(["%s"] * len(summaries))
        await cursor.execute(
            f"SELECT comment_id, comment_text, comment_hash FROM `comment` "
            f"WHERE comment_text IN ({placeholders})",
            tuple(summaries),
        )
        known: dict[str, int] = {}
        for comment_id, text, hash_value in await cursor.fetchall():
            text = _text(text)
            if int(hash_value) == signed_crc32(text):
                known.setdefault(text, int(comment_id))

        for summary in sorted(summaries - set(known)):
            await cursor.execute(
                "INSERT INTO `comment` (comment_hash, comment_text, comment_data) "
                "VALUES (%s, %s, %s)",
                (signed_crc32(summary), summary, None),
            )
            known[summary] = int(cursor.lastrowid)

        for item in pending:
            item.comment_id = known[item.kind.summary]

    async def _write_revisions(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (
                item.page_id,
                item.comment_id,
                self._actor_id,
                item.timestamp,
                0,
                0,
                item.size,
                0,
                item.sha1,
            )
            for item in pending
        ]
        ids = await self._insert(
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
        for item, revision_id in zip(pending, ids):
            item.revision_id = revision_id

    async def _write_texts(self, cursor, pending: list[Pending]) -> None:
        rows = [(item.blob, "utf-8") for item in pending]
        ids = await self._insert(cursor, "text", ("old_text", "old_flags"), rows)
        for item, text_id in zip(pending, ids):
            item.text_id = text_id

    async def _write_contents(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (
                item.size,
                item.sha1,
                self._content_models[item.kind.content_model],
                f"tt:{item.text_id}",
            )
            for item in pending
        ]
        ids = await self._insert(
            cursor,
            "content",
            ("content_size", "content_sha1", "content_model", "content_address"),
            rows,
        )
        for item, content_id in zip(pending, ids):
            item.content_id = content_id

    async def _write_slots(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (item.revision_id, self._role_id, item.content_id, item.revision_id)
            for item in pending
        ]
        await self._insert(
            cursor,
            "slots",
            ("slot_revision_id", "slot_role_id", "slot_content_id", "slot_origin"),
            rows,
        )

    async def _update_pages(self, cursor, pending: list[Pending]) -> None:
        """Point each page at its revision, its length and its content model.

        One statement for the call: the values differ per page, so each column is a
        `CASE` over the page id.
        """
        cases = {
            "page_latest": [(item.page_id, item.revision_id) for item in pending],
            "page_len": [(item.page_id, item.size) for item in pending],
            "page_content_model": [(item.page_id, item.kind.content_model) for item in pending],
        }
        assignments = []
        arguments: list = []
        for column, pairs in cases.items():
            whens = " ".join("WHEN %s THEN %s" for _ in pairs)
            assignments.append(f"`{column}` = CASE page_id {whens} END")
            for page_id, value in pairs:
                arguments.extend((page_id, value))

        page_ids = [item.page_id for item in pending]
        placeholders = ", ".join(["%s"] * len(page_ids))
        await cursor.execute(
            f"UPDATE `page` SET {', '.join(assignments)} WHERE page_id IN ({placeholders})",
            (*arguments, *page_ids),
        )

    async def _write_logs(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (
                "create",
                "create",
                item.timestamp,
                self._actor_id,
                item.kind.namespace,
                item.title,
                item.page_id,
                item.comment_id,
                php_serialize({"associated_rev_id": item.revision_id}),
                0,
            )
            for item in pending
        ]
        ids = await self._insert(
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
            rows,
        )
        for item, log_id in zip(pending, ids):
            item.log_id = log_id

        search_rows = [
            ("associated_rev_id", str(item.revision_id), item.log_id) for item in pending
        ]
        await self._insert(
            cursor, "log_search", ("ls_field", "ls_value", "ls_log_id"), search_rows
        )

    async def _write_watchlist(self, cursor, pending: list[Pending]) -> None:
        """The page lands on the creator's watchlist, as the wiki's preference does.

        `watchcreations` is on by default, which is why a capture of a create holds
        two rows: the page and its talk page.
        """
        rows = []
        for item in pending:
            for namespace in (item.kind.namespace, item.kind.talk_namespace):
                rows.append((self._user_id, namespace, item.title, None))

        await self._insert(
            cursor,
            "watchlist",
            ("wl_user", "wl_namespace", "wl_title", "wl_notificationtimestamp"),
            rows,
        )

    async def _write_links(self, cursor, pending: list[Pending]) -> None:
        """The link rows beside the page: one target and one link per distinct page.

        A target that another page already links to writes no `linktarget` row, so
        the table is read first, the missing rows are inserted with `INSERT IGNORE`
        (MediaWiki's own statement), and the ids are read back by the unique key.
        """
        targets = sorted({target for item in pending for target in item.targets})
        if not targets:
            return

        placeholders = ", ".join(["(%s, %s)"] * len(targets))
        values = [value for target in targets for value in target]
        await cursor.execute(
            f"SELECT lt_id, lt_namespace, lt_title FROM `linktarget` "
            f"WHERE (lt_namespace, lt_title) IN ({placeholders}) FOR UPDATE",
            values,
        )
        ids = {
            (int(namespace), _text(title)): int(lt_id)
            for lt_id, namespace, title in await cursor.fetchall()
        }

        missing = [target for target in targets if target not in ids]
        if missing:
            insert = ", ".join(["(%s, %s)"] * len(missing))
            await cursor.execute(
                f"INSERT IGNORE INTO `linktarget` (lt_namespace, lt_title) VALUES {insert}",
                [value for target in missing for value in target],
            )
            await cursor.execute(
                f"SELECT lt_id, lt_namespace, lt_title FROM `linktarget` "
                f"WHERE (lt_namespace, lt_title) IN ({placeholders})",
                values,
            )
            ids = {
                (int(namespace), _text(title)): int(lt_id)
                for lt_id, namespace, title in await cursor.fetchall()
            }

        rows = [
            (item.page_id, ids[target], item.kind.namespace)
            for item in pending
            for target in item.targets
        ]
        await self._insert(
            cursor, "pagelinks", ("pl_from", "pl_target_id", "pl_from_namespace"), rows
        )

    async def _write_page_props(
        self, cursor, pending: list[Pending], datatypes: dict[str, str]
    ) -> None:
        rows = []
        for item in pending:
            identifiers = sum(
                1
                for property_id, statements in item.entity.claims.items()
                if datatypes.get(property_id) == "external-id"
                for _ in statements
            )
            values = {
                "claims": item.entity.statement_count(),
                "sitelinks": len(item.entity.sitelinks),
                "identifiers": identifiers,
                "unconnected": -item.kind.namespace,
            }
            for name, source in item.kind.page_props:
                value = values[source]
                rows.append((item.page_id, name, str(value), value))

        await self._insert(
            cursor, "page_props", ("pp_page", "pp_propname", "pp_value", "pp_sortkey"), rows
        )

    async def _touch_pages(self, cursor, pending: list[Pending]) -> None:
        page_ids = [item.page_id for item in pending]
        placeholders = ", ".join(["%s"] * len(page_ids))
        await cursor.execute(
            f"UPDATE `page` SET page_links_updated = %s WHERE page_id IN ({placeholders})",
            (pending[0].timestamp, *page_ids),
        )

    async def _write_property_info(self, cursor, pending: list[Pending]) -> None:
        rows = [
            (item.number, item.entity.datatype, php_json_encode({"type": item.entity.datatype}))
            for item in pending
            if item.kind is PROPERTY
        ]
        await self._insert(
            cursor,
            constants.PROPERTY_INFO_TABLE,
            ("pi_property_id", "pi_type", "pi_info"),
            rows,
        )

    async def _write_terms(self, cursor, pending: list[Pending]) -> None:
        """The term store: three get-or-create levels, then the entity's terms.

        `wbt_text`, `wbt_text_in_lang` and `wbt_term_in_lang` are shared by every
        entity of the wiki, so each level is written with the upsert idiom and then
        read back by its unique key: an upsert that matched a row reports no id.
        """
        terms: list[tuple[int, str, str]] = []
        for item in pending:
            terms.extend(item.entity.terms)
        if not terms:
            return

        texts = sorted({text for _, _, text in terms})
        await self._upsert_texts(cursor, texts)
        text_ids = await self._text_ids(cursor, texts)
        by_id = {text_id: text for text, text_id in text_ids.items()}

        pairs = sorted({(language, text) for _, language, text in terms})
        await self._upsert_text_in_lang(cursor, text_ids, pairs)
        text_in_lang_ids = await self._text_in_lang_ids(cursor, text_ids, pairs, by_id)

        term_pairs = sorted({(kind, language, text) for kind, language, text in terms})
        await self._upsert_term_in_lang(cursor, text_in_lang_ids, term_pairs)
        term_ids = await self._term_in_lang_ids(cursor, text_in_lang_ids, term_pairs)

        for kind in (ITEM, PROPERTY):
            rows = []
            for item in pending:
                if item.kind is not kind:
                    continue
                seen = set()
                for term_kind, language, text in item.entity.terms:
                    term_id = term_ids[(term_kind, language, text)]
                    if (item.number, term_id) in seen:
                        continue
                    seen.add((item.number, term_id))
                    rows.append((item.number, term_id))

            await self._insert(
                cursor,
                kind.term_table,
                (kind.term_entity_column, kind.term_in_lang_column),
                rows,
            )

    async def _upsert_texts(self, cursor, texts: list[str]) -> None:
        for start in range(0, len(texts), CHUNK):
            chunk = texts[start : start + CHUNK]
            placeholders = ", ".join(["(%s)"] * len(chunk))
            await cursor.execute(
                f"INSERT INTO `{constants.TEXT_TABLE}` ({constants.TEXT_COLUMN}) "
                f"VALUES {placeholders} ON DUPLICATE KEY UPDATE "
                f"{constants.TEXT_ID_COLUMN} = LAST_INSERT_ID({constants.TEXT_ID_COLUMN})",
                tuple(chunk),
            )

    async def _text_ids(self, cursor, texts: list[str]) -> dict[str, int]:
        found: dict[str, int] = {}
        for start in range(0, len(texts), CHUNK):
            chunk = texts[start : start + CHUNK]
            placeholders = ", ".join(["%s"] * len(chunk))
            await cursor.execute(
                f"SELECT {constants.TEXT_ID_COLUMN}, {constants.TEXT_COLUMN} "
                f"FROM `{constants.TEXT_TABLE}` "
                f"WHERE {constants.TEXT_COLUMN} IN ({placeholders})",
                tuple(chunk),
            )
            for text_id, text in await cursor.fetchall():
                found[_text(text)] = int(text_id)

        return found

    async def _upsert_text_in_lang(
        self, cursor, text_ids: dict[str, int], pairs: list[tuple[str, str]]
    ) -> None:
        rows = [(text_ids[text], language) for language, text in pairs]
        for start in range(0, len(rows), CHUNK):
            chunk = rows[start : start + CHUNK]
            placeholders = ", ".join(["(%s, %s)"] * len(chunk))
            await cursor.execute(
                f"INSERT INTO `{constants.TEXT_IN_LANG_TABLE}` "
                f"({constants.TEXT_IN_LANG_TEXT_ID}, {constants.TEXT_IN_LANG_LANGUAGE}) "
                f"VALUES {placeholders} ON DUPLICATE KEY UPDATE "
                f"{constants.TEXT_IN_LANG_ID_COLUMN} = "
                f"LAST_INSERT_ID({constants.TEXT_IN_LANG_ID_COLUMN})",
                [value for row in chunk for value in row],
            )

    async def _text_in_lang_ids(
        self,
        cursor,
        text_ids: dict[str, int],
        pairs: list[tuple[str, str]],
        by_id: dict[int, str],
    ) -> dict[tuple[str, str], int]:
        found: dict[tuple[str, str], int] = {}
        rows = [(text_ids[text], language) for language, text in pairs]
        for start in range(0, len(rows), CHUNK):
            chunk = rows[start : start + CHUNK]
            placeholders = ", ".join(["(%s, %s)"] * len(chunk))
            await cursor.execute(
                f"SELECT {constants.TEXT_IN_LANG_ID_COLUMN}, {constants.TEXT_IN_LANG_TEXT_ID}, "
                f"{constants.TEXT_IN_LANG_LANGUAGE} FROM `{constants.TEXT_IN_LANG_TABLE}` "
                f"WHERE ({constants.TEXT_IN_LANG_TEXT_ID}, {constants.TEXT_IN_LANG_LANGUAGE}) "
                f"IN ({placeholders})",
                [value for row in chunk for value in row],
            )
            for text_in_lang_id, text_id, language in await cursor.fetchall():
                found[(_text(language), by_id[int(text_id)])] = int(text_in_lang_id)

        return found

    async def _upsert_term_in_lang(
        self,
        cursor,
        text_in_lang_ids: dict[tuple[str, str], int],
        term_pairs: list[tuple[int, str, str]],
    ) -> None:
        rows = [(text_in_lang_ids[(language, text)], kind) for kind, language, text in term_pairs]
        for start in range(0, len(rows), CHUNK):
            chunk = rows[start : start + CHUNK]
            placeholders = ", ".join(["(%s, %s)"] * len(chunk))
            await cursor.execute(
                f"INSERT INTO `{constants.TERM_IN_LANG_TABLE}` "
                f"({constants.TERM_IN_LANG_TEXT_IN_LANG_ID}, {constants.TERM_IN_LANG_TYPE}) "
                f"VALUES {placeholders} ON DUPLICATE KEY UPDATE "
                f"{constants.TERM_IN_LANG_ID_COLUMN} = "
                f"LAST_INSERT_ID({constants.TERM_IN_LANG_ID_COLUMN})",
                [value for row in chunk for value in row],
            )

    async def _term_in_lang_ids(
        self,
        cursor,
        text_in_lang_ids: dict[tuple[str, str], int],
        term_pairs: list[tuple[int, str, str]],
    ) -> dict[tuple[int, str, str], int]:
        pairs = sorted(
            {(text_in_lang_ids[(language, text)], kind) for kind, language, text in term_pairs}
        )
        known: dict[tuple[int, int], int] = {}
        for start in range(0, len(pairs), CHUNK):
            chunk = pairs[start : start + CHUNK]
            placeholders = ", ".join(["(%s, %s)"] * len(chunk))
            await cursor.execute(
                f"SELECT {constants.TERM_IN_LANG_ID_COLUMN}, "
                f"{constants.TERM_IN_LANG_TEXT_IN_LANG_ID}, {constants.TERM_IN_LANG_TYPE} "
                f"FROM `{constants.TERM_IN_LANG_TABLE}` "
                f"WHERE ({constants.TERM_IN_LANG_TEXT_IN_LANG_ID}, "
                f"{constants.TERM_IN_LANG_TYPE}) IN ({placeholders})",
                [value for pair in chunk for value in pair],
            )
            for term_id, text_in_lang_id, kind in await cursor.fetchall():
                known[(int(text_in_lang_id), int(kind))] = int(term_id)

        return {
            (kind, language, text): known[(text_in_lang_ids[(language, text)], kind)]
            for kind, language, text in term_pairs
        }

    async def _write_recent_changes(self, cursor, pending: list[Pending]) -> None:
        """The row Special:RecentChanges reads. The API writes it after the response.

        `rc_ip` is the request value; with no request it holds a maintenance
        script's address. `rc_patrolled` mirrors the account's `autopatrol` right,
        so a writer-created page carries no `!` marker on a wiki where the API's own
        saves carry none.
        """
        rows = [
            (
                item.timestamp,
                self._actor_id,
                item.kind.namespace,
                item.title,
                item.comment_id,
                0,
                0,
                1,
                item.page_id,
                item.revision_id,
                0,
                1,
                "mw.new",
                constants.RC_PATROLLED_AUTO if self._autopatrol else constants.RC_PATROLLED_NONE,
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
        ]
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
            rows,
        )


def _snaks_of(statements: list[dict]) -> list[dict]:
    """Every snak of a statement: main, qualifiers, and each reference."""
    snaks = []
    for statement in statements:
        snaks.append(statement["mainsnak"])
        for group in statement["qualifiers"].values():
            snaks.extend(group)
        for reference in statement["references"]:
            for group in reference["snaks"].values():
                snaks.extend(group)

    return snaks
