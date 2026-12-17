"""The value formats MediaWiki computes, in Python.

None of these is documented by MediaWiki. Each one was proved against a capture of
a real API save on the instance in `.env`: the stored blob, its size, its base-36
sha1, and every snak hash in it were recomputed from the capture and compared. The
same formulas are what makes an SQL-written row indistinguishable from an
API-written one, so they live here, apart from the writer.

`php_serialize` and `php_json_encode` reproduce PHP's own functions, because
`content_size`, `rev_len`, and `rc_new_len` are the length of the PHP serialization
of the entity array, and the stored blob is `json_encode` with its default flags.
"""

import hashlib
import math
import zlib

BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"

_JSON_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "/": "\\/",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def php_float(value: float) -> str:
    """PHP's shortest round-trip float text.

    PHP formats a float through `php_gcvt` with `serialize_precision = -1`, which
    is the shortest text that reads back as the same double. Python's `repr` is
    the same number with another exponent spelling, so only the exponent changes:
    no leading zero, an explicit sign, and a mantissa that keeps its decimal point.
    """
    if not math.isfinite(value):
        raise ValueError(f"PHP json_encode refuses {value!r}")

    text = repr(float(value))
    if "e" not in text and "E" not in text:
        return text

    mantissa, exponent = text.lower().split("e")
    if "." not in mantissa:
        mantissa += ".0"

    return f"{mantissa}e{int(exponent):+d}"


def _json_string(value: str) -> str:
    """PHP's string escaping: `\\uXXXX` for everything non-ASCII, `\\/` for a slash."""
    parts = ['"']
    for character in value:
        escape = _JSON_ESCAPES.get(character)
        if escape is not None:
            parts.append(escape)
            continue

        code = ord(character)
        if code < 0x20 or code > 0x7E:
            if code > 0xFFFF:
                code -= 0x10000
                parts.append(f"\\u{0xD800 + (code >> 10):04x}")
                parts.append(f"\\u{0xDC00 + (code & 0x3FF):04x}")
            else:
                parts.append(f"\\u{code:04x}")
            continue

        parts.append(character)

    parts.append('"')

    return "".join(parts)


def php_json_encode(value) -> str:
    """PHP's `json_encode($value)` with its default flags.

    Compact JSON, `\\uXXXX` for every non-ASCII character, and `\\/` for every
    slash. An empty PHP array is `[]`; a PHP array with keys is `{...}`. Python
    spells both as a list and a dict, so the caller passes a list for an empty map.
    """
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _json_string(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return php_float(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(php_json_encode(item) for item in value) + "]"
    if isinstance(value, dict):
        members = ",".join(
            f"{_json_string(str(key))}:{php_json_encode(item)}" for key, item in value.items()
        )

        return "{" + members + "}"

    raise TypeError(f"no PHP json encoding for {type(value).__name__}")


def php_serialize(value) -> str:
    """PHP's `serialize($value)`, for the types an entity array holds.

    Keys of a mapping are strings and lists use their index, which is how the
    decoded entity array serializes: every term map, claim map and statement list
    is an array, so `a:<count>:{...}` at every level.
    """
    if isinstance(value, bool):
        return f"b:{int(value)};"
    if value is None:
        return "N;"
    if isinstance(value, int):
        return f"i:{value};"
    if isinstance(value, float):
        return f"d:{php_float(value)};"
    if isinstance(value, str):
        return f's:{len(value.encode())}:"{value}";'
    if isinstance(value, (list, tuple)):
        members = "".join(f"i:{index};{php_serialize(item)}" for index, item in enumerate(value))

        return f"a:{len(value)}:{{{members}}}"
    if isinstance(value, dict):
        members = "".join(
            f"s:{len(str(key).encode())}:\"{key}\";{php_serialize(item)}"
            for key, item in value.items()
        )

        return f"a:{len(value)}:{{{members}}}"

    raise TypeError(f"no PHP serialization for {type(value).__name__}")


def base36_sha1(text: str) -> str:
    """`wfBaseConvert(sha1($text), 16, 36, 31)`: the revision and content sha1.

    MediaWiki converts the 160-bit value in its own arbitrary-precision routine
    (`Wikimedia\\base_convert`); PHP's native `base_convert` loses precision on a
    value this wide without an error. Python's integers do not, so this is a plain
    positional conversion, zero-padded to 31 digits.
    """
    number = int(hashlib.sha1(text.encode()).hexdigest(), 16)
    digits = []
    while number:
        number, remainder = divmod(number, 36)
        digits.append(BASE36_DIGITS[remainder])

    return "".join(reversed(digits)).rjust(31, "0")


def signed_crc32(text: str) -> int:
    """`comment_hash`: the crc32 of the text as a signed 32-bit integer.

    PHP's `crc32()` returns an integer, and MySQL stores the column as `int(11)`,
    so a value above 2**31 wraps negative. The binlog prints both forms.
    """
    value = zlib.crc32(text.encode())

    return value if value < 2**31 else value - 2**32


def serialize_object(class_name: str, payload: str) -> str:
    """PHP's serialization of an object whose `serialize()` returns `payload`.

    `C:<class length>:"<class>":<payload length>:{<payload>}`, with both lengths in
    bytes. The Wikibase and DataValues classes hash through this form.
    """
    return f'C:{len(class_name.encode())}:"{class_name}":{len(payload.encode())}:{{{payload}}}'
