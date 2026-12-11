"""Describe a file in one line, without reading it for the caller."""

from __future__ import annotations

import posixpath
import re

from enggraph.core.config import (
    COMMENT_MARKERS,
    DOCSTRING_SCAN_LINES,
    MAX_SUMMARY_LENGTH,
    SUMMARY_ENTITY_LIMIT,
    SUMMARY_SCAN_LINES,
)
from enggraph.core.identifiers import truncate
from enggraph.indexer.parsers import LockfileParser, MarkdownParser, parser_class
from enggraph.indexer.parsers.mdsections import document_summary

# The head of a code file a summary is written from, by any producer; keeping
# only that much bounds the memory of a pass over a large tree.
SUMMARY_HEAD_LINES = 80
STRING_LITERAL = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'")
DOCSTRING_PREFIX = re.compile(r"^[rRuU](?=\"\"\"|''')")


def markdown_title(content: str) -> str:
    """Return the title of a Markdown document, atx or setext style."""
    lines = content.splitlines()[:SUMMARY_SCAN_LINES]
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        # Skips blank lines, front matter fences and setext underlines.
        if not line or set(line) <= {"-", "="}:
            continue
        if line.startswith("#"):
            return line.lstrip("#").strip()
        next_line = lines[index + 1].strip() if index + 1 < len(lines) else ""
        if next_line and set(next_line) in ({"="}, {"-"}):
            return line
        # A document that opens with prose has no title to take.
        return ""
    return ""


def leading_comment(content: str) -> str:
    """Return the first line of the comment block at the top of a file.

    Only that block counts: a comment further down describes the code around
    it, not the file.
    """
    for raw_line in content.splitlines()[:SUMMARY_SCAN_LINES]:
        line = raw_line.strip()
        if not line or line.startswith("#!"):
            continue
        marker = next(
            (marker for marker in COMMENT_MARKERS if line.startswith(marker)), None
        )
        if marker is None:
            return ""
        text = line[len(marker) :].strip(" \t*/-<>!").strip("\"'").strip()
        if text:
            return text
    return ""


def pins_summary(entities: list[dict[str, str]]) -> str:
    """Say how many packages a lock file pins, and name the first of them."""
    names = [entity["name"] for entity in entities]
    listed = ", ".join(names[:SUMMARY_ENTITY_LIMIT])
    if len(names) > SUMMARY_ENTITY_LIMIT:
        listed += f", +{len(names) - SUMMARY_ENTITY_LIMIT} more"
    plural = "" if len(names) == 1 else "s"
    return f"Lock file pinning {len(names)} package{plural}" + (
        f": {listed}" if names else ""
    )


def extract_summary(rel_path: str, content: str, entities: list[dict[str, str]]) -> str:
    """Summarize a file by its title and sections, its comment, or what it declares."""
    matched = parser_class(rel_path)
    if matched is MarkdownParser:
        described = document_summary(content, markdown_title(content))
        if described:
            return truncate(described, MAX_SUMMARY_LENGTH)

    if matched is LockfileParser:
        # Its comment says only that a tool wrote it.
        return truncate(pins_summary(entities), MAX_SUMMARY_LENGTH)

    comment = leading_comment(content)
    if comment:
        return truncate(comment, MAX_SUMMARY_LENGTH)

    # No prose to quote: name what the file declares, which beats a line count
    # for deciding whether the file is worth opening.
    if entities:
        groups: dict[str, list[str]] = {}
        for entity in entities:
            groups.setdefault(entity["type"], []).append(entity["name"])
        parts = []
        for kind, names in groups.items():
            listed = ", ".join(names[:SUMMARY_ENTITY_LIMIT])
            if len(names) > SUMMARY_ENTITY_LIMIT:
                listed += f", +{len(names) - SUMMARY_ENTITY_LIMIT} more"
            parts.append(f"{kind}: {listed}")
        return truncate("; ".join(parts), MAX_SUMMARY_LENGTH)

    lines = len(content.splitlines())
    return f"{posixpath.basename(rel_path)} ({lines} line{'' if lines == 1 else 's'})"


