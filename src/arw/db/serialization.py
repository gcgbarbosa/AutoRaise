"""The values MediaWiki stores that a caller cannot guess.

Each formula here was proved against a capture: the content size is the length of
the PHP serialization of the entity array, the content sha1 is base 36, and a snak
hash is the sha1 of the snak's legacy ``Serializable`` form. Do not replace one
with a JSON length or a hexadecimal sha1.
"""

from __future__ import annotations

import hashlib
import json
import uuid
import zlib

from arw.db.constants import DATATYPE_TO_DATAVALUE

_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def php_serialize(value) -> str:
    """PHP ``serialize()`` for the shapes an entity array holds.

    An empty map and an empty list are both ``a:0:{}``: PHP has one array type,
    and Wikibase writes an empty term map as an empty array.
    """
    parts: list[str] = []

    def emit(item) -> None:
        if isinstance(item, str):
            encoded = item.encode()
            parts.append(f's:{len(encoded)}:"{item}";')
        elif isinstance(item, bool):
            parts.append(f"b:{int(item)};")
        elif isinstance(item, int):
            parts.append(f"i:{item};")
        elif isinstance(item, float):
            parts.append(f"d:{item!r};")
        elif item is None:
            parts.append("N;")
        elif isinstance(item, list):
            parts.append(f"a:{len(item)}:{{")
            for index, element in enumerate(item):
                parts.append(f"i:{index};")
                emit(element)
            parts.append("}")
        elif isinstance(item, dict):
            parts.append(f"a:{len(item)}:{{")
            for key, element in item.items():
                if isinstance(key, int):
                    parts.append(f"i:{key};")
                else:
                    encoded = str(key).encode()
                    parts.append(f's:{len(encoded)}:"{key}";')
                emit(element)
            parts.append("}")
        else:
            raise TypeError(f"no PHP serialization for {type(item).__name__}")

    emit(value)

    return "".join(parts)


def content_size(blob: str) -> int:
    """The length of the PHP serialization of the stored array, in bytes."""
    return len(php_serialize(json.loads(blob)).encode())


def content_sha1(blob: str) -> str:
    """The sha1 of the stored text, hex to base 36 and zero-padded to 31."""
    number = int(hashlib.sha1(blob.encode()).hexdigest(), 16)
    digits: list[str] = []
    while number:
        number, remainder = divmod(number, 36)
        digits.append(_DIGITS[remainder])

    return ("".join(reversed(digits)) or "0").rjust(31, "0")


def comment_hash(text: str) -> int:
    """MediaWiki's comment hash: crc32 wrapped into a signed 32-bit int."""
    value = int(zlib.crc32(text.encode()) & 0xFFFFFFFF)
    return value - (1 << 32) if value >= 1 << 31 else value


def _serializable(class_name: str, payload: str) -> str:
    return f'C:{len(class_name)}:"{class_name}":{len(payload.encode())}:{{{payload}}}'


def _string_payload(value: str) -> str:
    return value


def _json_payload(value) -> str:
    # PHP's json_encode escapes the slash and writes compact JSON.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("/", "\\/")


def _serialized_string(value: str) -> str:
    encoded = value.encode()
    return f's:{len(encoded)}:"{value}";'


def datavalue_for_hash(datatype: str, value) -> str:
    """The legacy serialization a snak hash is computed over."""
    datavalue = DATATYPE_TO_DATAVALUE[datatype]

    if datavalue == "string":
        return _serializable("DataValues\\StringValue", _string_payload(value))

    if datavalue == "time":
        return _serializable(
            "DataValues\\TimeValue",
            _json_payload(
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

    if datavalue == "monolingualtext":
        return _serializable(
            "DataValues\\MonolingualTextValue",
            "a:2:{i:0;"
            + _serialized_string(value["language"])
            + "i:1;"
            + _serialized_string(value["text"])
            + "}",
        )

    if datavalue == "globecoordinate":
        return _serializable(
            "DataValues\\Geo\\Values\\GlobeCoordinateValue",
            _json_payload(
                [
                    value["latitude"],
                    value["longitude"],
                    value["altitude"],
                    value["precision"],
                    value["globe"],
                ]
            ),
        )

    if datavalue == "quantity":
        decimals = [
            _serializable("DataValues\\DecimalValue", _serialized_string(value[key]))
            for key in ("amount", "upperBound", "lowerBound")
        ]
        payload = (
            "a:4:{"
            + "i:0;"
            + decimals[0]
            + "i:1;"
            + _serialized_string(value["unit"])
            + "i:2;"
            + decimals[1]
            + "i:3;"
            + decimals[2]
            + "}"
        )
        return _serializable("DataValues\\QuantityValue", payload)

    if datavalue == "wikibase-entityid":
        entity_type = value["entity-type"]
        serialization = value["id"]
        class_name = (
            "Wikibase\\DataModel\\Entity\\ItemId"
            if entity_type == "item"
            else "Wikibase\\DataModel\\Entity\\NumericPropertyId"
        )
        inner = _serializable(class_name, serialization)
        return _serializable("Wikibase\\DataModel\\Entity\\EntityIdValue", inner)

    raise ValueError(f"no hash serialization for datavalue {datavalue}")


def snak_hash(property_id: str, datatype: str, value) -> str:
    """The sha1 of a value snak's legacy ``Serializable`` form."""
    payload = (
        "a:2:{i:0;"
        + _serialized_string(property_id)
        + "i:1;"
        + datavalue_for_hash(datatype, value)
        + "}"
    )
    serialization = _serializable(
        "Wikibase\\DataModel\\Snak\\PropertyValueSnak", payload
    )

    return hashlib.sha1(serialization.encode()).hexdigest()


def reference_hash(snak_hashes: list[str]) -> str:
    """The sha1 of the snak hashes, sorted and joined with a pipe."""
    return hashlib.sha1("|".join(sorted(snak_hashes)).encode()).hexdigest()


def statement_id(entity_id: str) -> str:
    """A statement id starts with the entity id and holds an upper-case UUID v4."""
    return f"{entity_id}${uuid.uuid4().hex.upper()}"


def json_blob(value) -> str:
    """The compact, ASCII-escaped JSON MediaWiki stores in a text row."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))
