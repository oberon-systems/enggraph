"""Read what each H1 and H2 section of a Markdown document holds.

A heading node keeps a short summary of its section, taken from the author's
own first paragraph, and the words of the section by runs of lines, so a
section is found by search and its lines are read from the tree.

The document is read line by line: the tree-sitter Markdown grammar yields
trees whose deeper nodes crash the binding when walked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from enggraph.core.config import MAX_SUMMARY_LENGTH
from enggraph.indexer.parsers.base import KeyValue

PARAGRAPH_CHARS = 200
ITEM_CHARS = 40
SUMMARY_ITEMS = 5
SUMMARY_SECTIONS = 8
PIECE_LINES = 40
PIECE_FLOOR = 24
SECTION_WORDS_LIMIT = 64 * 1024
FILE_WORDS_LIMIT = 512 * 1024
EMPTY = "empty"

NODE_LEVELS = (1, 2)
ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FRONT_MATTER = ("---", "+++")
LIST_ITEM = re.compile(r"^( *)(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)(?:\[[ xX]\][ \t]+)?")
LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
EMPHASIS = re.compile(r"\*\*|__|`")
WHITESPACE = re.compile(r"\s+")
SENTENCE = re.compile(r"(.+?[.!?])(\s|$)")


@dataclass(frozen=True)
class Heading:
    """An atx heading: its line, counted from 1, its level and its name."""

    line: int
    level: int
    name: str


@dataclass(frozen=True)
class Section:
    """The lines of one heading: its own, and all of them with those below."""

    heading: Heading
    own_last: int
    last: int


def scan(lines: list[str]) -> tuple[list[Heading], set[int], int]:
    """Return the atx headings, the lines inside code, and where the body starts."""
    headings: list[Heading] = []
    hidden: set[int] = set()
    fence = ""
    start = 0
    if lines and lines[0].strip() in FRONT_MATTER:
        closing = lines[0].strip()
        for index in range(1, len(lines)):
            if lines[index].strip() in (closing, "..."):
                start = index + 1
                break
    for index in range(start, len(lines)):
        line = lines[index]
        opened = FENCE.match(line)
        if fence:
            hidden.add(index + 1)
            if (
                opened
                and opened.group(1)[0] == fence[0]
                and len(opened.group(1)) >= len(fence)
                and not line.strip().lstrip(fence[0])
            ):
                fence = ""
            continue
        if opened:
            fence = opened.group(1)
            hidden.add(index + 1)
            continue
        heading = ATX.match(line)
        if heading:
            name = (heading.group(2) or "").strip()
            headings.append(Heading(index + 1, len(heading.group(1)), name))
    return headings, hidden, start + 1


def sections(lines: list[str], headings: list[Heading]) -> list[Section]:
    """Return the section of every heading, in document order."""
    found = []
    for at, heading in enumerate(headings):
        later = headings[at + 1 :]
        own_end = later[0].line - 1 if later else len(lines)
        closing = next(
            (h.line - 1 for h in later if h.level <= heading.level), len(lines)
        )
        found.append(
            Section(
                heading,
                _trim(lines, heading.line, own_end),
                _trim(lines, heading.line, closing),
            )
        )
    return found


def _trim(lines: list[str], first: int, last: int) -> int:
    while last > first and not lines[last - 1].strip():
        last -= 1
    return last


def _plain(text: str) -> str:
    text = LINK.sub(r"\1", text)
    return WHITESPACE.sub(" ", EMPHASIS.sub("", text)).strip()


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 3].rsplit(" ", 1)[0]
    return f"{cut or text[: limit - 3]}..."


def _list(lines: list[str], first: int, last: int) -> str:
    indent = len(LIST_ITEM.match(lines[first - 1]).group(1))
    items: list[str] = []
    blank = False
    for number in range(first, last + 1):
        line = lines[number - 1]
        item = LIST_ITEM.match(line)
        if item and len(item.group(1)) == indent:
            items.append(line[item.end() :])
        elif not line.strip():
            blank = True
            continue
        elif blank and len(line) - len(line.lstrip()) <= indent:
            break
        blank = False
    labels = [_clip(_plain(item), ITEM_CHARS) for item in items[:SUMMARY_ITEMS]]
    more = ", ..." if len(items) > SUMMARY_ITEMS else ""
    return (
        f"list of {len(items)}: {', '.join(label for label in labels if label)}{more}"
    )


def lead(lines: list[str], hidden: set[int], first: int, last: int) -> str:
    """Say what lines first..last open with: a paragraph, a list, or its kind."""
    for number in range(first, last + 1):
        line = lines[number - 1]
        text = line.strip()
        if not text:
            continue
        if number in hidden:
            return "code block"
        if text.startswith("|"):
            return "table"
        if text.startswith(">"):
            return "quote"
        if text.startswith("<"):
            return "HTML block"
        if LIST_ITEM.match(line):
            return _list(lines, number, last)
        if line.startswith("    "):
            return "code block"
        paragraph = []
        for later in range(number, last + 1):
            words = lines[later - 1].strip()
            if not words or later in hidden or ATX.match(lines[later - 1]):
                break
            paragraph.append(words)
        return _clip(_plain(" ".join(paragraph)), PARAGRAPH_CHARS)
    return ""


def _listing(head: str, names: list[str]) -> str:
    shown = ", ".join(names[:SUMMARY_SECTIONS])
    extra = len(names) - SUMMARY_SECTIONS
    return f"{head}: {shown}{f', +{extra} more' if extra > 0 else ''}"


def summarize_section(
    lines: list[str], hidden: set[int], headings: list[Heading], section: Section
) -> str:
    """Summarize a section by its first paragraph and the sections below it."""
    heading = section.heading
    opening = lead(lines, hidden, heading.line + 1, section.own_last)
    below = [
        h.name
        for h in headings
        if heading.line < h.line <= section.last
        and h.level == heading.level + 1
        and h.name
    ]
    if not below or (heading.level == 1 and opening):
        text = opening
    else:
        listing = _listing("Subsections", below)
        text = f"{opening} {listing}" if opening else listing
    return _clip(text or EMPTY, MAX_SUMMARY_LENGTH)


def _cut(
    lines: list[str], hidden: set[int], starts: set[int], start: int, end: int
) -> int:
    limit = start + PIECE_LINES - 1
    if limit >= end:
        return end
    for line in range(limit, start + PIECE_FLOOR - 1, -1):
        if line + 1 in starts or (not lines[line - 1].strip() and line not in hidden):
            return line
    return limit


def section_pieces(
    lines: list[str], hidden: set[int], headings: list[Heading], section: Section
) -> list[tuple[int, int, str]]:
    """Return the runs of a section, at most PIECE_LINES lines, with their words.

    An H1 section is its introduction alone; an H2 one holds what is below it.
    """
    heading = section.heading
    end = section.own_last if heading.level == 1 else section.last
    inside = [h for h in headings if heading.line <= h.line <= end]
    starts = {h.line for h in inside}
    pieces: list[tuple[int, int, str]] = []
    start = heading.line
    while start <= end:
        stop = _cut(lines, hidden, starts, start, end)
        current = [h for h in inside if h.line <= start][-1:]
        path = [heading.name] + [
            h.name
            for h in [*current, *(h for h in inside if start < h.line <= stop)]
            if h is not heading and h.name
        ]
        body = lines[start - 1 : stop]
        if any(line.strip() for line in body):
            words = "\n".join([" ".join(dict.fromkeys(path)), *body])
            pieces.append((start, stop, words))
        start = stop + 1
    return pieces


def section_values(content: str) -> list[KeyValue]:
    """Return what every H1 and H2 section holds, one entry per heading name.

    A heading named again later in the file adds its runs to the first one's.
    """
    lines = content.splitlines()
    headings, hidden, _ = scan(lines)
    found: dict[str, KeyValue] = {}
    spent = 0
    for section in sections(lines, headings):
        name = section.heading.name
        if section.heading.level not in NODE_LEVELS or not name:
            continue
        pieces: list[tuple[int, int, str]] = []
        own = 0
        if spent < FILE_WORDS_LIMIT:
            for piece in section_pieces(lines, hidden, headings, section):
                own += len(piece[2])
                if own > SECTION_WORDS_LIMIT:
                    break
                pieces.append(piece)
            spent += own
        earlier = found.get(name)
        if earlier is None:
            summary = summarize_section(lines, hidden, headings, section)
            found[name] = KeyValue(name, summary, tuple(pieces))
        else:
            found[name] = earlier._replace(pieces=earlier.pieces + tuple(pieces))
    return list(found.values())


def document_summary(content: str, title: str) -> str:
    """Name a document by its title, its first sentence and its H2 sections."""
    lines = content.splitlines()
    headings, hidden, body = scan(lines)
    found = sections(lines, headings)
    first = next((s for s in found if s.heading.level == 1), None)
    if first is not None:
        opening = lead(lines, hidden, first.heading.line + 1, first.own_last)
    else:
        end = headings[0].line - 1 if headings else len(lines)
        opening = lead(lines, hidden, body, end)
    sentence = SENTENCE.match(opening)
    if sentence and not opening.startswith("list of"):
        opening = sentence.group(1)
    if opening == title:
        opening = ""
    names = [s.heading.name for s in found if s.heading.level == 2 and s.heading.name]
    parts = [f"{title}: {opening}" if title and opening else title or opening]
    if names:
        parts.append(_listing("Sections", names))
    return _clip(" ".join(part for part in parts if part), MAX_SUMMARY_LENGTH)
