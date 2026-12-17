"""The ``externallinks`` rows MediaWiki writes for the URL claims of an entity.

The values are not a URL and its reverse: MediaWiki's ``LinkFilter::makeIndexes``
parses the URL, reverses the host labels, and builds ``el_index``; a protocol-relative
URL produces two indexes. ``el_index_60`` is the first 60 **bytes** of the index.

The serialization of a URL claim itself is a plain string, so the snak hash is the
same formula as for a string claim.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import quote, unquote, urlsplit

# ``$wgUrlProtocols`` in the versions this is written for. A scheme outside these
# lists makes LinkFilter::makeIndexes return no row.
SLASH_SCHEMES = frozenset(
    {
        "http",
        "https",
        "ftp",
        "ftps",
        "ssh",
        "sftp",
        "irc",
        "ircs",
        "nntp",
        "news",
        "svn",
        "svn+ssh",
        "git",
        "gopher",
        "telnet",
        "mms",
        "rtsp",
        "rtmp",
        "redis",
        "worldwind",
    }
)
COLON_SCHEMES = frozenset({"mailto", "tel", "sms", "urn", "doi", "geo", "magnet", "xmpp", "sip", "sips"})

HOST_SAFE = "!$&'()*+,;="


def make_indexes(url: str) -> list[str]:
    """``LinkFilter::makeIndexes``: one index, two for a protocol-relative URL."""
    relative = url.startswith("//")
    parsed = urlsplit(f"http:{url}" if relative else url)
    scheme = "" if relative else parsed.scheme.lower()

    if relative:
        delimiter = "//"
    elif scheme in SLASH_SCHEMES:
        delimiter = "://"
    elif scheme in COLON_SCHEMES:
        delimiter = ":"
    else:
        return []

    host = parsed.hostname or ""
    path = parsed.path
    if delimiter == ":" and scheme in ("mailto", "news"):
        # parse_url puts the address in path for these schemes; MediaWiki moves it
        # to host and leaves the path empty.
        host, path = path, ""

    if delimiter == ":" and scheme == "mailto" and "@" in host:
        local, _, domain = host.rpartition("@")
        index_host = f"{indexify_host(domain)}@{local}"
    else:
        index_host = indexify_host(host)

    index = f"{scheme}{delimiter}{index_host}"
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is not None:
        index += f":{port}"
    if path:
        index += path
    elif delimiter != ":":
        index += "/"
    if parsed.query:
        index += f"?{parsed.query}"
    if parsed.fragment:
        index += f"#{parsed.fragment}"

    if relative:
        return [f"http:{index}", f"https:{index}"]

    return [index]


def indexify_host(host: str) -> str:
    """``LinkFilter::indexifyHost``: reverse the labels, lowercase, escape."""
    host = unquote(host)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if address.version == 6:
            groups = (format(int(group, 16), "X") for group in address.exploded.split(":"))
            return "V6." + ".".join(groups) + "."
        return "V4." + ".".join(str(part) for part in address.packed) + "."

    try:
        host = host.encode("ascii").decode("idna")
    except UnicodeError:
        pass
    host = quote(host.lower(), safe=HOST_SAFE)
    host = host.removesuffix(".")

    return ".".join(reversed(host.split("."))) + "."


def index_60(index: str) -> bytes:
    """``substr($index, 0, 60)``: a byte prefix, not a character prefix."""
    return index.encode("utf-8")[:60]
