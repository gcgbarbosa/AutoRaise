"""Round-trip test for new properties written as rows.

The same test as ``test/api/test_property_insertion.py``, with the write going
through ``FastWbi`` instead of the API. Two rules cannot be the same, because the
writer does not know what the API knows, and the tests name them:

* the API refuses a datatype the instance does not offer, because that list lives
  in ``LocalSettings.php``. The writer writes the datatype it is given and the
  wiki serves it back, so the test asserts that divergence.
* the API keeps its datatype on a later write. The writer only creates, so a
  second datatype is a new entity on this path.
"""

import re
from uuid import uuid4

import pytest
from support import write
from wikibaseintegrator import WikibaseIntegrator
from wikibaseintegrator.wbi_enums import WikibaseDatatype

from arw.authenticator import WikibaseAuthenticator
from arw.db.fast_wbi import EntityWriteError

pytestmark = pytest.mark.integration

TOKEN = uuid4().hex[:8]

PROPERTY_ID = re.compile(r"^P[1-9][0-9]*$")

# What this instance accepts: what its API took when each datatype was tried.
ACCEPTED_DATATYPES = (
    WikibaseDatatype.COMMONSMEDIA,
    WikibaseDatatype.ENTITYSCHEMA,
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

# A datatype the API does not offer on this stack. The writer writes it, because
# the list of offered datatypes is not in the tables.
UNOFFERED_DATATYPE = WikibaseDatatype.MATH


@pytest.fixture(scope="module")
def wbi() -> WikibaseIntegrator:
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
    value = written.id
    assert value is not None, "the writer returned a property without an id"
    assert PROPERTY_ID.match(value), value

    return value


def stored_property(wbi: WikibaseIntegrator, written):
    return wbi.property.get(written_id(written))


def test_every_datatype_of_the_enum_is_covered():
    """The tuple below places the datatypes the instance offers."""
    assert set(ACCEPTED_DATATYPES) <= set(WikibaseDatatype)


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


def test_an_unoffered_datatype_is_written_and_served(wbi):
    """The API cannot create this datatype; the writer can, and the wiki serves it.

    This is the divergence the skill names: the offered datatypes live in
    ``LocalSettings.php``, not in a table, so the writer cannot check them.
    """
    label = f"Unffered datatype {TOKEN}"

    written = write(
        property_with(wbi, UNOFFERED_DATATYPE, label, f"A {label} property").get_json()
    )
    stored = stored_property(wbi, written)

    assert stored.get_json()["datatype"] == UNOFFERED_DATATYPE.value


def test_missing_datatype_is_refused(wbi):
    """A property has no default datatype: the create fails without one."""
    with pytest.raises(EntityWriteError) as refusal:
        write(
            property_with(
                wbi, None, f"No datatype {TOKEN}", f"Without a datatype {TOKEN}"
            ).get_json()
        )

    assert refusal.value.info == "A property needs a datatype."


def test_duplicate_label_is_refused(wbi):
    """A label repeats nowhere in a language, and the message names the holder."""
    label = f"Duplicate label {TOKEN}"

    first = write(
        property_with(
            wbi, WikibaseDatatype.STRING, label, f"First property {TOKEN}"
        ).get_json()
    )

    with pytest.raises(EntityWriteError) as refusal:
        write(
            property_with(
                wbi, WikibaseDatatype.STRING, label, f"Another description {TOKEN}"
            ).get_json()
        )

    assert refusal.value.code == "failed-save"
    assert "wikibase-validator-label-conflict" in refusal.value.messages_names
    assert refusal.value.get_conflicting_entity_ids == [first.id]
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

    with pytest.raises(EntityWriteError) as refusal:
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
    written = write(
        property_with(wbi, WikibaseDatatype.STRING, label, description).get_json()
    )
    stored = stored_property(wbi, written)

    assert stored.labels.get("en") == label
    assert stored.descriptions.get("en") == description
