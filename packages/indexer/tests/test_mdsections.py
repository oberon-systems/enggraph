"""What a Markdown heading says it holds, and the runs of lines it is found by."""

from __future__ import annotations

from enggraph.indexer.parsers.mdsections import (
    PIECE_LINES,
    document_summary,
    section_values,
)

GUIDE = """---
title: Guide
---

# Guide

Runs the shop. It has two parts.

## Install

Run **make install** with the [stack](https://example.com/stack) up.

```bash
# not a heading
make install
```

### Upgrade

Take a backup first.

### Rollback

Restore it.

## Options

- `--fast` skips the checks
- `--dry-run` prints the plan
- `--quiet`
- `--verbose`
- `--color`
- `--no-color`

## Reference

| Name | Value |
| ---- | ----- |
"""


def values(content: str) -> dict[str, object]:
    """Read the sections of a document, by heading name."""
    return {value.name: value for value in section_values(content)}


def test_a_section_is_summarized_by_its_first_paragraph() -> None:
    """Markup and link targets are left out; the words stay."""
    install = values(GUIDE)["Install"]
    assert install.summary == (
        "Run make install with the stack up. Subsections: Upgrade, Rollback"
    )


def test_a_title_is_summarized_by_its_introduction_alone() -> None:
    """The sections below an H1 are not part of its own text."""
    guide = values(GUIDE)["Guide"]
    assert guide.summary == "Runs the shop. It has two parts."
    assert [piece[:2] for piece in guide.pieces] == [(5, 7)]


def test_a_title_with_no_introduction_names_its_sections() -> None:
    """A title followed at once by a section is described by what it holds."""
    title = values("# Guide\n\n## Install\n\nText.\n\n## Options\n")["Guide"]
    assert title.summary == "Subsections: Install, Options"


def test_a_section_opening_with_a_list_names_its_first_items() -> None:
    """Six items, five named."""
    options = values(GUIDE)["Options"]
    assert options.summary.startswith("list of 6: --fast skips the checks, --dry-run")
    assert options.summary.endswith(", ...")


def test_a_section_with_no_prose_says_what_it_opens_with() -> None:
    """A table is named as one."""
    assert values(GUIDE)["Reference"].summary == "table"


def test_a_heading_in_code_or_front_matter_is_no_section() -> None:
    """Only real headings are named."""
    assert set(values(GUIDE)) == {"Guide", "Install", "Options", "Reference"}


def test_an_h2_holds_the_words_and_lines_of_what_is_below_it() -> None:
    """The run carries the names of the subsections it covers."""
    install = values(GUIDE)["Install"]
    assert [piece[:2] for piece in install.pieces] == [(9, 24)]
    words = install.pieces[0][2]
    assert words.splitlines()[0] == "Install Upgrade Rollback"
    assert "Take a backup first." in words


def test_a_long_section_is_cut_into_runs_at_a_blank_line() -> None:
    """No run is longer than PIECE_LINES, and each names its subsection."""
    body = "\n".join(f"line {number}\n" for number in range(60))
    content = f"## Long\n\n### Part\n\n{body}\n"
    pieces = values(content)["Long"].pieces
    assert all(end - start < PIECE_LINES for start, end, _ in pieces)
    assert pieces[0][0] == 1 and len(pieces) > 1
    assert all(words.startswith("Long Part") for _, _, words in pieces)


def test_a_heading_named_twice_keeps_the_runs_of_both() -> None:
    """One node, the summary of the first section."""
    content = "## Notes\n\nFirst.\n\n## Other\n\nX.\n\n## Notes\n\nSecond.\n"
    notes = values(content)["Notes"]
    assert notes.summary == "First."
    assert [piece[:2] for piece in notes.pieces] == [(1, 3), (9, 11)]


def test_an_empty_section_says_so() -> None:
    """A heading with nothing below it."""
    assert values("## Empty\n## Next\n\nText.\n")["Empty"].summary == "empty"


def test_a_document_is_named_by_its_title_first_sentence_and_sections() -> None:
    """The file summary a model has not replaced yet."""
    assert document_summary(GUIDE, "Guide") == (
        "Guide: Runs the shop. Sections: Install, Options, Reference"
    )


def test_a_document_with_no_title_opens_with_its_first_sentence() -> None:
    """Prose before the first heading stands in for the title."""
    content = "Notes on the shop. More.\n\n## Install\n\nX.\n"
    assert document_summary(content, "") == "Notes on the shop. Sections: Install"
