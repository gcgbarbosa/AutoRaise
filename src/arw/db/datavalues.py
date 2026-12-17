"""What a claim is made of: the canonical datavalue and the three hashes.

A claim travels inside the entity blob with three values that no caller supplies:
the hash of every snak, the hash of every reference, and the id of every statement.
The API computes them; a writer reproduces them. Each formula here was proved by
recomputing the hash of a captured statement and comparing it to the stored value.

The hash is not a hash of the JSON beside it. Wikibase hashes the snak's legacy
`Serializable` form, so the datavalue contributes the serialization of its own PHP
class, and one datavalue type serializes in its own way. The table below records
what each one proved to be on this wiki:

| `datavalue.type`    | Class and payload that the snak hash covers                                  |
| ------------------- | ---------------------------------------------------------------------------- |
| `string`            | `DataValues\\StringValue`, the raw text                                      |
| `time`              | `DataValues\\TimeValue`, a JSON list of its six fields                        |
| `monolingualtext`   | `DataValues\\MonolingualTextValue`, a PHP-serialized `[language, text]`       |
| `globecoordinate`   | `DataValues\\Geo\\Values\\GlobeCoordinateValue`, a JSON list of its five fields |
| `quantity`          | `DataValues\\QuantityValue`, four PHP-serialized slots of `DecimalValue`s     |
| `quantity`, no bounds | `DataValues\\UnboundedQuantityValue`, two slots, amount and unit             |
| `wikibase-entityid` | `Wikibase\\DataModel\\Entity\\EntityIdValue` around the id's own class         |

A quantity with no bounds is a different PHP class, not a `QuantityValue` with null
bounds, and the two hash differently. That detail is why a writer that guesses loses
silently: the wiki serves the wrong hash back and nothing fails.
"""

import hashlib
import re
import uuid
from decimal import Decimal

from arw.db.serialization import php_json_encode, php_serialize, serialize_object

ITEM_ID_CLASS = "Wikibase\\DataModel\\Entity\\ItemId"
PROPERTY_ID_CLASS = "Wikibase\\DataModel\\Entity\\PropertyId"
ENTITY_ID_VALUE_CLASS = "Wikibase\\DataModel\\Entity\\EntityIdValue"
SNAK_CLASS = "Wikibase\\DataModel\\Snak\\PropertyValueSnak"

DATAVALUE_TYPES = (
    "string",
    "time",
    "quantity",
    "monolingualtext",
    "globecoordinate",
    "wikibase-entityid",
)

DECIMAL = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
ITEM_NUMBER = re.compile(r"^Q([1-9][0-9]*)$")
PROPERTY_NUMBER = re.compile(r"^P([1-9][0-9]*)$")


def _decimal(value, field: str) -> str:
    """A quantity amount or bound as Wikibase stores it: a signed decimal string.

    The API normalizes `7.5` to `+7.5` before it hashes the value, so the sign is
    added here for the same reason: the blob, the hash and the read-back must agree.
    """
    if not isinstance(value, str):
        raise TypeError(f"quantity {field} must be a string, not {type(value).__name__}")
    if DECIMAL.match(value) is None:
        raise ValueError(f"quantity {field} is not a decimal: {value!r}")

    return value if value[0] in "+-" else f"+{value}"


def canonical(datavalue: dict) -> dict:
    """The datavalue in the shape, and the key order, that the wiki stores.

    The input comes from `WikibaseIntegrator.get_json()`, which orders the fields of
    a time of a globe coordinate by its own rules. The blob is compared byte for
    byte in the capture test, so the order here is the stored one.

    Every shape is checked here, before the database is opened. A wrong type is a
    `TypeError`; a value of the right type that the wiki will not take is a
    `ValueError` with the API's own wording where one exists.
    """
    if not isinstance(datavalue, dict):
        raise TypeError(f"a datavalue must be an object, not {type(datavalue).__name__}")

    kind = datavalue.get("type")
    value = datavalue.get("value")

    if kind == "string":
        if not isinstance(value, str):
            raise TypeError(f"a string datavalue holds text, not {type(value).__name__}")

        return {"value": value, "type": "string"}

    if kind == "time":
        if not isinstance(value, dict):
            raise TypeError("a time datavalue must hold an object")

        fields = ("time", "timezone", "before", "after", "precision", "calendarmodel")
        missing = [field for field in fields if field not in value]
        if missing:
            raise ValueError(f"a time datavalue is missing {', '.join(missing)}")

        return {
            "value": {
                "time": value["time"],
                "timezone": value["timezone"],
                "before": value["before"],
                "after": value["after"],
                "precision": value["precision"],
                "calendarmodel": value["calendarmodel"],
            },
            "type": "time",
        }

    if kind == "quantity":
        if not isinstance(value, dict):
            raise TypeError("a quantity datavalue must hold an object")

        amount = _decimal(value.get("amount"), "amount")
        stored = {"amount": amount, "unit": value.get("unit")}
        if not isinstance(stored["unit"], str) or not stored["unit"]:
            raise ValueError("quantity unit must be a non-empty string, '1' being unit-less")

        bounds = [field for field in ("upperBound", "lowerBound") if value.get(field) is not None]
        if len(bounds) == 1:
            raise ValueError("Data value corrupt: lowerBound field required")
        if bounds:
            stored["upperBound"] = _decimal(value["upperBound"], "upperBound")
            stored["lowerBound"] = _decimal(value["lowerBound"], "lowerBound")
            if Decimal(stored["lowerBound"]) > Decimal(amount):
                raise ValueError(
                    f"$lowerBound {stored['lowerBound']} must be <= $amount {amount}"
                )
            if Decimal(stored["upperBound"]) < Decimal(amount):
                raise ValueError(
                    f"$upperBound {stored['upperBound']} must be >= $amount {amount}"
                )

        return {"value": stored, "type": "quantity"}

    if kind == "monolingualtext":
        if not isinstance(value, dict):
            raise TypeError("a monolingualtext datavalue must hold an object")
        if not isinstance(value.get("text"), str) or not isinstance(value.get("language"), str):
            raise TypeError("a monolingualtext datavalue holds a text and a language")

        return {
            "value": {"text": value["text"], "language": value["language"]},
            "type": "monolingualtext",
        }

    if kind == "globecoordinate":
        if not isinstance(value, dict):
            raise TypeError("a globecoordinate datavalue must hold an object")

        fields = ("latitude", "longitude", "precision", "globe")
        missing = [field for field in fields if field not in value]
        if missing:
            raise ValueError(f"a globecoordinate datavalue is missing {', '.join(missing)}")

        return {
            "value": {
                "latitude": value["latitude"],
                "longitude": value["longitude"],
                "altitude": value.get("altitude"),
                "precision": value["precision"],
                "globe": value["globe"],
            },
            "type": "globecoordinate",
        }

    if kind == "wikibase-entityid":
        if not isinstance(value, dict):
            raise TypeError("a wikibase-entityid datavalue must hold an object")

        entity_type = value.get("entity-type")
        entity_id = value.get("id")
        pattern = ITEM_NUMBER if entity_type == "item" else PROPERTY_NUMBER
        if (
            entity_type not in ("item", "property")
            or not isinstance(entity_id, str)
            or pattern.match(entity_id) is None
        ):
            raise ValueError(f"a wikibase-entityid datavalue needs an entity-type and an id: {value!r}")
        if value.get("numeric-id") != int(entity_id[1:]):
            raise ValueError(f"the numeric-id of {entity_id} does not match its id")

        return {
            "value": {
                "entity-type": entity_type,
                "numeric-id": int(entity_id[1:]),
                "id": entity_id,
            },
            "type": "wikibase-entityid",
        }

    raise ValueError(f"datavalue type {kind!r} is not one this writer reproduces")


