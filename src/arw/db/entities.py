"""The entity JSON the writer accepts, and the blob it stores.

The input is what `WikibaseIntegrator.get_json()` builds before a write: the terms,
the claims, the type, and for a property its datatype. The writer sends nothing
through the API, so it takes that JSON itself.

Two shapes are dropped here, because the API drops them: the `datatype` key of a
snak, and a reference that holds no snak. Two are refused by name, because the API
computes them: an entity `id`, a statement `id`, and a snak `hash`. An order list
that the caller populated is refused too: the wiki derives `qualifiers-order` and
`snaks-order` from the map order, and only the writer that derives them the same
way produces the same blob.

The stored blob is not this input re-encoded. It is the canonical entity: the keys
in Wikibase's order, the datavalues in their stored shape, an empty map as `[]`, and
every snak and reference carrying the hash the wiki computes.
"""

from dataclasses import dataclass, field

from arw.db import datavalues, errors
from arw.db.constants import ALIAS, DESCRIPTION, ITEM, LABEL, PROPERTY, EntityKind
from arw.db.serialization import php_json_encode, php_serialize

ALLOWED_KEYS = {
    "item": frozenset({"type", "labels", "descriptions", "aliases", "claims", "sitelinks"}),
    "property": frozenset({"type", "labels", "descriptions", "aliases", "claims", "datatype"}),
}

RANKS = ("normal", "preferred", "deprecated")

SNAK_KEYS = frozenset({"snaktype", "property", "datatype", "datavalue"})
STATEMENT_KEYS = frozenset(
    {"mainsnak", "type", "rank", "qualifiers", "qualifiers-order", "references"}
)
REFERENCE_KEYS = frozenset({"snaks", "snaks-order"})


