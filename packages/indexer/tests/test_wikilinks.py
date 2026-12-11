"""Wiki links between notes: [[Note]] read out of Markdown and resolved."""

from __future__ import annotations

from enggraph.indexer.parsers import get_parser
from enggraph.indexer.parsers.wikilinks import wiki_targets
from enggraph.indexer.resolution import (
    NoteIndex,
    has_placeholder,
    resolve_file_target,
)

ALPHA = """# Alpha

Deployed as [[Beta|the backend]], set up by [[Gamma#Setup]].
| step | [[Delta\\|d]] |
![[img/diagram.png]]
"""

BETA = """# Beta

Called by [[alpha]], and `[[Code]]` is no link.

```bash
[[ -f /etc/alpha ]] && echo ok
```
"""

NOTES = {
    "notes/Alpha.md",
    "notes/Beta.md",
    "archive/Beta.md",
    "guides/Gamma.md",
    "guides/old/Gamma.md",
    "Delta.markdown",
    "img/diagram.png",
}


def resolved(content: str, rel_path: str) -> list[str | None]:
    """Resolve every wiki link of a note against NOTES."""
    notes = NoteIndex(NOTES)
    relations = get_parser(rel_path).get_relations(content, rel_path)
    return [
        resolve_file_target(one["type"], one["target"], rel_path, NOTES, notes)
        for one in relations
    ]


def test_a_link_names_a_note_without_alias_heading_or_escape() -> None:
    """An alias, a heading and a table's escaped pipe all leave the note's name."""
    assert wiki_targets(ALPHA) == ["Beta", "Gamma", "Delta", "img/diagram.png"]


def test_code_holds_no_link() -> None:
    """Inline code and a fenced shell test are not notes."""
    assert wiki_targets(BETA) == ["alpha"]


def test_two_notes_link_each_other_one_by_alias() -> None:
    """Beside the linking note first, then the shallower, case ignored."""
    assert resolved(ALPHA, "notes/Alpha.md") == [
        "notes/Beta.md",
        "guides/Gamma.md",
        "Delta.markdown",
        "img/diagram.png",
    ]
    assert resolved(BETA, "notes/Beta.md") == ["notes/Alpha.md"]


def test_a_link_with_a_folder_picks_that_note() -> None:
    """[[archive/Beta]] names the one note whose path ends so."""
    notes = NoteIndex(NOTES)
    found = resolve_file_target(
        "links_to", "archive/Beta", "notes/Alpha.md", NOTES, notes
    )
    assert found == "archive/Beta.md"


def test_a_link_to_no_note_leaves_no_node() -> None:
    """An unwritten note, or prose in brackets, is dropped rather than invented."""
    notes = NoteIndex(NOTES)
    assert (
        resolve_file_target("links_to", "Omega", "notes/Alpha.md", NOTES, notes) is None
    )
    assert not has_placeholder("Omega", "notes/Alpha.md")
