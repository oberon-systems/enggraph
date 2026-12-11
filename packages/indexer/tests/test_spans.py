"""The lines a parser gives an entity whose id names none."""

from __future__ import annotations

from enggraph.indexer.parsers.languages import BashParser, PuppetParser

SCRIPT = """#!/bin/sh
# Writes the environment file.
write_env() {
  echo "ALPHA=1" > .env
}

main() { write_env; }
"""

MANIFEST = """class alpha::web (
  $port = 80,
) {
  package { 'nginx': ensure => installed }
}

define alpha::site($root) {
}
"""


def spans(entities: list[dict[str, str]]) -> dict[str, tuple[str, str] | None]:
    """Key each entity's lines by its name, None for an entity without."""
    return {
        entity["name"]: (entity["line"], entity["end_line"])
        if "line" in entity
        else None
        for entity in entities
    }


def test_a_shell_function_spans_its_body() -> None:
    """The model reads the function, not the whole script."""
    assert spans(BashParser().get_entities(SCRIPT, "run.sh")) == {
        "write_env": ("3", "5"),
        "main": ("7", "7"),
    }


def test_a_puppet_declaration_spans_its_body_and_a_resource_does_not() -> None:
    """A class or a define is worth a model's call; each resource is not."""
    found = spans(PuppetParser().get_entities(MANIFEST, "init.pp"))
    assert found["alpha::web"] == ("1", "5")
    assert found["alpha::site"] == ("7", "8")
    resources = [name for name in found if name not in ("alpha::web", "alpha::site")]
    assert resources
    assert all(found[name] is None for name in resources)
