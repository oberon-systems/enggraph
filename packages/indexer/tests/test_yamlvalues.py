"""What a top-level YAML key is said to hold, and the words it is found by."""

from __future__ import annotations

import pytest

from enggraph.indexer.parsers import yamlvalues
from enggraph.indexer.parsers.base import KeyValue
from enggraph.indexer.parsers.registry import get_parser
from enggraph.indexer.parsers.yamlvalues import (
    HIDDEN,
    PIECE_LINES,
    is_secret_key,
    is_secret_text,
)

PLAIN = "data/alpha.yaml"
# Random enough to read as a secret, and built here so no scanner reads it as one.
RANDOM = "".join(("Zq9xT4mP2v", "L8sK1rN6wY", "3bH7cJ5dF0gAeQ"))


def values(content: str, path: str = PLAIN) -> dict[str, KeyValue]:
    """Read a file the way the indexer does, by key name."""
    parser = get_parser(path)
    assert parser is not None
    return {one.name: one for one in parser.get_values(content, path)}


def words(value: KeyValue) -> str:
    """Join the words of every run of a key."""
    return " ".join(piece[2] for piece in value.pieces)


def test_a_scalar_is_its_own_summary_on_its_own_line() -> None:
    """The node of `role` says what the role is, and where."""
    found = values("# alpha\nrole: web\nport: 8080\n")
    assert found["role"].summary == "web"
    assert found["role"].pieces == ((2, 2, "role web"),)
    assert found["port"].summary == "8080"


def test_a_key_is_named_the_way_its_entity_is() -> None:
    """A quoted key keeps its quotes, as the node it describes does."""
    content = '"alpha::port": 80\n'
    parser = get_parser(PLAIN)
    assert parser is not None
    names = [entity["name"] for entity in parser.get_entities(content, PLAIN)]
    assert list(values(content)) == names == ['"alpha::port"']


def test_a_mapping_names_its_keys_and_a_list_its_items() -> None:
    """A list of records is named by their `name`, a mapping by its first keys."""
    content = (
        "zones:\n"
        "  - name: alpha.example.com\n"
        "    ttl: 300\n"
        "  - name: beta.example.com\n"
        "settings: {a: 1, b: 2}\n"
        "hosts: [alpha, beta]\n"
    )
    found = values(content)
    assert found["zones"].summary == "list of 2: alpha.example.com, beta.example.com"
    assert found["settings"].summary == "mapping of 2 keys: a, b"
    assert found["hosts"].summary == "list of 2: alpha, beta"


def test_an_item_with_no_name_is_named_by_its_first_value() -> None:
    """Twelve items called `repo` say nothing; their values do."""
    content = (
        "repos:\n"
        "  - repo: https://example.com/alpha\n"
        "    rev: v1\n"
        "  - password: hunter2\n"
        "    repo: local\n"
    )
    assert (
        values(content)["repos"].summary
        == "list of 2: https://example.com/alpha, local"
    )


def test_a_long_mapping_is_named_by_its_first_keys() -> None:
    """Past the first keys the summary only says there are more."""
    content = "big:\n" + "".join(f"  k{i}: {i}\n" for i in range(12))
    summary = values(content)["big"].summary
    assert summary.startswith("mapping of 12 keys: k0, k1,")
    assert summary.endswith(", ...")


def test_a_text_an_alias_and_nothing_are_told_apart() -> None:
    """A block of text is counted, an alias points, an empty key is empty."""
    content = "text: |\n  first line\n  second line\nref: *alpha\nempty:\n"
    found = values(content)
    assert found["text"].summary == "text, 2 lines: first line"
    assert found["ref"].summary == "alias of alpha"
    assert found["empty"].summary == "empty"


def test_a_value_deep_down_is_in_the_words_of_its_key() -> None:
    """Four levels down is still the top-level key's to be found by."""
    content = (
        "zones:\n"
        "  alpha.example.com:\n"
        "    records:\n"
        "      - alias:\n"
        "          name: pool-alpha.example.net\n"
    )
    assert "pool-alpha.example.net" in words(values(content)["zones"])


@pytest.mark.parametrize(
    "name",
    ["password", "db_password", "dbPassword", "apiKey", "access-key", "SECRET"],
)
def test_a_key_named_for_a_secret_is_one(name: str) -> None:
    """Separators and camel case are split before the parts are looked at."""
    assert is_secret_key(name)


