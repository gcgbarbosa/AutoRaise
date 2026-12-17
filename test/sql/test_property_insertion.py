"""Round-trip test for new properties, written as SQL rows.

The same test as ``test/api/test_property_insertion.py``, with one line changed: the
write goes through ``support.write`` (``FastWbi``) instead of ``new_property.write()``.
Both files read the property back with ``wbi.property.get``, so the assertions hold
what the API serves.

Two rules of this instance shape the test. A property label is unique across
properties in a language, description or not, so every label carries a per-run token.
And the datatype is fixed when the property is created, so each property is written
once, with the datatype it will keep.

The one check the API suite makes that this suite cannot: the API refuses a datatype
the instance does not offer. That list lives in `LocalSettings.php`, not in the
tables, so the writer cannot know it and writes the datatype it is given.
"""

import re
from uuid import uuid4

import pytest
from support import write
from wikibaseintegrator import WikibaseIntegrator
from wikibaseintegrator.wbi_enums import WikibaseDatatype
from wikibaseintegrator.wbi_exceptions import ModificationFailed, MWApiError

from arw.authenticator import WikibaseAuthenticator

pytestmark = pytest.mark.integration

TOKEN = uuid4().hex[:8]

PROPERTY_ID = re.compile(r"^P[1-9][0-9]*$")

# The datatypes this instance accepts, from its siteinfo and from what its API took.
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
)

# The rest of the enum, which the API refuses. The writer cannot and does not check
# this list; the enum check below keeps the two tuples together.
REFUSED_DATATYPES = (
    WikibaseDatatype.ENTITYSCHEMA,
    WikibaseDatatype.FORM,
    WikibaseDatatype.LEXEME,
    WikibaseDatatype.MATH,
    WikibaseDatatype.MUSICALNOTATION,
    WikibaseDatatype.SENSE,
)


@pytest.fixture(scope="module")
def wbi() -> WikibaseIntegrator:
    """The read-back needs the API; the write does not."""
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
    """The id the writer allocated, checked against the shape of a P-id."""
    assert written is not None, "the writer returned no property id"
    assert PROPERTY_ID.match(written), written

    return written


def stored_property(wbi: WikibaseIntegrator, written):
    """The property as the API serves it back, not as the writer stored it."""
    return wbi.property.get(written_id(written))


def test_every_datatype_of_the_enum_is_covered():
    """A datatype the library adds must be placed in one of the two tuples."""
    assert set(ACCEPTED_DATATYPES) | set(REFUSED_DATATYPES) == set(WikibaseDatatype)
    assert not set(ACCEPTED_DATATYPES) & set(REFUSED_DATATYPES)


@pytest.mark.parametrize("datatype", ACCEPTED_DATATYPES, ids=lambda d: d.name)
def test_property_of_each_accepted_datatype_round_trips(wbi, datatype):
    """One property per datatype, with the datatype kept as it was written.

    The datatype is the row of `wb_property_info` that the writer adds, and this
    read is what proves the wiki serves that row as a property's datatype.
    """
    label = f"Property of datatype {datatype.value} {TOKEN}"
    description = f"A {datatype.value} property {TOKEN}"

    written = write(property_with(wbi, datatype, label, description).get_json())
    stored = stored_property(wbi, written)

    assert written_id(written) == stored.id
    assert stored.datatype == datatype
    assert stored.get_json()["datatype"] == datatype.value
    assert stored.labels.get("en") == label
    assert stored.descriptions.get("en") == description


def test_missing_datatype_is_refused(wbi):
    """A property has no default datatype: the writer refuses one that has none."""
    with pytest.raises(MWApiError) as refusal:
        write(
            property_with(
                wbi, None, f"No datatype {TOKEN}", f"Without a datatype {TOKEN}"
            ).get_json()
        )

    assert refusal.value.code == "param-illegal"
    assert "wikibase-api-not-recognized-datatype" in refusal.value.messages_names


def test_duplicate_label_is_refused(wbi):
    """A label repeats nowhere in a language, and the message names the holder."""
    label = f"Duplicate label {TOKEN}"

    first = write(
        property_with(
            wbi, WikibaseDatatype.STRING, label, f"First property {TOKEN}"
        ).get_json()
    )

    with pytest.raises(MWApiError) as refusal:
        write(
            property_with(
                wbi, WikibaseDatatype.STRING, label, f"Another description {TOKEN}"
            ).get_json()
        )

    assert refusal.value.code == "failed-save"
    assert "wikibase-validator-label-conflict" in refusal.value.messages_names
    assert refusal.value.get_conflicting_entity_ids == [first]
    assert set(refusal.value.get_languages) == {"en"}


def test_duplicate_label_and_description_in_another_language_is_allowed(wbi):
    """The uniqueness of a label reaches across properties, not across languages."""
    label = f"Other language {TOKEN}"
    description = f"Another language {TOKEN}"

    write(
        property_with(wbi, WikibaseDatatype.STRING, label, description, language="en").get_json()
    )
    written = write(
        property_with(wbi, WikibaseDatatype.STRING, label, description, language="fr").get_json()
    )
    stored = stored_property(wbi, written)

    assert stored.labels.get("fr") == label
    assert stored.descriptions.get("fr") == description


def test_label_equal_to_description_is_refused(wbi):
    """Wikibase refuses a language whose label and description are the same text."""
    text = f"Same text {TOKEN}"

    with pytest.raises(ModificationFailed) as refusal:
        write(property_with(wbi, WikibaseDatatype.STRING, text, text).get_json())

    assert refusal.value.code == "modification-failed"
    assert "wikibase-validator-label-equals-description" in refusal.value.messages_names
    assert "en" in refusal.value.info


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
    written = write(property_with(wbi, WikibaseDatatype.STRING, label, description).get_json())
    stored = stored_property(wbi, written)

    assert stored.labels.get("en") == label
    assert stored.descriptions.get("en") == description
