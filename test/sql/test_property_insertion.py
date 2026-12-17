"""Round-trip test for new properties, written as SQL.

The same test as ``test/api/test_property_insertion.py``, with the write going
through ``FastWbi`` instead of the API. The read-back still uses the API, which is
what proves Wikibase accepts the rows.

Two rules of this instance shape the test. A property label is unique across
properties in a language, description or not, so every label carries a per-run
token. And the datatype is fixed when the property is created, so each property
is written once, with the datatype it will keep.

One difference is deliberate and documented in ``FastWbi``: the API refuses a
datatype that this instance's extensions do not offer, and the writer writes it
because that list lives in ``LocalSettings.php``. The refused-datatype test below
proves the divergence instead of hiding it.
"""

import re
from uuid import uuid4

import pytest
from support import write
from wikibaseintegrator import WikibaseIntegrator
from wikibaseintegrator.wbi_enums import WikibaseDatatype

from arw.authenticator import WikibaseAuthenticator
from arw.db.errors import FastWbiError

pytestmark = pytest.mark.integration

TOKEN = uuid4().hex[:8]

PROPERTY_ID = re.compile(r"^P[1-9][0-9]*$")

# What this instance accepts: what its API took when each datatype was tried.
ACCEPTED_DATATYPES = (
    WikibaseDatatype.COMMONSMEDIA,
    WikibaseDatatype.EDTF,
    WikibaseDatatype.EXTERNALID,
    WikibaseDatatype.GEOSHAPE,
    WikibaseDatatype.GLOBECOORDINATE,
    WikibaseDatatype.ITEM,
    WikibaseDatatype.LOCALMEDIA,
    WikibaseDatatype.MONOLINGUALTEXT,
    WikibaseDatatype.PROPERTY,
    WikibaseDatatype.QUANTITY,
    WikibaseDatatype.STRING,
    WikibaseDatatype.TABULARDATA,
    WikibaseDatatype.TIME,
    WikibaseDatatype.URL,
    WikibaseDatatype.ENTITYSCHEMA,
)

# The rest of the enum, which the API answers ``param-illegal`` for. The
# WikibaseLexeme, Math and Score extensions behind the others are not loaded on
# this stack. The writer writes them, and the API then serves each one back.
REFUSED_DATATYPES = (
    WikibaseDatatype.FORM,
    WikibaseDatatype.LEXEME,
    WikibaseDatatype.MATH,
    WikibaseDatatype.MUSICALNOTATION,
    WikibaseDatatype.SENSE,
)


@pytest.fixture(scope="module")
def wbi() -> WikibaseIntegrator:
    """Write paths need the user account, not the bot password."""
    login = WikibaseAuthenticator.login_as_user()
    assert login is not None, "login failed: check the API URL and the credentials"

    return WikibaseIntegrator(login=login)


def property_with(
    wbi: WikibaseIntegrator,
    datatype: WikibaseDatatype | None,
    label: str | None = None,
    description: str | None = None,
    language: str = "en",
):
    """An unsaved property, with the terms and the datatype that were given."""
    new_property = wbi.property.new()
    new_property.datatype = datatype

    if label is not None:
        new_property.labels.set(language, label)
    if description is not None:
        new_property.descriptions.set(language, description)

    return new_property


def written_id(written) -> str:
    """The id the writer gave a property, checked against the shape of a P-id."""
    assert written is not None, "the writer returned no id"
    assert PROPERTY_ID.match(written), written

    return written


def stored_property(wbi: WikibaseIntegrator, written):
    """The property as the API serves it back, not as it was sent."""
    return wbi.property.get(written_id(written))


def test_every_datatype_of_the_enum_is_covered():
    """A datatype the library adds must be placed in one of the two tuples."""
    assert set(ACCEPTED_DATATYPES) | set(REFUSED_DATATYPES) == set(WikibaseDatatype)
    assert not set(ACCEPTED_DATATYPES) & set(REFUSED_DATATYPES)


@pytest.mark.parametrize("datatype", ACCEPTED_DATATYPES, ids=lambda d: d.name)
def test_property_of_each_accepted_datatype_round_trips(wbi, datatype):
    """One property per datatype, with the datatype kept as it was written."""
    label = f"Property of datatype {datatype.value} {TOKEN}"
    description = f"A {datatype.value} property {TOKEN}"

    written = write(property_with(wbi, datatype, label, description).get_json())
    stored = stored_property(wbi, written)

    assert written_id(written) == stored.id
    assert stored.datatype == datatype
    assert stored.get_json()["datatype"] == datatype.value
    assert stored.labels.get("en") == label
    assert stored.descriptions.get("en") == description


