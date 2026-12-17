"""The refusals a writer makes, in the shape the API returns them.

The writer checks, before the first `INSERT`, the things the API checks before it
saves. It raises the same exception class with the same `error_dict`, so a caller can
move between `write()` and `FastWbi().write()` without changing its error handling:
`code`, `info`, `messages_names`, `get_conflicting_entity_ids` and `get_languages` all
hold the same values.

Each dict here was copied from the response of a real API write that the guard
refused.
"""

from wikibaseintegrator.wbi_exceptions import ModificationFailed, MWApiError


def _message(name: str, parameters: list[str], text: str) -> dict:
    return {"name": name, "parameters": parameters, "html": {"*": text}}


def _refusal(error_dict: dict) -> MWApiError:
    """The class `wikibaseintegrator` raises for a code: one code gets its own class."""
    if error_dict["code"] == "modification-failed":
        return ModificationFailed(error_dict)

    return MWApiError(error_dict)


def not_recognized_datatype() -> MWApiError:
    """A property was given no datatype, or a name the wiki does not know."""
    text = "A datatype was expected, but either missing or not recognized."

    return _refusal(
        {
            "code": "param-illegal",
            "info": text,
            "messages": [_message("wikibase-api-not-recognized-datatype", [], text)],
        }
    )


def label_equals_description(language: str) -> MWApiError:
    """Both entity types refuse a language whose label and description agree."""
    text = f"Label and description for language code {language} can not have the same value."

    return _refusal(
        {
            "code": "modification-failed",
            "info": text,
            "messages": [_message("wikibase-validator-label-equals-description", [language], text)],
        }
    )


def label_with_description_conflict(
    label: str, language: str, entity_id: str
) -> MWApiError:
    """An item already carries this label with this description, in this language."""
    reference = f"[[Item:{entity_id}|{entity_id}]]"
    text = (
        f'Item {reference} already has label "{label}" associated with language code '
        f"{language}, using the same description text."
    )

    return _refusal(
        {
            "code": "modification-failed",
            "info": text,
            "messages": [
                _message(
                    "wikibase-validator-label-with-description-conflict",
                    [label, language, reference],
                    text,
                )
            ],
        }
    )


def label_conflict(label: str, language: str, entity_id: str) -> MWApiError:
    """A property already carries this label in this language.

    A property is referenced by its label, so its label is unique on its own, with
    no description in the pair. The API reports it inside a `failed-save`.
    """
    reference = f"[[Property:{entity_id}|{entity_id}]]"
    info = "The save has failed."
    text = (
        f'Property {reference} already has label "{label}" associated with language '
        f"code {language}."
    )

    return _refusal(
        {
            "code": "failed-save",
            "info": info,
            "messages": [
                _message("wikibase-api-failed-save", [], info),
                _message("wikibase-validator-label-conflict", [label, language, reference], text),
            ],
        }
    )


def no_such_property(property_id: str) -> MWApiError:
    """A snak names a property the wiki does not hold."""
    reference = f"[[Property:{property_id}|{property_id}]]"
    text = f"Property {reference} not found"

    return _refusal(
        {
            "code": "modification-failed",
            "info": text,
            "messages": [_message("wikibase-validator-no-such-property", [reference], text)],
        }
    )


def no_such_entity(entity_type: str, entity_id: str) -> MWApiError:
    """A value names an entity the wiki does not hold."""
    title = entity_type.capitalize()
    reference = f"[[{title}:{entity_id}|{entity_id}]]"
    text = f"{reference} not found"

    return _refusal(
        {
            "code": "modification-failed",
            "info": text,
            "messages": [_message("wikibase-validator-no-such-entity", [reference], text)],
        }
    )


def bad_value_type(given: str, expected: str) -> MWApiError:
    """A claim value is not of the type its property carries."""
    text = f"Bad value type {given}, expected {expected}"

    return _refusal(
        {
            "code": "modification-failed",
            "info": text,
            "messages": [_message("wikibase-validator-bad-value-type", [given, expected], text)],
        }
    )


def invalid_rank(rank: str) -> MWApiError:
    """A statement carries a rank that is not normal, preferred or deprecated."""
    text = f"The rank {rank} is not a valid rank."

    return _refusal(
        {
            "code": "invalid-claim",
            "info": text,
            "messages": [_message("wikibase-api-invalid-claim", [text], text)],
        }
    )
