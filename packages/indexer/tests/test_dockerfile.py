"""Dockerfile stages: their lines, the tools they run and how they connect."""

from __future__ import annotations

from enggraph.indexer.parsers.dockerfile import DockerfileParser, shell_tools

BUILD = """# Stage 0: the single-file build
FROM rockylinux@sha256:0123456789abcdef AS pex-builder

RUN dnf install -y python3.12 && \\
    dnf clean all && \\
    python3.12 -m pip install --no-cache-dir pex==2.97.2

WORKDIR /build
COPY src ./src/
RUN mkdir /out && \\
    pex . \\
        --scie eager \\
        --output-file /out/alpha.pex

# Stage 1: the package
FROM rockylinux:9 AS rpm-builder
COPY --from=pex-builder /out/alpha ./packaging/
RUN VERSION=$(sed -n 's/x/y/p' setup.py) && \\
    rpmbuild -bb /build/alpha.spec && \\
    cp rpm/RPMS/*/*.rpm /out/

FROM scratch
COPY --from=0 /out/ /
COPY --from=rpm-builder /out/ /
"""

SINGLE = """FROM python:3.12-slim
RUN pip install alpha
"""

CHAINED = """FROM python:3.12 AS base
RUN <<EOT
set -e
nfpm pkg --packager rpm
EOT
FROM base AS test
RUN ["python3", "-m", "pytest"]
"""


def test_each_stage_is_a_node_with_its_lines() -> None:
    """Comments before the next FROM belong to it, not to the stage above."""
    entities = DockerfileParser().get_entities(BUILD, "Dockerfile")
    assert entities == [
        {"name": "rockylinux", "type": "image"},
        {"name": "scratch", "type": "image"},
        {"name": "pex-builder", "type": "stage", "line": "2", "end_line": "13"},
        {"name": "rpm-builder", "type": "stage", "line": "16", "end_line": "20"},
        {"name": "stage.2", "type": "stage", "line": "22", "end_line": "24"},
    ]


def test_a_stage_summary_names_its_base_and_the_tools_it_runs() -> None:
    """File utilities and assignments are left out; the digest is too."""
    values = {
        one.name: one.summary
        for one in DockerfileParser().get_values(BUILD, "Dockerfile")
    }
    assert values == {
        "pex-builder": "From rockylinux; runs dnf, pip, pex.",
        "rpm-builder": "From rockylinux:9; runs rpmbuild; copies from pex-builder.",
        "stage.2": "From scratch; copies from pex-builder, rpm-builder.",
    }


def test_a_stage_points_at_the_stages_it_copies_from() -> None:
    """COPY --from names a stage by its alias or by its index."""
    relations = DockerfileParser().get_relations(BUILD, "Dockerfile")
    assert {(one["source"], one["target"], one["type"]) for one in relations} == {
        ("rpm-builder", "pex-builder", "copies_from"),
        ("stage.2", "pex-builder", "copies_from"),
        ("stage.2", "rpm-builder", "copies_from"),
    }


def test_a_stage_built_on_another_is_no_image() -> None:
    """FROM base names the stage above, so no image node takes its id."""
    parser = DockerfileParser()
    names = [(one["name"], one["type"]) for one in parser.get_entities(CHAINED, "f")]
    assert names == [("python", "image"), ("base", "stage"), ("test", "stage")]
    relations = parser.get_relations(CHAINED, "f")
    assert [(one["source"], one["target"], one["type"]) for one in relations] == [
        ("test", "base", "based_on")
    ]
    values = {one.name: one.summary for one in parser.get_values(CHAINED, "f")}
    assert values == {
        "base": "From python:3.12; runs nfpm.",
        "test": "From stage base; runs pytest.",
    }


def test_a_lone_unnamed_stage_is_the_file_itself() -> None:
    """The file node already says what a single stage does."""
    parser = DockerfileParser()
    assert parser.get_entities(SINGLE, "Dockerfile") == [
        {"name": "python", "type": "image"}
    ]
    assert parser.get_values(SINGLE, "Dockerfile") == []


def test_the_program_after_a_prefix_is_the_tool() -> None:
    """sudo, env and assignments only start the command they lead."""
    script = "sudo -E /usr/bin/nfpm pkg | tee log; LANG=C env make all || true"
    assert shell_tools(script) == ["nfpm", "make"]
