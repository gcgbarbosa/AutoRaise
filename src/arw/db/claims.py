"""Turn the JSON of an unsaved entity into the blob and terms a save stores.

The input is what ``WikibaseIntegrator`` hands out before ``write()``: the API
adds an entity id, a statement id and a snak hash to that same JSON on its way to
the database. The writer adds the three itself, and it refuses an input that
already carries one, because a hash that agrees with the blob but not with its
value is a silent lie.

The blob's key order is Wikibase's, not the caller's. A claim stores its hash on
every snak and its ``id`` after the qualifier order, and the writer computes all
three hashes from the value rather than copying them.
"""

from uuid import uuid4

from arw.db.constants import (
    ALIAS,
    DATAVALUE_BY_DATATYPE,
    DESCRIPTION,
    ITEM,
    LABEL,
    PROPERTY,
)
from arw.db.errors import FastWbiError
from arw.db.php import json_compact, php_json, serializable, serialize

RANKS = ("deprecated", "normal", "preferred")

ITEM_KEYS = frozenset({"type", "labels", "descriptions", "aliases", "claims", "sitelinks"})
PROPERTY_KEYS = frozenset(
    {"type", "datatype", "labels", "descriptions", "aliases", "claims"}
)
TERM_KEYS = frozenset({"language", "value"})

# The class each datavalue serializes through, and the datavalue type it is.
DATAVALUE_CLASSES = {
    "string": "DataValues\\StringValue",
    "time": "DataValues\\TimeValue",
    "monolingualtext": "DataValues\\MonolingualTextValue",
    "globecoordinate": "DataValues\\Geo\\Values\\GlobeCoordinateValue",
    "quantity": "DataValues\\QuantityValue",
    "wikibase-entityid": "Wikibase\\DataModel\\Entity\\EntityIdValue",
}

ENTITY_ID_CLASSES = {
    "Q": "Wikibase\\DataModel\\Entity\\ItemId",
    "P": "Wikibase\\DataModel\\Entity\\PropertyId",
}


def datavalue_type(datatype: str) -> str:
    """The datavalue type a property datatype carries."""
    try:
        return DATAVALUE_BY_DATATYPE[datatype]
    except KeyError:
        raise FastWbiError(f"the writer has no datavalue for datatype {datatype}") from None


def datavalue_payload(datavalue: dict) -> bytes:
    """The bytes a datavalue's own ``serialize()`` returns."""
    kind = datavalue.get("type")
    value = datavalue.get("value")
    if value is None:
        raise FastWbiError(f"the datavalue of type {kind!r} carries no value")
    if kind == "string":
        if not isinstance(value, str):
            raise FastWbiError(f"a string datavalue must hold text, not {type(value).__name__}")

        return value.encode()
    if kind == "time":
        ordered = [
            value["time"],
            value["timezone"],
            value["before"],
            value["after"],
            value["precision"],
            value["calendarmodel"],
        ]
        return php_json(ordered).encode()
    if kind == "monolingualtext":
        return serialize([value["language"], value["text"]])
    if kind == "globecoordinate":
        ordered = [
            value["latitude"],
            value["longitude"],
            value.get("altitude"),
            value["precision"],
            value["globe"],
        ]
        return php_json(ordered).encode()
    if kind == "quantity":
        amount = serializable("DataValues\\DecimalValue", serialize(value["amount"]))
        upper = value.get("upperBound")
        lower = value.get("lowerBound")
        bounds = [
            serializable("DataValues\\DecimalValue", serialize(upper))
            if upper is not None
            else None,
            serializable("DataValues\\DecimalValue", serialize(lower))
            if lower is not None
            else None,
        ]
        return serialize([amount, value["unit"], *bounds])
    if kind == "wikibase-entityid":
        entity_id = value["id"]
        identifier = serializable(ENTITY_ID_CLASSES[entity_id[0]], entity_id.encode())
        return serialize(identifier)

    raise FastWbiError(f"the writer does not hash datavalue type {kind!r}")