def hash_payload(datavalue: dict) -> str:
    """The datavalue's own `serialize()`, which the snak hash covers.

    The argument is the canonical datavalue, so the values here are the ones the
    blob holds and not the ones the caller sent.
    """
    kind = datavalue["type"]
    value = datavalue["value"]

    if kind == "string":
        # DataValues\StringValue returns its text, not the text's PHP serialization.
        return serialize_object("DataValues\\StringValue", value)

    if kind == "time":
        return serialize_object(
            "DataValues\\TimeValue",
            php_json_encode(
                [
                    value["time"],
                    value["timezone"],
                    value["before"],
                    value["after"],
                    value["precision"],
                    value["calendarmodel"],
                ]
            ),
        )

    if kind == "quantity":
        def decimal(field: str) -> str:
            return serialize_object("DataValues\\DecimalValue", php_serialize(value[field]))

        unit = php_serialize(value["unit"])
        if "upperBound" in value:
            payload = (
                f"a:4:{{i:0;{decimal('amount')}i:1;{unit}"
                f"i:2;{decimal('upperBound')}i:3;{decimal('lowerBound')}}}"
            )

            return serialize_object("DataValues\\QuantityValue", payload)

        # No bounds is UnboundedQuantityValue: a two-slot array under another class.
        return serialize_object(
            "DataValues\\UnboundedQuantityValue",
            f"a:2:{{i:0;{decimal('amount')}i:1;{unit}}}",
        )

    if kind == "monolingualtext":
        return serialize_object(
            "DataValues\\MonolingualTextValue",
            php_serialize([value["language"], value["text"]]),
        )

    if kind == "globecoordinate":
        return serialize_object(
            "DataValues\\Geo\\Values\\GlobeCoordinateValue",
            php_json_encode(
                [
                    value["latitude"],
                    value["longitude"],
                    value["altitude"],
                    value["precision"],
                    value["globe"],
                ]
            ),
        )

    if kind == "wikibase-entityid":
        id_class = ITEM_ID_CLASS if value["entity-type"] == "item" else PROPERTY_ID_CLASS

        return serialize_object(
            ENTITY_ID_VALUE_CLASS,
            serialize_object(id_class, value["id"]),
        )

    raise ValueError(f"datavalue type {kind!r} is not one this writer reproduces")


def snak_hash(property_id: str, datavalue: dict) -> str:
    """`sha1` of the snak's legacy `Serializable` form.

    The form is the property id and the datavalue in a two-slot PHP array, under the
    `PropertyValueSnak` class. It does not hold the snak type: `novalue` and
    `somevalue` snaks use another class, and this writer refuses both.
    """
    body = (
        f'a:2:{{i:0;s:{len(property_id.encode())}:"{property_id}";'
        f"i:1;{hash_payload(datavalue)}}}"
    )

    return hashlib.sha1(serialize_object(SNAK_CLASS, body).encode()).hexdigest()


def reference_hash(snak_hashes) -> str:
    """`sha1` of the reference's snak hashes, sorted, joined with `|`.

    Sorting is what makes a reference the same reference whichever order its snaks
    were written in, so the hash of a captured reference is its own check.
    """
    return hashlib.sha1("|".join(sorted(snak_hashes)).encode()).hexdigest()


def statement_id(entity_id: str) -> str:
    """`<entity id>$<UUID v4, upper case>`: generated per statement, never reused.

    The id starts with the entity number, so it cannot exist before the counter
    moves. A caller that passes an id is refused, because the API refuses one too.
    """
    return f"{entity_id}${str(uuid.uuid4()).upper()}"
