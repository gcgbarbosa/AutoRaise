#!/usr/bin/env python3
"""Write one parity fixture through the API or through `FastWbi`.

`parity.sh` captures one save of each path and compares them. Both paths build the
entity from the same code, so the only line that differs is the write itself: that
is the same shape as the two test suites, at the level of a binlog capture.

    parity_write.py setup  TOKEN     create the properties and the target item
    parity_write.py api    KIND TOKEN
    parity_write.py writer KIND TOKEN

`KIND` is `item`, `property`, or `claims`. The claims fixture needs the properties
that `setup` created; it reads their ids from `$PARITY_FIXTURE`. The setup writes
through `FastWbi`, outside the captured window, so a property's `wb_property_info`
row is on disk before either captured write starts.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from wikibaseintegrator import WikibaseIntegrator, datatypes
from wikibaseintegrator.models.qualifiers import Qualifiers
from wikibaseintegrator.models.references import Reference, References
from wikibaseintegrator.wbi_enums import WikibaseDatatype

from arw.authenticator import WikibaseAuthenticator
from arw.db.fast_wbi import FastWbi


def write_one(entity_json: dict) -> str:
    """Write one entity through `FastWbi` and return its id.

    `FastWbi.write` returns a list for a list, so the two return shapes are narrowed
    here rather than at each call.
    """
    written = asyncio.run(FastWbi().write(entity_json))
    assert isinstance(written, str), written

    return written


def fixture_path(token: str) -> Path:
    return Path(os.environ.get("PARITY_FIXTURE", f"/tmp/arw-parity-{token}.json"))


def setup(token: str) -> dict:
    """A target item and the four properties a claim of each shape names."""
    target = WikibaseIntegrator(login=WikibaseAuthenticator.login_as_user()).item.new()
    target.labels.set("en", f"Parity target item {token}")
    target.descriptions.set("en", f"A parity target item {token}")

    made = {"target": write_one(target.get_json())}

    for name, datatype in (
        ("main", WikibaseDatatype.STRING),
        ("qualifier", WikibaseDatatype.STRING),
        ("time", WikibaseDatatype.TIME),
        ("item", WikibaseDatatype.ITEM),
        ("identifier", WikibaseDatatype.EXTERNALID),
    ):
        property_entity = WikibaseIntegrator(
            login=WikibaseAuthenticator.login_as_user()
        ).property.new()
        property_entity.datatype = datatype
        property_entity.labels.set("en", f"Parity {name} property {token}")
        property_entity.descriptions.set("en", f"A parity {name} property {token}")
        made[name] = write_one(property_entity.get_json())

    # Link every target before a capture starts. `linktarget` and `pagelinks` are
    # get-or-create rows: the first save writes them and the second finds them, so a
    # comparison of a save that creates them with one that does not would differ for
    # a reason that is not a defect. The pre-link save is outside both windows.
    pre_link = WikibaseIntegrator(login=WikibaseAuthenticator.login_as_user()).item.new()
    pre_link.labels.set("en", f"Parity pre-link item {token}")
    pre_link.descriptions.set("en", f"A parity pre-link item {token}")
    qualifiers = Qualifiers()
    qualifiers.add(datatypes.String(prop_nr=made["qualifier"], value=f"pre-link {token}"))
    pre_link.claims.add(
        datatypes.String(prop_nr=made["main"], value=f"pre-link {token}", qualifiers=qualifiers)
    )
    pre_link.claims.add(datatypes.Time(prop_nr=made["time"], time="+2020-01-01T00:00:00Z"))
    pre_link.claims.add(datatypes.Item(prop_nr=made["item"], value=made["target"]))
    pre_link.claims.add(datatypes.ExternalID(prop_nr=made["identifier"], value=f"pre-{token}"))
    made["pre_link"] = write_one(pre_link.get_json())

    path = fixture_path(token)
    path.write_text(json.dumps(made))

    return made


def build(kind: str, token: str):
    """The entity JSON of the fixture, without a write."""
    wbi = WikibaseIntegrator(login=WikibaseAuthenticator.login_as_user())

    if kind == "item":
        new_item = wbi.item.new()
        new_item.labels.set("en", f"Capture item {token}")
        new_item.labels.set("fr", f"Élément capturé {token}")
        new_item.aliases.set("en", f"Captured {token}")
        new_item.aliases.set("fr", f"Capturé {token}")
        new_item.descriptions.set("en", f"A captured item {token}")
        new_item.descriptions.set("fr", f"Un élément capturé {token}")

        return new_item

    if kind == "property":
        new_property = wbi.property.new()
        new_property.datatype = WikibaseDatatype.STRING
        new_property.labels.set("en", f"Capture property {token}")
        new_property.labels.set("fr", f"Propriété capturée {token}")
        new_property.aliases.set("en", f"Captured property {token}")
        new_property.descriptions.set("en", f"A captured property {token}")
        new_property.descriptions.set("fr", f"Une propriété capturée {token}")

        return new_property

    if kind != "claims":
        raise SystemExit(f"unknown kind {kind!r}: use item, property, or claims")

    ids = json.loads(fixture_path(os.environ["PARITY_TOKEN"]).read_text())
    new_item = wbi.item.new()
    new_item.labels.set("en", f"Capture claim item {token}")
    new_item.labels.set("fr", f"Élément capturé {token}")
    new_item.aliases.set("en", f"Captured {token}")
    new_item.descriptions.set("en", f"A captured item with claims {token}")
    new_item.descriptions.set("fr", f"Un élément capturé avec des déclarations {token}")

    qualifiers = Qualifiers()
    qualifiers.add(datatypes.String(prop_nr=ids["qualifier"], value=f"the qualifier {token}"))
    references = References()
    for value in (f"first reference {token}", f"second reference {token}"):
        reference = Reference()
        reference.add(datatypes.String(prop_nr=ids["qualifier"], value=value))
        references.add(reference)

    new_item.claims.add(
        datatypes.String(
            prop_nr=ids["main"],
            value=f"the value {token}",
            qualifiers=qualifiers,
            references=references,
        )
    )
    new_item.claims.add(datatypes.Time(prop_nr=ids["time"], time="+2020-01-01T00:00:00Z"))
    new_item.claims.add(datatypes.Item(prop_nr=ids["item"], value=ids["target"]))
    new_item.claims.add(datatypes.ExternalID(prop_nr=ids["identifier"], value=f"ID-{token}"))

    return new_item


def main() -> int:
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)

    action = sys.argv[1]
    if action == "setup":
        print(setup(sys.argv[2]))

        return 0

    kind, token = sys.argv[2], sys.argv[3]
    new_entity = build(kind, token)
    if action == "api":
        written_id = new_entity.write().id
    elif action == "writer":
        written_id = write_one(new_entity.get_json())
    else:
        raise SystemExit(f"unknown action {action!r}: use setup, api, or writer")

    print(f"WROTE {written_id}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