def snak_hash(snak: dict) -> str:
    """``sha1(serialize($snak))`` for a value snak."""
    import hashlib

    property_id = snak["property"]
    body = (
        b"a:2:{i:0;s:%d:%s;i:1;"
        % (len(property_id), _quoted(property_id.encode()))
        + serializable(
            DATAVALUE_CLASSES[snak["datavalue"]["type"]],
            datavalue_payload(snak["datavalue"]),
        )
        + b"}"
    )
    legacy = serializable("Wikibase\\DataModel\\Snak\\PropertyValueSnak", body)

    return hashlib.sha1(legacy).hexdigest()


def _quoted(raw: bytes) -> bytes:
    return b'"' + raw + b'"'


def normalize_snak(snak: dict) -> dict:
    """A snak as the blob stores it: datatype dropped, hash computed."""
    if snak.get("snaktype", "value") != "value":
        raise FastWbiError(
            f"the writer does not write a {snak.get('snaktype')!r} snak: only a value snak has a capture"
        )
    if "hash" in snak:
        raise FastWbiError(
            "a snak must not carry a hash: the writer computes it from the value"
        )
    if "property" not in snak:
        raise FastWbiError("a snak must name its property")

    normalized = {
        "snaktype": "value",
        "property": snak["property"],
        "hash": snak_hash(snak),
        "datavalue": snak["datavalue"],
    }
    return normalized


def normalize_snak_map(snaks: dict, *, order: object = None) -> dict:
    """A property-keyed snak map, with the order it derives."""
    if order:
        raise FastWbiError(
            "a populated snaks-order is refused: the writer derives it from the map"
        )
    if not isinstance(snaks, dict):
        raise FastWbiError("snaks must be an object keyed by property")
    normalized = {}
    for property_id, values in snaks.items():
        normalized_values = [normalize_snak(snak) for snak in values]
        if normalized_values:
            normalized[property_id] = normalized_values

    return normalized


def normalize_reference(reference: dict) -> dict | None:
    """A reference as the blob stores it, or ``None`` when it holds no snak."""
    if "hash" in reference:
        raise FastWbiError(
            "a reference must not carry a hash: the writer computes it from its snaks"
        )
    snaks = normalize_snak_map(
        reference.get("snaks", {}), order=reference.get("snaks-order")
    )
    if not snaks:
        # The API drops a reference that holds no snak; it stores nothing.
        return None

    hashes = sorted(
        snak["hash"] for values in snaks.values() for snak in values
    )
    return {
        "hash": _sha1("|".join(hashes).encode()),
        "snaks": snaks,
        "snaks-order": list(snaks),
    }


def _sha1(data: bytes) -> str:
    import hashlib

    return hashlib.sha1(data).hexdigest()


def normalize_statement(statement: dict, entity_id: str) -> dict:
    """A statement as the blob stores it, with its id generated after allocation."""
    if "id" in statement:
        raise FastWbiError(
            "a statement must not carry an id: it starts with the entity number, "
            "which does not exist until the counter has moved"
        )
    if statement.get("type", "statement") != "statement":
        raise FastWbiError(f"the writer does not write a {statement.get('type')!r} claim")

    rank = statement.get("rank", "normal")
    if rank not in RANKS:
        raise FastWbiError(f"The rank {rank} is not a valid rank.")

    normalized = {
        "mainsnak": normalize_snak(statement["mainsnak"]),
        "type": "statement",
    }

    qualifiers = normalize_snak_map(
        statement.get("qualifiers", {}), order=statement.get("qualifiers-order")
    )
    if qualifiers:
        normalized["qualifiers"] = qualifiers
        normalized["qualifiers-order"] = list(qualifiers)

    normalized["id"] = f"{entity_id}${str(uuid4()).upper()}"
    normalized["rank"] = rank

    references = [
        reference
        for reference in (
            normalize_reference(reference)
            for reference in statement.get("references", [])
        )
        if reference is not None
    ]
    if references:
        normalized["references"] = references

    return normalized


def normalize_claims(claims: dict, entity_id: str) -> dict:
    """Every claim of one entity, keyed by property in the caller's order."""
    if not isinstance(claims, dict):
        raise FastWbiError("claims must be an object keyed by property")
    normalized = {}
    for property_id, statements in claims.items():
        normalized[property_id] = [
            normalize_statement(statement, entity_id) for statement in statements
        ]

    return normalized