def _comment_text(line: str) -> str | None:
    """Return the prose of a comment line, or None when it is not a comment."""
    marker = next((m for m in COMMENT_MARKERS if line.startswith(m)), None)
    if marker is None or line.startswith("#!"):
        return None
    return line[len(marker) :].strip(" \t*/-<>!#;").strip("\"'").strip()


def _comment_block(lines: list[str], start_line: int) -> tuple[int, list[str]]:
    """Return the first index and the prose of the comment block above an entity."""
    index = start_line - 2
    while index >= 0 and lines[index].strip().startswith(("@", "#[")):
        index -= 1
    block: list[str] = []
    while index >= 0:
        stripped = lines[index].strip()
        text = _comment_text(stripped)
        if text is None or stripped.startswith(('"""', "'''")):
            break
        block.append(text)
        index -= 1
    return index + 1, block[::-1]


def _comment_above(lines: list[str], start_line: int) -> str:
    """Return the first prose line of the comment block right above an entity."""
    _, block = _comment_block(lines, start_line)
    return next((text for text in block if text and not text.startswith("@")), "")


def _code_of(line: str) -> str:
    """Return a line's code with its string literals emptied and its comment cut."""
    return STRING_LITERAL.sub('""', line).split("#", 1)[0].rstrip()


def _signature_end(lines: list[str], start_line: int) -> int | None:
    """Return the index of the line whose colon closes an entity's signature."""
    depth = 0
    end = min(len(lines), start_line - 1 + DOCSTRING_SCAN_LINES)
    for at in range(start_line - 1, end):
        code = _code_of(lines[at])
        depth += sum(map(code.count, "([{")) - sum(map(code.count, ")]}"))
        if depth > 0 or code.endswith("\\"):
            continue
        return at if code.endswith(":") else None
    return None


def _docstring_open(lines: list[str], start_line: int) -> tuple[int, str, str] | None:
    """Return the index a docstring opens an entity's body at, its quote, its rest."""
    opened = _signature_end(lines, start_line)
    body = None if opened is None else opened + 1
    while body is not None and body < len(lines) and not lines[body].strip():
        body += 1
    if body is None or body >= len(lines):
        return None
    stripped = DOCSTRING_PREFIX.sub("", lines[body].strip())
    quote = next((q for q in ('"""', "'''") if stripped.startswith(q)), None)
    return None if quote is None else (body, quote, stripped[len(quote) :])


def _docstring_below(lines: list[str], start_line: int) -> str:
    """Return the first line of a docstring opening the body of an entity."""
    opening = _docstring_open(lines, start_line)
    if opening is None:
        return ""
    body, quote, rest = opening
    text = rest.split(quote, 1)[0].strip()
    if not text and body + 1 < len(lines):
        text = lines[body + 1].strip().split(quote, 1)[0].strip()
    return text


def _docstring_span(lines: list[str], start_line: int) -> tuple[int, int] | None:
    """Return the first and the last index of the docstring of an entity."""
    opening = _docstring_open(lines, start_line)
    if opening is None:
        return None
    body, quote, rest = opening
    if quote in rest:
        return body, body
    end = min(len(lines), body + DOCSTRING_SCAN_LINES)
    return body, next(
        (at for at in range(body + 1, end) if quote in lines[at]), end - 1
    )


def entity_summary(lines: list[str], start_line: int) -> str:
    """Summarize an entity by its docstring, else by the comment above it.

    `start_line` counts from one; decorators above the entity are stepped over.
    """
    if start_line < 1 or start_line > len(lines):
        return ""
    text = _docstring_below(lines, start_line) or _comment_above(lines, start_line)
    return truncate(text, MAX_SUMMARY_LENGTH) if text else ""


def entity_doc(lines: list[str], start_line: int) -> tuple[int, int, str] | None:
    """Return the lines, from one, and the text of what `entity_summary` reads."""
    if start_line < 1 or start_line > len(lines):
        return None
    span = (
        _docstring_span(lines, start_line)
        if _docstring_below(lines, start_line)
        else None
    )
    if span is None:
        first, block = _comment_block(lines, start_line)
        if not any(text and not text.startswith("@") for text in block):
            return None
        last = first + len(block) - 1
        span = max(first, last - DOCSTRING_SCAN_LINES + 1), last
    first, last = span
    return first + 1, last + 1, "\n".join(lines[first : last + 1])
