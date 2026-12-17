"""The link rows a claim writes beside its page.

An item with claims gets one `linktarget` row and one `pagelinks` row per distinct
target page, and the targets are not only the claims' properties. Every snak in the
statement names a page: the main snak, each qualifier, each reference snak. An
entity-valued datavalue names the entity itself. In the capture that proved this, an
item with four claims wrote six link rows: five properties and the item one of them
points at.

The target rows are get-or-create rows, not inserts: a target that another entity
already links to writes nothing, and the binlog shows no event for it. Their order
is the link table's own, which is sorted by namespace and title, so the writer sorts
the targets the same way and the captures line up row for row.
"""

from arw.db.constants import ITEM, PROPERTY


def _snak_target(snak: dict) -> tuple[int, str]:
    """The page a snak links to: its property, and the entity of its value."""
    return PROPERTY.namespace, snak["property"]


def _entity_target(datavalue: dict) -> tuple[int, str] | None:
    if datavalue.get("type") != "wikibase-entityid":
        return None

    entity = datavalue["value"]
    namespace = ITEM.namespace if entity["entity-type"] == "item" else PROPERTY.namespace

    return namespace, entity["id"]


def link_targets(claims: dict[str, list[dict]]) -> list[tuple[int, str]]:
    """Every distinct target page of the entity's claims, in link-table order.

    `claims` holds canonical statements, keyed by property, in the order the entity
    carries them. Two snaks that name the same page share one target, so the set is
    reduced before it is sorted.
    """
    targets: set[tuple[int, str]] = set()

    for property_id, statements in claims.items():
        targets.add((PROPERTY.namespace, property_id))
        for statement in statements:
            snaks = [statement["mainsnak"]]
            for qualifier_snaks in statement.get("qualifiers", {}).values():
                snaks.extend(qualifier_snaks)
            for reference in statement.get("references", []):
                for reference_snaks in reference["snaks"].values():
                    snaks.extend(reference_snaks)

            for snak in snaks:
                targets.add(_snak_target(snak))
                entity = _entity_target(snak["datavalue"])
                if entity is not None:
                    targets.add(entity)

    return sorted(targets)
