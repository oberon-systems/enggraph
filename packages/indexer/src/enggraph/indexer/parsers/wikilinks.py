"""The notes a Markdown document links to by name: [[Note]], as wikis write it.

A link names a note by the last part of its path, `[[Note|alias]]` and
`[[Note#heading]]` included, and `![[diagram.png]]` names an attachment.
Code is skipped: `[[ -f x ]]` in a shell snippet names nothing.
"""

from __future__ import annotations

import re

LINKS_TO = "links_to"
WIKI_LINK = re.compile(r"!?\[\[([^\[\]\n]+?)\]\]")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_CODE = re.compile(r"(`+).*?\1")
LINK_TAIL = re.compile(r"[|#^]")


def wiki_targets(content: str) -> list[str]:
    """Return the names a document's wiki links give, each once, in order."""
    targets: dict[str, str] = {}
    fence = ""
    for line in content.splitlines():
        opened = FENCE.match(line)
        if opened:
            marker = opened.group(1)
            if not fence:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = ""
            continue
        if fence:
            continue
        for found in WIKI_LINK.finditer(INLINE_CODE.sub("", line)):
            # A link inside a table escapes its pipe: [[Note\|alias]].
            name = LINK_TAIL.split(found.group(1), maxsplit=1)[0].rstrip("\\").strip()
            if name:
                targets.setdefault(name.lower(), name)
    return list(targets.values())


def wiki_relations(content: str) -> list[dict[str, str]]:
    """Return a links_to edge from the document to each note it names."""
    return [
        {"target": name, "type": LINKS_TO, "scope": "file"}
        for name in wiki_targets(content)
    ]
