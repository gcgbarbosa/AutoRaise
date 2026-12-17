"""The entity namespaces, read from the wiki instead of configured.

`entitySources` in the wiki's `LocalSettings.php` decides which namespace holds
items and which holds properties, and Wikibase registers each entity namespace with
its content model. `siteinfo` serves that registration as `defaultcontentmodel`, so
the mapping is readable **before any entity exists** and it is the only source that
tracks a wiki that moves an entity type: the pages of the old namespace stay where
they are and the API starts reporting them as missing entities.

`ITEM_NAMESPACE` and the three settings beside it are the fallback, for a wiki whose
API cannot be reached. Discovery wins over them, because the wiki is the authority
on where it serves its entities; a disagreement is logged rather than obeyed.
"""

from dataclasses import dataclass
from functools import lru_cache

from loguru import logger

from arw.settings import settings

# `siteinfo` spells the content model, the writer spells the entity type.
ENTITY_CONTENT_MODELS = {
    "wikibase-item": "item",
    "wikibase-property": "property",
}


class NamespaceLookupError(RuntimeError):
    """`siteinfo` did not name the namespaces the writer needs."""


@dataclass(frozen=True)
class Namespaces:
    """The four namespaces an entity write touches: the page and its talk page."""

    item: int
    item_talk: int
    property: int
    property_talk: int


def from_siteinfo(namespaces: dict) -> Namespaces:
    """The namespace each entity content model is registered under.

    ``namespaces`` is the `query.namespaces` map of `action=query&meta=siteinfo`.
    Exactly one namespace declares each entity content model; a second one makes the
    mapping ambiguous and is refused rather than guessed.
    """
    found: dict[str, list[int]] = {}
    for entry in namespaces.values():
        kind = ENTITY_CONTENT_MODELS.get(entry.get("defaultcontentmodel"))
        if kind is not None:
            found.setdefault(kind, []).append(int(entry["id"]))

    for kind, numbers in sorted(found.items()):
        if len(numbers) > 1:
            raise NamespaceLookupError(
                f"siteinfo declares {kind} in several namespaces ({sorted(numbers)}): "
                "the wiki's entitySources name more than one, and the writer cannot choose"
            )

    missing = sorted(set(ENTITY_CONTENT_MODELS.values()) - set(found))
    if missing:
        raise NamespaceLookupError(
            f"siteinfo names no namespace for {missing}: the wiki serves no entity of "
            "that type, or its content models are not the ones Wikibase registers"
        )

    def talk_of(kind: str) -> int:
        subject = found[kind][0]
        if str(subject + 1) not in namespaces:
            raise NamespaceLookupError(
                f"siteinfo holds no talk namespace beside the {kind} namespace {subject}"
            )

        return subject + 1

    return Namespaces(
        item=found["item"][0],
        item_talk=talk_of("item"),
        property=found["property"][0],
        property_talk=talk_of("property"),
    )


def read(session, api_url: str, timeout: float = 30.0) -> Namespaces:
    """Read the mapping from a wiki whose session is already logged in."""
    response = session.get(
        api_url,
        params={
            "action": "query",
            "meta": "siteinfo",
            "siprop": "namespaces",
            "format": "json",
        },
        timeout=timeout,
    )
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        raise NamespaceLookupError(
            f"siteinfo refused the read: {data['error'].get('info', data['error'])}"
        )

    return from_siteinfo(data["query"]["namespaces"])


def discover() -> Namespaces:
    """Log in as the configured account and read the mapping from its wiki."""
    from arw.authenticator import WikibaseAuthenticator

    login = WikibaseAuthenticator.login_as_user()

    return read(login.session, settings.mediawiki_api_url)


def from_settings() -> Namespaces | None:
    """The four values pinned in `.env`, or `None` when any of them is unset."""
    item = settings.item_namespace
    item_talk = settings.item_talk_namespace
    property = settings.property_namespace
    property_talk = settings.property_talk_namespace
    if (
        item is None
        or item_talk is None
        or property is None
        or property_talk is None
    ):
        return None

    return Namespaces(item, item_talk, property, property_talk)


@lru_cache(maxsize=1)
def resolve() -> Namespaces:
    """The namespaces to write into: the wiki's, or the pinned values as a fallback.

    A wiki that serves entities where `.env` says it does not is a wiki that will
    report every written page as a missing entity, so the wiki wins and the pinned
    value is only a warning. The result is cached: a process writes to one wiki, and
    the login and the `siteinfo` read cost more than a dict lookup. A fallback taken
    while the API was down stays in force until the process restarts.
    """
    try:
        found = discover()
    except Exception as error:
        fallback = from_settings()
        if fallback is None:
            raise
        logger.warning(
            f"siteinfo unavailable ({error}); writing into the configured {fallback}"
        )

        return fallback

    configured = from_settings()
    if configured is not None and configured != found:
        logger.warning(f".env pins {configured}, the wiki serves {found}; using the wiki")

    return found