@pytest.mark.parametrize("name", ["passenger", "key", "key_name", "private_ip"])
def test_a_key_merely_like_a_secret_is_not_one(name: str) -> None:
    """A part has to be the word itself, and `key` alone names many things."""
    assert not is_secret_key(name)


def test_a_value_shaped_like_a_secret_is_one() -> None:
    """Encrypted hiera, a key block, a vault and a random token are kept out."""
    assert is_secret_text("ENC[PKCS7,MIIBiQYJKoZIhvcNAQcDoIIBejCCAXYCAQAx]")
    assert is_secret_text("-----BEGIN PRIVATE KEY-----")
    assert is_secret_text("$ANSIBLE_VAULT;1.1;AES256")
    assert is_secret_text(RANDOM)
    assert not is_secret_text("pool-alpha.example.net")
    assert not is_secret_text("3f786850e387550fdab836ed7e6dc881de23001b")


def test_a_secret_reaches_neither_the_summary_nor_the_words() -> None:
    """The key stays findable by its name; what it holds does not."""
    content = (
        "db_password: hunter2\n"
        f"opaque: {RANDOM}\n"
        "vaulted: !vault |\n"
        "  $ANSIBLE_VAULT;1.1;AES256\n"
        "  3132\n"
        "db:\n"
        "  user: app\n"
        "  password: hunter2\n"
        "  dsn: ENC[PKCS7,MIIBiQYJKoZIhvcNAQcDoIIBejCCAXYCAQAx]\n"
    )
    found = values(content)
    assert found["db_password"].summary == HIDDEN
    assert found["opaque"].summary == HIDDEN
    assert found["vaulted"].summary == HIDDEN
    assert found["db"].summary == "mapping of 3 keys: user, password, dsn"
    text = " ".join(words(one) for one in found.values())
    assert "hunter2" not in text and "ENC[" not in text and "3132" not in text
    assert "password" in text


def test_a_long_value_is_cut_into_runs_that_carry_their_keys() -> None:
    """Each run points at its own lines and names the keys above it."""
    records = "".join(f"      - name: host{i}\n        ttl: 300\n" for i in range(40))
    content = f"zones:\n  alpha.example.com:\n    records:\n{records}"
    pieces = values(content)["zones"].pieces
    assert len(pieces) > 1
    assert all(last - first < PIECE_LINES for first, last, _ in pieces)
    assert all(
        text.startswith("zones alpha.example.com records") for _, _, text in pieces
    )
    last = next(piece for piece in pieces if "host39" in piece[2])
    assert last[1] == content.count("\n")


def test_a_key_named_in_two_documents_keeps_the_runs_of_both() -> None:
    """A stream of documents sharing keys is one node per key, as entities are."""
    found = values("kind: alpha\n---\nkind: beta\n")
    assert found["kind"].summary == "alpha"
    assert [piece[0] for piece in found["kind"].pieces] == [1, 3]


def test_a_key_past_the_word_limit_keeps_its_summary_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is on what the words are taken from, never on the summary."""
    monkeypatch.setattr(yamlvalues, "FILE_WORDS_LIMIT", 10)
    found = values("first: alpha beta gamma\nsecond: delta\n")
    assert found["first"].pieces
    assert found["second"].pieces == ()
    assert found["second"].summary == "delta"


def test_role_variables_are_named_unquoted_as_their_nodes_are() -> None:
    """An Ansible vars file names a variable by its loaded key."""
    found = values('"nginx_port": 80\nusers: [alpha]\n', "roles/web/vars/main.yml")
    assert found["nginx_port"].summary == "80"
    assert found["users"].summary == "list of 1: alpha"


def test_a_playbook_and_a_stack_hold_no_key_values() -> None:
    """Their nodes are plays, tasks and services, not keys."""
    assert values("- hosts: all\n  tasks:\n    - ping:\n", "site.yml") == {}
    stack = "services:\n  web:\n    image: nginx\n"
    assert {
        name: (one.summary, one.pieces)
        for name, one in values(stack, "docker-compose.yml").items()
    } == {"service.web": ("Runs nginx.", ())}
    assert values(stack, "deploy/stack.yml") == {}
