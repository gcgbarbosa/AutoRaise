"""The entity namespaces `siteinfo` serves, and the shapes that are refused.

The mapping is a fact of the wiki: a vanilla install registers `Item` at 120 and
`Property` at 122, a Wikidata-style one puts items in the main namespace and keeps
`Property` at 122. Both are read from `defaultcontentmodel`, so the writer can name
them before the wiki holds a single entity.
"""

import pytest

from arw.db import namespaces
from arw.db.namespaces import NamespaceLookupError, Namespaces, from_siteinfo


@pytest.fixture(autouse=True)
def _clear_the_cache():
    """`resolve` is cached per process; each test starts from a cold cache."""
    namespaces.resolve.cache_clear()
    yield
    namespaces.resolve.cache_clear()


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    """These tests are about namespaces; the writer's DB preflight is not in play."""
    from arw.db import fast_wbi

    monkeypatch.setattr(fast_wbi, "_preflight", lambda *args, **kwargs: (1, 1))


def entry(number: int, model: str | None = None, name: str | None = None) -> dict:
    """One `siteinfo` namespace entry, as the API serves it."""
    data = {"id": number, "case": "first-letter"}
    if model is not None:
        data["defaultcontentmodel"] = model
    if name is not None:
        data["*"] = name

    return data


def siteinfo(*entries: dict) -> dict[str, dict]:
    return {str(item["id"]): item for item in entries}


def served() -> Namespaces:
    """The namespaces the writer is configured with right now."""
    from arw.db import constants

    return Namespaces(
        constants.ITEM.namespace,
        constants.ITEM.talk_namespace,
        constants.PROPERTY.namespace,
        constants.PROPERTY.talk_namespace,
    )


def test_a_vanilla_wiki_serves_items_from_the_item_namespace():
    namespaces_served = siteinfo(
        entry(0),
        entry(1, name="Talk"),
        entry(120, "wikibase-item", "Item"),
        entry(121, name="Item talk"),
        entry(122, "wikibase-property", "Property"),
        entry(123, name="Property talk"),
    )

    assert from_siteinfo(namespaces_served) == Namespaces(120, 121, 122, 123)


def test_a_wikidata_style_wiki_serves_items_from_the_main_namespace():
    namespaces_served = siteinfo(
        entry(0, "wikibase-item"),
        entry(1, name="Talk"),
        entry(120, name="Item"),
        entry(121, name="Item talk"),
        entry(122, "wikibase-property", "Property"),
        entry(123, name="Property talk"),
    )

    assert from_siteinfo(namespaces_served) == Namespaces(0, 1, 122, 123)


def test_a_wiki_without_a_property_namespace_is_refused():
    namespaces_served = siteinfo(entry(0, "wikibase-item"), entry(1, name="Talk"))

    with pytest.raises(NamespaceLookupError, match="property"):
        from_siteinfo(namespaces_served)


def test_two_namespaces_for_one_type_are_refused():
    """A stale `Item` namespace beside the main one makes the mapping ambiguous."""
    namespaces_served = siteinfo(
        entry(0, "wikibase-item"),
        entry(1, name="Talk"),
        entry(120, "wikibase-item", "Item"),
        entry(121, name="Item talk"),
        entry(122, "wikibase-property", "Property"),
        entry(123, name="Property talk"),
    )

    with pytest.raises(NamespaceLookupError, match="several"):
        from_siteinfo(namespaces_served)


def test_a_missing_talk_namespace_is_refused():
    namespaces_served = siteinfo(
        entry(0, "wikibase-item"),
        entry(1, name="Talk"),
        entry(122, "wikibase-property", "Property"),
    )

    with pytest.raises(NamespaceLookupError, match="talk"):
        from_siteinfo(namespaces_served)


def test_the_wiki_wins_over_a_disagreeing_pin(monkeypatch):
    wiki = Namespaces(0, 1, 122, 123)
    pinned = Namespaces(120, 121, 122, 123)
    monkeypatch.setattr(namespaces, "discover", lambda: wiki)
    monkeypatch.setattr(namespaces, "from_settings", lambda: pinned)

    assert namespaces.resolve() == wiki


def test_the_pinned_value_is_used_when_siteinfo_cannot_be_read(monkeypatch):
    pinned = Namespaces(120, 121, 122, 123)

    def down():
        raise OSError("no route to the wiki")

    monkeypatch.setattr(namespaces, "discover", down)
    monkeypatch.setattr(namespaces, "from_settings", lambda: pinned)

    assert namespaces.resolve() == pinned


def test_no_pin_and_no_siteinfo_is_an_error(monkeypatch):
    def down():
        raise OSError("no route to the wiki")

    monkeypatch.setattr(namespaces, "discover", down)
    monkeypatch.setattr(namespaces, "from_settings", lambda: None)

    with pytest.raises(OSError):
        namespaces.resolve()


def test_the_wiki_is_read_once_for_many_writers(monkeypatch):
    """The constructor resolves; the cache makes every later writer a dict lookup."""
    from arw.db import fast_wbi

    current = served()
    reads = []
    monkeypatch.setattr(namespaces, "discover", lambda: reads.append(1) or current)

    for _ in range(3):
        fast_wbi.FastWbi()

    assert len(reads) == 1


def test_a_pin_skips_the_wiki(monkeypatch):
    from arw.db import constants, fast_wbi

    current = served()
    monkeypatch.setattr(
        namespaces,
        "discover",
        lambda: pytest.fail("the wiki was read although the caller pinned the namespaces"),
    )

    fast_wbi.FastWbi(namespaces=current)

    assert (constants.ITEM.namespace, constants.ITEM.talk_namespace) == (
        current.item,
        current.item_talk,
    )