def validate_entity(entity: dict) -> tuple[str, dict]:
    """Check the whitelist and the term shapes, before anything touches the DB."""
    if not isinstance(entity, dict):
        raise FastWbiError("the writer takes an entity object or a list of them")
    kind = entity.get("type")
    if kind not in (ITEM, PROPERTY):
        raise FastWbiError(f"the entity type must be item or property, not {kind!r}")
    if "id" in entity:
        raise FastWbiError(
            "an entity for creation must not carry an id: the API refuses a create "
            "that names one, and so does the writer"
        )
    allowed = ITEM_KEYS if kind == ITEM else PROPERTY_KEYS
    unknown = set(entity) - allowed
    if unknown:
        raise FastWbiError(
            f"the writer does not reproduce {sorted(unknown)}: remove the field or use the API"
        )
    if kind == PROPERTY:
        datatype = entity.get("datatype")
        if not datatype:
            raise FastWbiError(
                "a property needs a datatype: the API refuses a create without one",
                code="param-illegal",
                messages=[{"name": "wikibase-api-not-recognized-datatype"}],
            )

    for field, many in (("labels", False), ("descriptions", False), ("aliases", True)):
        terms = entity.get(field, {})
        if not isinstance(terms, dict):
            raise FastWbiError(f"{field} must be an object keyed by language")
        for language, value in terms.items():
            values = value if many else [value]
            if many and not isinstance(value, list):
                raise FastWbiError(f"{field}.{language} must be a list")
            for term in values:
                if not isinstance(term, dict) or set(term) != TERM_KEYS:
                    raise FastWbiError(
                        f"{field}.{language} must hold language and value"
                    )
                if term["language"] != language:
                    raise FastWbiError(
                        f"{field}.{language} names language {term['language']!r}"
                    )

    return kind, entity


def build_blob(
    kind: str, entity: dict, entity_id: str, claims: dict
) -> dict:
    """The stored blob, in Wikibase's key order, with empty maps as ``[]``."""
    labels = dict(entity.get("labels", {}))
    descriptions = dict(entity.get("descriptions", {}))
    aliases = dict(entity.get("aliases", {}))
    blob = {"type": kind}
    if kind == PROPERTY:
        blob["datatype"] = entity["datatype"]
    blob["id"] = entity_id
    blob["labels"] = labels or []
    blob["descriptions"] = descriptions or []
    blob["aliases"] = aliases or []
    blob["claims"] = claims or []
    if kind == ITEM:
        blob["sitelinks"] = dict(entity.get("sitelinks", {})) or []

    return blob


def term_rows(entity: dict) -> list[tuple[str, int, str]]:
    """Every term of one entity, in the order the term store writes it."""
    rows = []
    for language, term in entity.get("labels", {}).items():
        rows.append((language, LABEL, term["value"]))
    for language, term in entity.get("descriptions", {}).items():
        rows.append((language, DESCRIPTION, term["value"]))
    for language, terms in entity.get("aliases", {}).items():
        for term in terms:
            rows.append((language, ALIAS, term["value"]))

    return rows


def compact_diff(entity: dict, claims: dict) -> dict:
    """The ``compactDiff`` a ``wb_changes`` row carries."""
    return {
        "arrayFormatVersion": 1,
        "labelChanges": list(entity.get("labels", {})),
        "descriptionChanges": list(entity.get("descriptions", {})),
        "statementChanges": list(claims),
        "siteLinkChanges": list(entity.get("sitelinks", {})),
        "otherChanges": bool(entity.get("aliases")),
    }


def change_info(
    entity: dict,
    *,
    claims: dict,
    page_id: int,
    rev_id: int,
    comment: str,
    user_text: str,
) -> str:
    """The ``wb_changes.change_info`` JSON, as this instance stores it."""
    payload = {
        "compactDiff": json_compact(compact_diff(entity, claims)),
        "metadata": {
            "page_id": page_id,
            "parent_id": 0,
            "comment": comment,
            "rev_id": rev_id,
            "user_text": user_text,
            "central_user_id": 0,
        },
    }

    return php_json(payload)


def entity_json(blob: dict) -> str:
    return json_compact(blob)
