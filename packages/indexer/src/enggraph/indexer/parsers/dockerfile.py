"""Dockerfiles: each build stage, the image it starts from and the tools it runs.

A stage is a node with the lines it spans, so the model describes it, and its
own summary names its base, the commands its RUN lines call and the stages it
copies from. A stage built on another or copying out of one is an edge.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from dataclasses import dataclass

import tree_sitter_dockerfile
from tree_sitter import Node

from enggraph.core.config import MAX_SUMMARY_LENGTH
from enggraph.core.identifiers import truncate
from enggraph.indexer.parsers.base import CodeParser, KeyValue, node_lines, node_text

COPIES_FROM = "copies_from"
BASED_ON = "based_on"
UNNAMED_STAGE = "stage.{}"
LISTED_TOOLS = 8
COMMAND_BREAK = re.compile(r"&&|\|\||[;|\n]")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Words that only start the real command, which is the word after them.
PREFIXES = frozenset({"sudo", "env", "exec", "time", "nohup", "command", "xargs"})
# Shell syntax, builtins and file utilities, which say nothing about a build.
SHELL_WORDS = frozenset(
    "! . : [ [[ { } ( ) case cat cd chgrp chmod chown cp cut do done echo elif"
    " else esac eval exit export false fi find for grep head if ln local ls mkdir"
    " mv printf read return rm rmdir sed set sh bash shift sleep sort source tail"
    " tee test then touch tr trap true uniq unset until wait which while".split()
)


@dataclass(frozen=True)
class Stage:
    """One FROM and the instructions up to the next."""

    name: str
    named: bool
    base: str
    image: str
    written: str
    first: int
    last: int
    tools: tuple[str, ...]
    sources: tuple[str, ...]


def command_tool(words: list[str]) -> str:
    """Return the program a command runs, `python -m pip` being pip."""
    index = 0
    while index < len(words) and (
        ASSIGNMENT.match(words[index])
        or words[index] in PREFIXES
        or (index and words[index].startswith("-") and words[index - 1] in PREFIXES)
    ):
        index += 1
    if index >= len(words):
        return ""
    tool = posixpath.basename(words[index])
    if tool.startswith("python") and words[index + 1 : index + 2] == ["-m"]:
        tool = words[index + 2] if len(words) > index + 2 else ""
    if not tool or tool in SHELL_WORDS or not tool[0].isalnum() or "$" in tool:
        return ""
    return tool


def shell_tools(script: str) -> list[str]:
    """Return the programs a shell script runs, in order."""
    tools: list[str] = []
    for command in COMMAND_BREAK.split(script):
        try:
            words = shlex.split(command, comments=True)
        except ValueError:
            words = command.split()
        tool = command_tool(words)
        if tool:
            tools.append(tool)
    return tools


def run_tools(run: Node) -> list[str]:
    """Return the programs one RUN instruction calls, shell or exec form."""
    script: list[str] = []
    for child in run.named_children:
        if child.type == "json_string_array":
            words = [node_text(one).strip('"') for one in child.named_children]
            return [tool] if (tool := command_tool(words)) else []
        if child.type == "shell_command":
            script.append(
                " ".join(
                    node_text(part)
                    for part in child.named_children
                    if part.type == "shell_fragment"
                )
            )
        elif child.type == "heredoc_block":
            script.extend(
                node_text(line)
                for line in child.named_children
                if line.type == "heredoc_line"
            )
    return shell_tools("\n".join(script))


def copy_source(copy: Node) -> str:
    """Return what a COPY --from names, "" for none."""
    for child in copy.named_children:
        text = node_text(child)
        if child.type == "param" and text.lower().startswith("--from="):
            return text.split("=", 1)[1].strip()
    return ""


def from_parts(instruction: Node) -> tuple[str, str, str]:
    """Return the image as written without its digest, its name and the alias."""
    image = name = alias = ""
    for child in instruction.named_children:
        if child.type == "image_spec":
            parts = {one.type: node_text(one) for one in child.named_children}
            name = parts.get("image_name", node_text(child))
            image = name + parts.get("image_tag", "")
        elif child.type == "image_alias":
            alias = node_text(child)
    return image, name, alias


def read_stages(root: Node) -> list[Stage]:
    """Return every stage of a Dockerfile in order."""
    groups: list[list[Node]] = []
    for child in root.named_children:
        if child.type == "from_instruction":
            groups.append([child])
        elif groups and child.type != "comment":
            groups[-1].append(child)
    names: dict[str, str] = {}
    stages: list[Stage] = []
    for index, group in enumerate(groups):
        image, image_name, alias = from_parts(group[0])
        base = names.get(image.lower(), "")
        tools: list[str] = []
        sources: list[str] = []
        for instruction in group[1:]:
            if instruction.type == "run_instruction":
                tools.extend(run_tools(instruction))
            elif instruction.type == "copy_instruction":
                source = copy_source(instruction)
                if source.isdigit() and int(source) < index:
                    sources.append(stages[int(source)].name)
                elif source.lower() in names:
                    sources.append(names[source.lower()])
        first = node_lines(group[0])[0]
        last = node_lines(group[-1])[1]
        stages.append(
            Stage(
                alias or UNNAMED_STAGE.format(index),
                bool(alias),
                base,
                "" if base else image_name,
                image,
                first,
                last,
                tuple(dict.fromkeys(tools)),
                tuple(dict.fromkeys(sources)),
            )
        )
        if alias:
            names[alias.lower()] = alias
    return stages


def listed(names: tuple[str, ...]) -> str:
    """Name up to LISTED_TOOLS of a list, and how many more there are."""
    more = len(names) - LISTED_TOOLS
    return ", ".join(names[:LISTED_TOOLS]) + (f" and {more} more" if more > 0 else "")


def stage_summary(stage: Stage) -> str:
    """Say what a stage starts from, what it runs and what it copies out of."""
    parts = [f"from stage {stage.base}" if stage.base else f"from {stage.written}"]
    if stage.tools:
        parts.append("runs " + listed(stage.tools))
    if stage.sources:
        parts.append("copies from " + listed(stage.sources))
    text = "; ".join(parts)
    return truncate(f"{text[0].upper()}{text[1:]}.", MAX_SUMMARY_LENGTH)


class DockerfileParser(CodeParser):
    """Dockerfile parser: stages, base images and the tools stages run."""

    FAMILY = "dockerfile"

    def __init__(self) -> None:
        """Initialize Dockerfile parser."""
        super().__init__(tree_sitter_dockerfile.language())
        self._read: tuple[str | None, list[Stage]] = (None, [])

    def _stages(self, content: str) -> list[Stage]:
        """Read a file once for its entities, values and relations in turn."""
        read = self._read
        if read[0] != content:
            read = (content, read_stages(self.parse(content)))
            self._read = read
        return read[1]

    def nodes_of(self, content: str) -> list[Stage]:
        """Return the stages that are nodes: all of them, or a named lone one."""
        stages = self._stages(content)
        return [one for one in stages if one.named or len(stages) > 1]

    def get_entities(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return each base image once, then each stage with its lines."""
        stages = self._stages(content)
        taken = {one.name.lower() for one in stages}
        images = dict.fromkeys(
            one.image for one in stages if one.image and one.image.lower() not in taken
        )
        entities = [{"name": image, "type": "image"} for image in images]
        entities.extend(
            {
                "name": stage.name,
                "type": "stage",
                "line": str(stage.first),
                "end_line": str(stage.last),
            }
            for stage in self.nodes_of(content)
        )
        return entities

    def get_relations(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return an edge from a stage to the stage it builds on or copies from."""
        relations: list[dict[str, str]] = []
        for stage in self.nodes_of(content):
            targets = [(stage.base, BASED_ON)] if stage.base else []
            targets += [(one, COPIES_FROM) for one in stage.sources]
            relations.extend(
                {
                    "source": stage.name,
                    "target": target,
                    "type": kind,
                    "scope": "symbol",
                }
                for target, kind in targets
                if target != stage.name
            )
        return relations

    def get_values(self, content: str, rel_path: str) -> list[KeyValue]:
        """Return what each stage starts from, runs and copies."""
        return [
            KeyValue(stage.name, stage_summary(stage), ())
            for stage in self.nodes_of(content)
        ]
