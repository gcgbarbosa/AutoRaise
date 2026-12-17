"""The links a save writes beside the page.

Wikibase extracts one target for every property named by a snak and one for every
entity a value names. The rows are ``linktarget`` (get or create) and ``pagelinks``
(one per target of the page). The order of the rows does not matter, but the two
tables do: a claim adds no table of its own.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from arw.db.constants import PROPERTY

ENTITY_URI_PREFIX = "http://www.wikidata.org/entity/"


def claim_targets(claims: dict[str, list[dict]]) -> list[tuple[int, str]]:
    """Every target page a claim names, without duplicates, in first-seen order."""
    targets: dict[tuple[int, str], None] = {}

    def add(namespace: int, title: str) -> None:
        targets.setdefault((namespace, title), None)

    for statements in claims.values():
        for statement in statements:
            for snak in _statement_snaks(statement):
                add(PROPERTY.namespace, snak["property"])
                datavalue = snak.get("datavalue") or {}
                value = datavalue.get("value")
                if not isinstance(value, dict):
                    continue
                if datavalue.get("type") == "wikibase-entityid":
                    entity_id = value["id"]
                    add(_namespace_of(entity_id), entity_id)
                elif datavalue.get("type") == "quantity":
                    unit = value.get("unit") or ""
                    if unit.startswith(ENTITY_URI_PREFIX):
                        target = unit.removeprefix(ENTITY_URI_PREFIX)
                        add(_namespace_of(target), target)

    return list(targets)


def external_links(
    claims: dict[str, list[dict]], datatypes: dict[str, str]
) -> list[tuple[str, str]]:
    """The ``externallinks`` values of the url claims of one entity."""
    links: list[tuple[str, str]] = []

    def add(url: str) -> None:
        parsed = urlsplit(url)
        host = parsed.hostname
        if not host:
            return
        index = f"{parsed.scheme}://" + ".".join(reversed(host.lower().split("."))) + "."
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        links.append((index, path))

    for statements in claims.values():
        for statement in statements:
            for snak in _statement_snaks(statement):
                if datatypes.get(snak["property"]) != "url":
                    continue
                if snak["datavalue"].get("type") == "string":
                    add(snak["datavalue"]["value"])

    return links


def _namespace_of(entity_id: str) -> int:
    return PROPERTY.namespace if entity_id.startswith("P") else 120


def _statement_snaks(statement: dict):
    yield statement["mainsnak"]
    for snaks in (statement.get("qualifiers") or {}).values():
        yield from snaks
    for reference in statement.get("references") or []:
        for snaks in reference.values():
            yield from snaks
