"""The externallinks index formulas, checked against a PHP capture.

``LinkFilter::makeIndexes`` is not documented in a form a writer can implement; the
expected values below were printed by MediaWiki's own class on the instance this was
developed against. The rows for a real save are compared against the API in
``test_row_footprint.py``.
"""

import pytest

from arw.db.external_links import index_60, make_indexes


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://example.org/path?q=1#frag",
            ["https://org.example./path?q=1#frag"],
        ),
        ("https://EXAMPLE.org", ["https://org.example./"]),
        (
            "//example.org/x",
            ["http://org.example./x", "https://org.example./x"],
        ),
        ("http://example.org:8080/a", ["http://org.example.:8080/a"]),
        ("mailto:a@example.org", ["mailto:org.example.@a"]),
        ("http://192.168.0.1/x", ["http://V4.192.168.0.1./x"]),
        ("http://[::1]/x", ["http://V6.0.0.0.0.0.0.0.1./x"]),
        ("http://[2001:db8::1]/x", ["http://V6.2001.DB8.0.0.0.0.0.1./x"]),
        ("https://ex%41mple.org/x", ["https://org.example./x"]),
    ],
)
def test_make_indexes_matches_mediawiki(url, expected):
    assert make_indexes(url) == expected


def test_index_60_is_a_byte_prefix():
    """``el_index_60`` is ``substr($index, 0, 60)``, which counts bytes."""
    index = "https://org.example./" + "é" * 40
    truncated = index_60(index)

    assert len(truncated) == 60
    assert truncated == index.encode()[:60]


def test_a_url_without_a_supported_scheme_has_no_index():
    assert make_indexes("not a url") == []


def test_external_urls_follow_main_qualifiers_and_references():
    """A URL in a qualifier or a reference writes a row too, in encounter order."""
    from arw.db.fast_wbi import _external_urls

    entity = {
        "claims": {
            "P1": [
                {
                    "mainsnak": {
                        "property": "P1",
                        "datavalue": {"value": "https://main/1", "type": "string"},
                    },
                    "qualifiers": {
                        "P2": [
                            {
                                "property": "P2",
                                "datavalue": {"value": "https://qual/2", "type": "string"},
                            }
                        ]
                    },
                    "references": [
                        {
                            "snaks": {
                                "P2": [
                                    {
                                        "property": "P2",
                                        "datavalue": {
                                            "value": "https://ref/3",
                                            "type": "string",
                                        },
                                    }
                                ]
                            }
                        }
                    ],
                }
            ],
            "P2": [
                {
                    "mainsnak": {
                        "property": "P2",
                        "datavalue": {"value": "not a url", "type": "string"},
                    }
                }
            ],
        }
    }

    urls = list(_external_urls(entity, {1: "url", 2: "url"}))

    assert urls == ["https://main/1", "https://qual/2", "https://ref/3", "not a url"]