def _refuse_unknown(mapping: dict, allowed: frozenset, where: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ValueError(f"{where} carries {', '.join(unknown)}, which this writer does not reproduce")


def _language_terms(mapping, where: str) -> dict[str, str]:
    """A label or description map: one term for each language."""
    if not isinstance(mapping, dict):
        raise TypeError(f"{where} must be an object keyed by language")

    terms = {}
    for language, term in mapping.items():
        if not isinstance(language, str) or not language:
            raise ValueError(f"{where} has a language key that is not a language code")
        if not isinstance(term, dict):
            raise TypeError(f"{where}[{language}] must be an object")
        _refuse_unknown(term, frozenset({"language", "value"}), f"{where}[{language}]")
        if "value" not in term or not isinstance(term["value"], str):
            raise ValueError(f"{where}[{language}] holds no text")
        if term.get("language", language) != language:
            raise ValueError(f"{where}[{language}] names another language")

        terms[language] = term["value"]

    return terms


def _language_aliases(mapping, where: str) -> dict[str, list[str]]:
    """An alias map: a list of terms for each language."""
    if not isinstance(mapping, dict):
        raise TypeError(f"{where} must be an object keyed by language")

    aliases = {}
    for language, terms in mapping.items():
        if not isinstance(language, str) or not language:
            raise ValueError(f"{where} has a language key that is not a language code")
        if not isinstance(terms, list):
            raise TypeError(f"{where}[{language}] must be a list of terms")

        values = []
        for term in terms:
            if not isinstance(term, dict):
                raise TypeError(f"{where}[{language}] holds an item that is not a term")
            _refuse_unknown(term, frozenset({"language", "value"}), f"{where}[{language}]")
            if "value" not in term or not isinstance(term["value"], str):
                raise ValueError(f"{where}[{language}] holds no text")
            if term.get("language", language) != language:
                raise ValueError(f"{where}[{language}] names another language")
            values.append(term["value"])

        aliases[language] = values

    return aliases


def _snaks(mapping, where: str) -> dict[str, list[dict]]:
    """A qualifier or reference snak map, reduced to what the writer stores."""
    if not isinstance(mapping, dict):
        raise TypeError(f"{where} must be an object keyed by property")

    snaks = {}
    for property_id, group in mapping.items():
        if not isinstance(group, list):
            raise TypeError(f"{where}[{property_id}] must be a list of snaks")

        canonical_group = []
        for snak in group:
            if not isinstance(snak, dict):
                raise TypeError(f"{where}[{property_id}] holds an item that is not a snak")
            if "hash" in snak:
                raise ValueError(
                    f"{where}[{property_id}] carries a snak hash, which the writer computes"
                )
            _refuse_unknown(snak, SNAK_KEYS, f"{where}[{property_id}]")
            if snak.get("snaktype") != "value":
                raise ValueError(
                    f"{where}[{property_id}] is a {snak.get('snaktype')!r} snak, which this "
                    "writer refuses: it hashes under another class and writes rows of its own"
                )
            if snak.get("property") != property_id:
                raise ValueError(f"{where}[{property_id}] names another property")
            if "datavalue" not in snak:
                raise ValueError(f"{where}[{property_id}] holds no datavalue")

            value = datavalues.canonical(snak["datavalue"])
            canonical_group.append(
                {
                    "property": property_id,
                    "datavalue": value,
                    "hash": datavalues.snak_hash(property_id, value),
                }
            )

        if canonical_group:
            snaks[property_id] = canonical_group

    return snaks


def _references(references, where: str) -> list[dict]:
    """The reference list, with the empty references the API drops removed."""
    if not isinstance(references, list):
        raise TypeError(f"{where} must be a list of references")

    kept = []
    for reference in references:
        if not isinstance(reference, dict):
            raise TypeError(f"{where} holds an item that is not a reference")
        _refuse_unknown(reference, REFERENCE_KEYS, f"{where} entry")
        order = reference.get("snaks-order") or []
        if order:
            raise ValueError(
                f"{where} carries a populated snaks-order, which the writer derives from the map"
            )

        snaks = _snaks(reference.get("snaks", {}), f"{where} entry")
        if not snaks:
            continue

        kept.append(
            {
                "snaks": snaks,
                "hash": datavalues.reference_hash(
                    snak["hash"] for group in snaks.values() for snak in group
                ),
            }
        )

    return kept


def _statements(mapping, where: str) -> dict[str, list[dict]]:
    """The claims map, each statement reduced to the values the writer stores."""
    if not isinstance(mapping, dict):
        raise TypeError(f"{where} must be an object keyed by property")

    statements = {}
    for property_id, group in mapping.items():
        if not isinstance(group, list):
            raise TypeError(f"{where}[{property_id}] must be a list of statements")

        canonical_group = []
        for statement in group:
            if not isinstance(statement, dict):
                raise TypeError(f"{where}[{property_id}] holds an item that is not a statement")
            if "id" in statement:
                raise ValueError(
                    f"{where}[{property_id}] carries a statement id, which starts with the "
                    "entity number and cannot exist before the counter moves"
                )
            _refuse_unknown(statement, STATEMENT_KEYS, f"{where}[{property_id}]")
            if statement.get("type") != "statement":
                raise ValueError(f"{where}[{property_id}] is not a statement")
            rank = statement.get("rank", "normal")
            if rank not in RANKS:
                raise errors.invalid_rank(rank)

            mainsnak = statement.get("mainsnak")
            if not isinstance(mainsnak, dict):
                raise TypeError(f"{where}[{property_id}] holds no mainsnak")
            mainsnak_snaks = _snaks({property_id: [mainsnak]}, f"{where}[{property_id}]")
            if not mainsnak_snaks:
                raise ValueError(f"{where}[{property_id}] holds no value snak")

            order = statement.get("qualifiers-order") or []
            if order:
                raise ValueError(
                    f"{where}[{property_id}] carries a populated qualifiers-order, which the "
                    "writer derives from the map"
                )
            qualifiers = _snaks(
                statement.get("qualifiers", {}), f"{where}[{property_id}].qualifiers"
            )

            canonical_group.append(
                {
                    "mainsnak": mainsnak_snaks[property_id][0],
                    "rank": rank,
                    "qualifiers": qualifiers,
                    "references": _references(
                        statement.get("references") or [], f"{where}[{property_id}].references"
                    ),
                }
            )

        if canonical_group:
            statements[property_id] = canonical_group

    return statements


def _snak_json(snak: dict) -> dict:
    return {
        "snaktype": "value",
        "property": snak["property"],
        "hash": snak["hash"],
        "datavalue": snak["datavalue"],
    }


def _statement_json(statement: dict, entity_id: str) -> dict:
    """The stored statement, in the key order Wikibase writes it."""
    stored = {"mainsnak": _snak_json(statement["mainsnak"]), "type": "statement"}

    if statement["qualifiers"]:
        stored["qualifiers"] = {
            property_id: [_snak_json(snak) for snak in group]
            for property_id, group in statement["qualifiers"].items()
        }
        stored["qualifiers-order"] = list(statement["qualifiers"])

    stored["id"] = datavalues.statement_id(entity_id)
    stored["rank"] = statement["rank"]

    if statement["references"]:
        stored["references"] = [
            {
                "hash": reference["hash"],
                "snaks": {
                    property_id: [_snak_json(snak) for snak in group]
                    for property_id, group in reference["snaks"].items()
                },
                "snaks-order": list(reference["snaks"]),
            }
            for reference in statement["references"]
        ]

    return stored


@dataclass
class Entity:
    """One validated entity, ready for its id and its rows."""

    kind: EntityKind
    datatype: str | None
    labels: dict[str, str]
    descriptions: dict[str, str]
    aliases: dict[str, list[str]]
    claims: dict[str, list[dict]]
    sitelinks: dict = field(default_factory=dict)

    @property
    def terms(self) -> list[tuple[int, str, str]]:
        """Every term in the order the capture writes it: labels, descriptions, aliases."""
        terms = [(LABEL, language, text) for language, text in self.labels.items()]
        terms += [(DESCRIPTION, language, text) for language, text in self.descriptions.items()]
        terms += [
            (ALIAS, language, text)
            for language, values in self.aliases.items()
            for text in values
        ]

        return terms

    def statement_count(self) -> int:
        return sum(len(group) for group in self.claims.values())

    def blob(self, entity_id: str) -> dict:
        """The entity array: what the blob holds, and what its size serializes.

        The same structure goes to `php_json_encode` and `php_serialize`; a list is
        an empty PHP array, which the blob spells `[]`.
        """
        stored = {
            "type": self.kind.name,
        }
        if self.kind is PROPERTY:
            stored["datatype"] = self.datatype

        stored["id"] = entity_id
        stored["labels"] = {
            language: {"language": language, "value": text}
            for language, text in self.labels.items()
        } or []
        stored["descriptions"] = {
            language: {"language": language, "value": text}
            for language, text in self.descriptions.items()
        } or []
        stored["aliases"] = {
            language: [{"language": language, "value": text} for text in values]
            for language, values in self.aliases.items()
        } or []
        stored["claims"] = {
            property_id: [_statement_json(statement, entity_id) for statement in group]
            for property_id, group in self.claims.items()
        } or []

        if self.kind is ITEM:
            stored["sitelinks"] = []

        return stored

    def text(self, entity_id: str) -> str:
        """The stored blob, with PHP's escaping, as `text.old_text` holds it."""
        return php_json_encode(self.blob(entity_id))

    def size(self, entity_id: str) -> int:
        """`strlen(serialize($entityArray))`, which is what `content_size` is."""
        return len(php_serialize(self.blob(entity_id)).encode())


def parse(data: dict) -> Entity:
    """Validate one entity JSON and reduce it to the values the writer stores."""
    if not isinstance(data, dict):
        raise TypeError(f"an entity must be an object, not {type(data).__name__}")
    if "id" in data:
        raise ValueError(
            "the entity carries an id; a create names no entity, and an edit is not this writer"
        )

    entity_type = data.get("type")
    if entity_type not in ("item", "property"):
        raise ValueError(f"the entity type {entity_type!r} is not item or property")

    kind = ITEM if entity_type == "item" else PROPERTY
    _refuse_unknown(data, ALLOWED_KEYS[entity_type], f"a {entity_type}")

    for required in ("labels", "descriptions", "aliases", "claims"):
        if required not in data:
            raise ValueError(f"a {entity_type} carries no {required}")

    sitelinks = data.get("sitelinks", {})
    if entity_type == "item":
        if not isinstance(sitelinks, dict):
            raise TypeError("sitelinks must be an object")
        if sitelinks:
            raise ValueError(
                "the entity carries sitelinks, which this writer does not reproduce: a "
                "sitelink writes wb_items_per_site, and no capture of those rows exists here"
            )

    datatype = None
    if entity_type == "property":
        datatype = data.get("datatype")
        if not isinstance(datatype, str) or not datatype:
            raise errors.not_recognized_datatype()

    labels = _language_terms(data["labels"], "labels")
    descriptions = _language_terms(data["descriptions"], "descriptions")
    aliases = _language_aliases(data["aliases"], "aliases")

    for language, label in labels.items():
        if descriptions.get(language) == label:
            raise errors.label_equals_description(language)

    return Entity(
        kind=kind,
        datatype=datatype,
        labels=labels,
        descriptions=descriptions,
        aliases=aliases,
        claims=_statements(data["claims"], "claims"),
        sitelinks=sitelinks,
    )
