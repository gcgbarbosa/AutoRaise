"""The PHP-side formulas MediaWiki stores, reproduced in Python.

None of these are documented by MediaWiki. Each was proved against a row that the
API wrote on this instance:

- ``content_size`` is the length of ``serialize($entityArray)``, not the length of
  the JSON next to it. Verified on Q88 (488), P122 (332) and Q89 (5201).
- ``content_sha1`` and ``rev_sha1`` are the sha1 of the stored blob, converted to
  base 36 and zero padded to 31 characters.
- a snak hash is the sha1 of the snak's legacy ``Serializable`` form, which embeds
  each datavalue's own ``serialize()``.
"""

import hashlib
import json
import math
from decimal import Decimal

BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def serialize(value) -> bytes:
    """``serialize($value)`` as PHP writes it, for the values a blob holds."""
    if isinstance(value, dict):
        body = b"".join(_key(k) + serialize(v) for k, v in value.items())
        return b"a:%d:{%s}" % (len(value), body)
    if isinstance(value, (list, tuple)):
        body = b"".join(b"i:%d;" % i + serialize(v) for i, v in enumerate(value))
        return b"a:%d:{%s}" % (len(value), body)
    if value is None:
        return b"N;"
    if isinstance(value, bool):
        return b"b:1;" if value else b"b:0;"
    if isinstance(value, int):
        return b"i:%d;" % value
    if isinstance(value, float):
        return b"d:%s;" % _php_float(value).encode()
    if isinstance(value, bytes):
        # A bytes value is already serialized: a ``Serializable`` object built by
        # ``serializable()`` is embedded raw, not wrapped as a string.
        return value
    text = value.encode()
    return b"s:%d:%s;" % (len(text), _quoted(text))


def _php_float_json(value: float) -> str:
    """``json_encode`` of a float: the same digits, with a lower-case exponent."""
    return _format_float(value, "e")


def _php_float(value: float) -> str:
    """``serialize()`` of a float, whose format differs from Python's ``repr``."""
    return _format_float(value, "E")


def _format_float(value: float, exponent_marker: str) -> str:
    """``serialize()`` of a float, whose format differs from Python's ``repr``.

    PHP keeps a plain decimal up to ``1e16`` and switches to an exponent from
    ``1e17``; it prints an integral float without ``.0``; and its exponent is
    upper case with at least one fractional digit, as in ``1.0E-5``.
    """
    if math.isnan(value) or math.isinf(value):
        raise ValueError(f"PHP cannot serialize {value!r}")

    negative = value < 0 or (value == 0 and str(value).startswith("-"))
    sign = "-" if negative else ""
    decimal = Decimal(repr(abs(value)))
    digits = "".join(str(digit) for digit in decimal.as_tuple().digits)
    exponent = int(decimal.as_tuple().exponent)
    magnitude = len(digits) + exponent - 1

    if magnitude < -4 or magnitude >= 17:
        fraction = digits[1:] or "0"
        return f"{sign}{digits[0]}.{fraction}{exponent_marker}{magnitude:+d}"

    position = len(digits) + exponent
    if position <= 0:
        plain = "0." + "0" * (-position) + digits
    elif position >= len(digits):
        plain = digits + "0" * (position - len(digits))
    else:
        plain = digits[:position] + "." + digits[position:]
    return sign + plain.removesuffix(".0")


def _quoted(raw: bytes) -> bytes:
    return b'"' + raw + b'"'


def _key(key) -> bytes:
    if isinstance(key, int):
        return b"i:%d;" % key
    if isinstance(key, str) and _is_int(key):
        return b"i:%d;" % int(key)
    text = str(key).encode()
    return b"s:%d:%s;" % (len(text), _quoted(text))


def _is_int(value: str) -> bool:
    return value.lstrip("-").isdigit()


def serializable(class_name: str, payload: bytes) -> bytes:
    """A ``Serializable`` object's PHP form: ``C:<n>:"<class>":<n>:{<payload>}``."""
    name = class_name.encode()
    return b'C:%d:%s:%d:{%s}' % (len(name), _quoted(name), len(payload), payload)


def sha1_base36(data: bytes) -> str:
    """MediaWiki's sha1: hex, base converted to 36, zero padded to 31 chars."""
    number = int(hashlib.sha1(data).hexdigest(), 16)
    digits = ""
    while number:
        number, remainder = divmod(number, 36)
        digits = BASE36[remainder] + digits

    return digits.rjust(31, "0")


def json_compact(value) -> str:
    """The stored blob's encoding: compact, ASCII escaped, no spaces.

    PHP's ``json_encode`` escapes every slash, so a URL in a claim value is stored as
    ``http:\\/\\/…``. A float follows the same encoder, which prints ``1`` for ``1.0``
    and ``1.0e+17`` for a large value.
    """
    return _json(value).replace("/", "\\/")


def php_json(value) -> str:
    """``json_encode($value)``: compact, ASCII escaped, and with ``/`` escaped.

    Wikibase hashes time and globe-coordinate values from PHP's ``json_encode``,
    which escapes slashes; reproducing it needs the same step.
    """
    return _json(value).replace("/", "\\/")


def _json(value) -> str:
    if isinstance(value, dict):
        body = ",".join(
            json.dumps(key, ensure_ascii=True) + ":" + _json(item)
            for key, item in value.items()
        )
        text = "{" + body + "}"
    elif isinstance(value, (list, tuple)):
        text = "[" + ",".join(_json(item) for item in value) + "]"
    elif value is None:
        text = "null"
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        text = _php_float_json(value)
    elif isinstance(value, bytes):
        text = json.dumps(value.decode(), ensure_ascii=True)
    else:
        text = json.dumps(str(value), ensure_ascii=True)

    return text