@pytest.mark.parametrize("datatype", REFUSED_DATATYPES, ids=lambda d: d.name)
def test_the_writer_writes_a_datatype_the_api_refuses(wbi, datatype):
    """The documented divergence: the writer writes what it is given.

    The list of datatypes the API accepts lives in ``LocalSettings.php``, not in
    the tables the writer reads, so the writer cannot know it. Wikibase then
    serves the property back like any other.
    """
    label = f"Property of datatype {datatype.value} {TOKEN}"

    written = write(
        property_with(wbi, datatype, label, f"A {datatype.value} property {TOKEN}").get_json()
    )
    stored = stored_property(wbi, written)

    assert stored.id == written
    assert stored.datatype == datatype
    assert stored.get_json()["datatype"] == datatype.value


def test_missing_datatype_is_refused(wbi):
    """A property has no default datatype: the write fails without one."""
    with pytest.raises(FastWbiError) as refusal:
        write(
            property_with(
                wbi, None, f"No datatype {TOKEN}", f"Without a datatype {TOKEN}"
            ).get_json()
        )

    assert refusal.value.code == "param-illegal"
    assert "wikibase-api-not-recognized-datatype" in refusal.value.messages_names


def test_duplicate_label_and_description_in_another_language_is_allowed(wbi):
    """The uniqueness of a label reaches across properties, not across languages."""
    label = f"Other language {TOKEN}"
    description = f"Another language {TOKEN}"

    write(
        property_with(
            wbi, WikibaseDatatype.STRING, label, description, language="en"
        ).get_json()
    )
    written = write(
        property_with(
            wbi, WikibaseDatatype.STRING, label, description, language="fr"
        ).get_json()
    )
    stored = stored_property(wbi, written)

    assert stored.labels.get("fr") == label
    assert stored.descriptions.get("fr") == description


def test_duplicate_label_with_another_description_is_refused(wbi):
    """A property clashes on its label alone, whatever its description."""
    label = f"Unique property label {TOKEN}"
    write(
        property_with(wbi, WikibaseDatatype.STRING, label, f"A first {TOKEN}").get_json()
    )

    with pytest.raises(FastWbiError) as refusal:
        write(
            property_with(
                wbi, WikibaseDatatype.STRING, label, f"A second {TOKEN}"
            ).get_json()
        )

    assert refusal.value.code == "modification-failed"
    assert "already has label" in (refusal.value.info or "")


def test_label_equal_to_description_is_refused(wbi):
    """Wikibase refuses a language whose label and description are the same text."""
    text = f"Same text {TOKEN}"

    with pytest.raises(FastWbiError) as refusal:
        write(property_with(wbi, WikibaseDatatype.STRING, text, text).get_json())

    assert refusal.value.code == "modification-failed"
    assert "wikibase-validator-label-equals-description" in refusal.value.messages_names
    assert "en" in str(refusal.value.info)


@pytest.mark.parametrize(
    ("label", "description"),
    [
        pytest.param(None, None, id="no-terms"),
        pytest.param(f"Label only {TOKEN}", None, id="label-only"),
        pytest.param(None, f"Description only {TOKEN}", id="description-only"),
    ],
)
def test_terms_are_optional(wbi, label, description):
    """A property holds no label, no description, or either one on its own."""
    written = write(
        property_with(wbi, WikibaseDatatype.STRING, label, description).get_json()
    )
    stored = stored_property(wbi, written)

    assert stored.labels.get("en") == label
    assert stored.descriptions.get("en") == description


def test_writing_an_existing_entity_is_refused(wbi):
    """This writer creates; it does not edit. An input with an id is refused."""
    written = write(
        property_with(
            wbi, WikibaseDatatype.STRING, f"Fixed datatype {TOKEN}", f"Written once {TOKEN}"
        ).get_json()
    )

    entity = stored_property(wbi, written).get_json()
    with pytest.raises(FastWbiError) as refusal:
        write(entity)

    assert "must not carry an id" in str(refusal.value)
