"""Gather the fused lexical and semantic pool one query is answered from."""

from __future__ import annotations

import json
import math
import re
import urllib.request
from typing import Any

from psycopg2.errors import QueryCanceled

from enggraph.core import db, jsjson
from enggraph.mcp.deadline import Deadline, DeadlineHit, Stopwatch
from enggraph.mcp.rerank import SHAPED, identifiers, keep
from enggraph.mcp.worker import WORKER_API_TOKEN, WORKER_API_URL, read_ranges

SNIPPET_CHARS = 400
# A search must not wait on a model that is thinking about something else.
# Past this the semantic half is dropped and the lexical half answers alone.
EMBED_TIMEOUT = 5
EMBED_CACHE_SIZE = 64
MODES = ("lexical", "vector", "hybrid")
_embed_cache: dict[tuple[str, str], list[float]] = {}


def embed_query(
    query: str, project: str | None, timeout: float = EMBED_TIMEOUT
) -> list[float] | None:
    """Embed one query string, or return None when nothing can.

    Never raises: a search that cannot reach a model is a search with half
    its evidence, and an error here would lose the lexical half as well.
    """
    if WORKER_API_URL == "" or WORKER_API_TOKEN == "":
        return None
    key = (project if project is not None else "*", query)
    cached = _embed_cache.get(key)
    if cached is not None:
        return cached
    request = urllib.request.Request(  # noqa: S310
        f"{WORKER_API_URL}/embed",
        data=json.dumps({"text": query, "project": project or ""}).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {WORKER_API_TOKEN}",
        },
    )
    try:
        opened = urllib.request.urlopen(request, timeout=timeout)  # noqa: S310
        with opened as answer:
            body = json.loads(answer.read().decode("utf-8"))
        vector = body.get("embedding") if isinstance(body, dict) else None
        if not isinstance(vector, list) or not vector:
            return None
        numbers = [float(value) for value in vector]
        if not all(math.isfinite(value) for value in numbers):
            return None
    except Exception:  # noqa: BLE001 - the lexical half still answers
        return None
    if len(_embed_cache) >= EMBED_CACHE_SIZE:
        _embed_cache.pop(next(iter(_embed_cache)), None)
    _embed_cache[key] = numbers
    return numbers


def vector_literal(vector: list[float]) -> str:
    """Render a vector the way pgvector parses it."""
    return "[" + ",".join(jsjson.number(float(value)) for value in vector) + "]"


# Quotes, an upper-case OR or a leading minus mean the caller wrote
# websearch syntax on purpose, and it is honoured as written.
OPERATORS = re.compile(r'"|\sOR\s|(^|\s)-[A-Za-z0-9_]')

# Past this many matching chunks a term is common: it still scores, but it no
# longer brings chunks into the pool.
DF_CAP = 2000

SUFFIXES = ["ing", "ies", "ied", "es", "ed", "s"]
MIN_STEM = 4
DOUBLED = re.compile(r"([b-df-hj-np-tv-z])\1\Z")
PLAIN_NAME = re.compile(r"\A[a-z0-9_]+\Z")
WHOLE = re.compile(r"[A-Za-z0-9_$]+(?:(?:\.|-|::)[A-Za-z0-9_$]+)*")


def stem(word: str) -> str:
    """Cut a plural or a tense off a word; the index does not stem either."""
    for suffix in SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= MIN_STEM:
            root = word[: -len(suffix)]
            verb = suffix in ("ing", "ed")
            return root[:-1] if verb and DOUBLED.search(root) else root
    return word


def split_camel(text: str) -> str:
    """Split camelCase the way lexical_words() does in the database."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)


def whole_terms(query: str) -> list[str]:
    """Return the identifiers of a query that a chunk must hold whole.

    Each is spelled the way lexical_words() reads it, so the phrase built
    from it meets the chunk however the parser cuts the name.
    """
    if OPERATORS.search(query):
        return []
    found = []
    for token in WHOLE.findall(query):
        joined = "." in token or "::" in token
        parts = re.findall(r"[A-Za-z0-9]+", split_camel(token))
        if (
            (joined or SHAPED.search(token))
            and len(parts) > 1
            and any(keep(part.lower()) for part in parts)
        ):
            found.append(split_camel(token))
    return list(dict.fromkeys(found))


def lexical_terms(query: str) -> dict[str, Any]:
    """Return the tsquery terms, name patterns and stemmed words of a query.

    websearch_to_tsquery ANDs every word, so a question matched no chunk; an
    OR over the content words, ranked, degrades to the best matches.
    """
    found = [word.lower() for word in re.findall(r"[A-Za-z0-9]+", split_camel(query))]
    roots = list(dict.fromkeys(stem(word) for word in found if keep(word)))
    words = list(
        dict.fromkeys(f"{root}:*" if len(root) >= MIN_STEM else root for root in roots)
    )
    names = [
        f"%{word}%"
        for word, shaped in identifiers(query).items()
        if shaped and PLAIN_NAME.match(word)
    ]
    terms = None if OPERATORS.search(query) or not words else words
    return {
        "terms": terms,
        "names": names,
        "words": roots,
        "whole": whole_terms(query),
    }


# A longer query is a sentence: no node is named by it, and comparing it
# with every name costs a second on a large project.
NAME_WORDS = 6

# Asked first, so the lists below name their projects as values the planner
# sees: reached through a join, they are read across the whole database.
SCOPE = """SELECT p.name,
                  EXISTS (
                    SELECT 1 FROM summary_words_filled AS f
                     WHERE f.project = p.name
                  ) AS filled
             FROM projects AS p
            WHERE ($1::text IS NULL
                   OR p.name = $1
                   OR EXISTS (
                        SELECT 1 FROM org_members AS m
                         WHERE m.organization = $1 AND m.project = p.name
                      ))
              AND ($2::text IS NULL OR p.type = $2)
            ORDER BY p.name"""

# Reciprocal rank fusion: each half contributes 1/(60 + rank), so the lists
# are combined by agreement rather than by scores that mean different things.
HYBRID = """WITH scope AS (
             SELECT p.name, p.type FROM projects AS p
              WHERE ($1::text IS NULL
                     OR p.name = $1
                     OR EXISTS (
                          SELECT 1 FROM org_members AS m
                           WHERE m.organization = $1 AND m.project = p.name
                        ))
                AND ($2::text IS NULL OR p.type = $2)
           ),
           ask AS (
             SELECT CASE WHEN $8::text[] IS NULL
                         THEN websearch_to_tsquery('simple', $4)
                         ELSE to_tsquery('simple', array_to_string($8, ' | '))
                    END AS tsq
           ),
           -- Nodes matched by name or id: what the trigram indexes answer.
           lex_names AS (
             SELECT n.project, n.id
               FROM nodes AS n
              WHERE $13::boolean
                AND n.project = ANY($15::text[])
                AND (($18::boolean
                      AND (n.name ILIKE $3 OR n.id ILIKE $3
                        OR n.name % $4 OR n.id % $4))
                 OR n.name ILIKE ANY($9::text[]))
                AND ($11::boolean OR n.type <> 'directory')
              ORDER BY GREATEST(
                         similarity(n.name, $4),
                         similarity(n.id, $4),
                         CASE WHEN n.name ILIKE $3 OR n.id ILIKE $3
                              THEN 0.5 ELSE 0 END,
                         CASE WHEN n.name ILIKE ANY($9::text[])
                              THEN 0.4 ELSE 0 END
                       ) DESC, n.id
              LIMIT $6
           ),
           -- Nodes matched by summary: the stored words of a filled project
           -- ($16), the summary parsed where the words are not written ($17).
           lex_summaries AS (
             SELECT project, id
               FROM (
                 SELECT w.project, w.node_id AS id,
                        ts_rank(w.words, ask.tsq) AS score
                   FROM summary_words AS w
                   CROSS JOIN ask
                  WHERE $13::boolean
                    AND w.project = ANY($16::text[])
                    AND w.words @@ ask.tsq
                    AND ($11::boolean OR right(w.node_id, 1) <> '/')
                 UNION ALL
                 SELECT n.project, n.id,
                        ts_rank(lexical_words(n.summary), ask.tsq) AS score
                   FROM nodes AS n
                   CROSS JOIN ask
                  WHERE $13::boolean
                    AND n.project = ANY($17::text[])
                    AND lexical_words(n.summary) @@ ask.tsq
                    -- A symbol's auto summary is its docstring, already in
                    -- the chunk it sits in; matching it twice outranks files.
                    AND (n.type IN ('file', 'directory')
                         OR n.metadata ->> 'summary_source' IN ('llm', 'manual'))
                    AND ($11::boolean OR n.type <> 'directory')
                 UNION ALL
                 -- The docstring a model summary replaced, as summary words.
                 SELECT d.project, d.node_id, ts_rank(d.words, ask.tsq) AS score
                   FROM chunks AS d
                   JOIN nodes AS n ON n.project = d.project AND n.id = d.node_id
                   CROSS JOIN ask
                  WHERE $13::boolean AND d.kind = 'docstring'
                    AND d.project = ANY($15::text[])
                    AND d.words @@ ask.tsq
                    AND n.metadata ->> 'summary_source' IN ('llm', 'manual')
               ) AS by_summary
              ORDER BY score DESC, id
              LIMIT $6
           ),
           lex_nodes AS (
             SELECT n.project, n.id,
                    GREATEST(
                      similarity(n.name, $4),
                      similarity(n.id, $4),
                      CASE WHEN n.name ILIKE $3 OR n.id ILIKE $3
                           THEN 0.5 ELSE 0 END,
                      CASE WHEN n.name ILIKE ANY($9::text[])
                           THEN 0.4 ELSE 0 END,
                      CASE WHEN w.words IS NOT NULL
                           THEN ts_rank(
                             w.words || COALESCE(d.words, ''::tsvector), ask.tsq
                           )
                           WHEN n.project = ANY($17::text[])
                            AND (n.type IN ('file', 'directory')
                                 OR n.metadata ->> 'summary_source'
                                    IN ('llm', 'manual'))
                           THEN ts_rank(
                             lexical_words(COALESCE(n.summary, ''))
                               || COALESCE(d.words, ''::tsvector),
                             ask.tsq
                           )
                           WHEN d.words IS NOT NULL
                           THEN ts_rank(d.words, ask.tsq)
                           ELSE 0 END
                    )::real AS score,
                    CASE WHEN d.words @@ ask.tsq THEN d.start_line END AS start_line,
                    CASE WHEN d.words @@ ask.tsq THEN d.end_line END AS end_line,
                    NULL::text AS snippet,
                    CASE WHEN d.words @@ ask.tsq THEN d.kind END AS kind
               FROM (
                 SELECT project, id FROM lex_names
                 UNION
                 SELECT project, id FROM lex_summaries
               ) AS found
               JOIN nodes AS n ON n.project = found.project AND n.id = found.id
               LEFT JOIN summary_words AS w
                 ON w.project = n.project AND w.node_id = n.id
                AND n.project = ANY($16::text[])
               LEFT JOIN chunks AS d
                 ON d.project = n.project AND d.node_id = n.id
                AND d.kind = 'docstring'
                AND n.metadata ->> 'summary_source' IN ('llm', 'manual')
               CROSS JOIN ask
              ORDER BY score DESC, n.id
              LIMIT $6
           ),
           -- A directory is named by its path, and a question names it by a
           -- longer word: "auth/" answers "authentication".
           lex_dirs AS (
             SELECT n.project, n.id, 0.5::real AS score,
                    NULL::int AS start_line, NULL::int AS end_line,
                    NULL::text AS snippet, NULL::text AS kind
               FROM nodes AS n
              WHERE $13::boolean AND $11::boolean AND n.type = 'directory'
                AND n.project = ANY($15::text[])
                AND EXISTS (
                      SELECT 1
                        FROM unnest(string_to_array(rtrim(n.id, '/'), '/'))
                               AS seg (part)
                        JOIN unnest($12::text[]) AS w (word)
                          ON length(seg.part) >= 3
                         AND (w.word LIKE lower(seg.part) || '%'
                              OR lower(seg.part) LIKE w.word || '%')
                    )
              LIMIT $6
           ),
           terms AS (
             SELECT t.term, to_tsquery('simple', t.term) AS q
               FROM unnest(COALESCE($8::text[], ARRAY[]::text[])) AS t (term)
           ),
           -- Document frequency, counted no further than the cap: a term at
           -- the cap is common. Materialized: weights reads it three times.
           df AS MATERIALIZED (
             SELECT t.term, t.q,
                    (SELECT COUNT(*)
                       FROM (SELECT 1
                               FROM chunks AS e
                              WHERE e.project = ANY($15::text[])
                                AND e.kind <> 'docstring'
                                AND e.words @@ t.q
                              LIMIT $10::int) AS hit
                    ) AS df
               FROM terms AS t
           ),
           weights AS (
             SELECT term, q, LN(1 + $10::float8 / df) AS idf,
                    df >= $10::int AS common
               FROM df
              WHERE df > 0
           ),
           total AS (SELECT SUM(idf) AS idf FROM weights),
           -- The pool comes from the rare terms, whose matches are all read;
           -- with none, every term is common and ts_rank orders the OR.
           pick AS (
             SELECT COALESCE(
                      (SELECT to_tsquery('simple', string_agg(term, ' | '))
                         FROM weights
                        WHERE NOT common),
                      ask.tsq
                    ) AS q
               FROM ask
           ),
           -- Materialized so each chunk's words are computed once, not once
           -- per term the score below tests them against.
           lex_pool AS MATERIALIZED (
             SELECT e.project, e.node_id AS id, e.start_line, e.end_line,
                    NULL::text AS snippet, e.kind, e.words
               FROM chunks AS e
               CROSS JOIN pick
              WHERE $13::boolean AND e.words @@ pick.q
                AND e.kind <> 'docstring'
                AND e.project = ANY($15::text[])
                AND ($11::boolean OR right(e.node_id, 1) <> '/')
           ),
           lex_chunks AS (
             SELECT project, id, score, start_line, end_line, snippet, kind
               FROM (
                 SELECT c.project, c.id, c.start_line, c.end_line, c.snippet,
                        c.kind,
                        COALESCE(
                          (SELECT SUM(w.idf) FROM weights AS w
                            WHERE c.words @@ w.q) / NULLIF(total.idf, 0),
                          ts_rank(c.words, ask.tsq)
                        ) AS score,
                        ts_rank(c.words, ask.tsq) AS tie
                   FROM lex_pool AS c
                   CROSS JOIN ask
                   CROSS JOIN total
               ) AS scored
              ORDER BY score DESC, tie DESC, id
              LIMIT $6
           ),
           -- An identifier of the query standing whole in a chunk. Every
           -- other lexical score is below 2, so these take the first ranks.
           lex_whole AS (
             SELECT hit.project, hit.id, 2 + hit.rank AS score,
                    hit.start_line, hit.end_line, NULL::text AS snippet,
                    hit.kind
               FROM unnest($14::text[]) AS w (token)
               CROSS JOIN LATERAL (
                 SELECT e.project, e.node_id AS id, e.start_line, e.end_line,
                        e.kind,
                        ts_rank(
                          e.words, phraseto_tsquery('simple', w.token)
                        ) AS rank
                   FROM chunks AS e
                  WHERE $13::boolean
                    AND e.project = ANY($15::text[])
                    AND e.kind <> 'docstring'
                    AND e.words @@ phraseto_tsquery('simple', w.token)
                    AND ($11::boolean OR right(e.node_id, 1) <> '/')
                  LIMIT $10::int
               ) AS hit
              ORDER BY score DESC, hit.id
              LIMIT $6
           ),
           lexical AS (
             SELECT DISTINCT ON (project, id)
                    project, id, score, start_line, end_line, snippet, kind
               FROM (
                 SELECT * FROM lex_nodes
                 UNION ALL
                 SELECT * FROM lex_dirs
                 UNION ALL
                 SELECT * FROM lex_chunks
                 UNION ALL
                 SELECT * FROM lex_whole
               ) AS lexical_all
              ORDER BY project, id, score DESC
           ),
           lexical_ranked AS (
             SELECT project, id, start_line, end_line, snippet, kind,
                    score >= 2 AS whole,
                    ROW_NUMBER() OVER (ORDER BY score DESC, id) AS rank
               FROM lexical
           ),
           vector_hits AS (
             SELECT e.project, e.node_id AS id,
                    1 - (e.embedding <=> $5::vector) AS score,
                    e.start_line, e.end_line, NULL::text AS snippet, e.kind
               FROM chunks AS e
               JOIN scope AS s ON s.name = e.project
              WHERE $5::text IS NOT NULL AND e.embedding IS NOT NULL
                AND ($11::boolean OR right(e.node_id, 1) <> '/')
              ORDER BY e.embedding <=> $5::vector
              LIMIT $7
           ),
           vector_ranked AS (
             SELECT project, id, start_line, end_line, snippet, kind,
                    ROW_NUMBER() OVER (ORDER BY score DESC, id) AS rank
               FROM (
                 SELECT DISTINCT ON (project, id)
                        project, id, score, start_line, end_line, snippet, kind
                   FROM vector_hits
                  ORDER BY project, id, score DESC
               ) AS best
           ),
           fused AS (
             SELECT COALESCE(l.project, v.project) AS project,
                    COALESCE(l.id, v.id) AS id,
                    COALESCE(1.0 / (60 + l.rank), 0)
                      + COALESCE(1.0 / (60 + v.rank), 0) AS score,
                    CASE WHEN pick.lexical THEN l.start_line
                         ELSE COALESCE(v.start_line, l.start_line) END AS start_line,
                    CASE WHEN pick.lexical THEN l.end_line
                         ELSE COALESCE(v.end_line, l.end_line) END AS end_line,
                    CASE WHEN pick.lexical THEN l.snippet
                         ELSE COALESCE(v.snippet, l.snippet) END AS snippet,
                    CASE WHEN pick.lexical THEN l.kind
                         ELSE COALESCE(v.kind, l.kind) END AS kind,
                    COALESCE(l.whole, false) AS whole,
                    l.rank AS lexical_rank, v.rank AS vector_rank
               FROM lexical_ranked AS l
               FULL OUTER JOIN vector_ranked AS v
                 ON v.project = l.project AND v.id = l.id
               -- A key or heading found by what it holds keeps the lines that
               -- hold it: the vector of its summary points at no line.
               CROSS JOIN LATERAL (
                 SELECT COALESCE(
                          l.kind IN ('value', 'section') AND v.kind = 'summary', false
                        )
                          AS lexical
               ) AS pick
           ),
           ranked AS (
             SELECT f.*, ROW_NUMBER() OVER (
                      PARTITION BY f.project ORDER BY f.score DESC, f.id
                    ) AS rn
               FROM fused AS f
           )
           SELECT n.project, s.type AS project_type, n.id, n.name, n.type,
                  n.file_path, NULLIF(r.start_line, 0) AS start_line,
                  NULLIF(r.end_line, 0) AS end_line, r.kind AS matched,
                  r.score::float8 AS rrf,
                  r.lexical_rank::int AS lexical_rank,
                  r.vector_rank::int AS vector_rank, r.whole, n.summary,
                  n.metadata ->> 'summary_source' AS summary_source,
                  COALESCE((n.metadata ->> 'test') = 'true', false) AS test,
                  r.snippet,
                  (SELECT COUNT(*)::int
                     FROM edges AS g
                     JOIN nodes AS src
                       ON src.project = g.project AND src.id = g.source_id
                    WHERE g.project = n.project AND g.target_id = n.id
                      AND g.relation_type <> 'contains'
                      AND NOT starts_with(src.type, 'external_')
                  ) AS in_degree,
                  EXISTS (
                    SELECT 1 FROM edges AS c
                     WHERE c.project = n.project AND c.source_id = n.id
                       AND c.relation_type = 'contains'
                  ) AS holds
             FROM ranked AS r
             JOIN nodes AS n
               ON n.project = r.project AND n.id = r.id
             JOIN scope AS s ON s.name = n.project
            WHERE r.rn <= $6"""

EMBEDDED_PROBE = """SELECT EXISTS (
                  SELECT 1 FROM chunks AS e
                    JOIN projects AS p ON p.name = e.project
                   WHERE e.embedding IS NOT NULL
                     AND ($1::text IS NULL
                          OR p.name = $1
                          OR EXISTS (
                               SELECT 1 FROM org_members AS m
                                WHERE m.organization = $1 AND m.project = p.name
                             ))
                     AND ($2::text IS NULL OR p.type = $2)
                ) AS embedded"""


def hybrid_search(
    named: str | None,
    kind: str | None,
    query: str,
    limit: int,
    directories: bool = False,
    mode: str = "hybrid",
    watch: Stopwatch | None = None,
    deadline: Deadline | None = None,
    snippets: bool = True,
) -> dict[str, Any]:
    """Gather the fused lexical and semantic candidate pool for one query.

    The rows come back in no useful order: `rerank` is what orders them.
    `mode` leaves one half out: "lexical" embeds nothing, "vector" matches
    no words. Past `deadline` the statement is cancelled and DeadlineHit
    names the stage "search"; snippets left unread stay None. Without
    `snippets` none are read, and the rows are as the statement gave them.
    """
    pattern = f"%{query}%"
    lexical = mode != "vector"
    terms = (
        lexical_terms(query)
        if lexical
        else {"terms": None, "names": [], "words": [], "whole": []}
    )
    # Both halves are gathered deeper than the limit: fusion is only
    # meaningful where the lists overlap.
    depth = max(limit * 3, 50)
    # Several chunks of one file fold into one row, so chunks go deeper.
    chunk_depth = depth * 4
    timeout = (
        EMBED_TIMEOUT if deadline is None else min(EMBED_TIMEOUT, deadline.remaining())
    )
    vector = None if mode == "lexical" else embed_query(query, named, timeout)
    if watch is not None:
        watch.lap("embed")
    if vector is None and not lexical:
        return {"rows": [], "vectorAvailable": False, "embedded": False}
    literal = None if vector is None else vector_literal(vector)

    # HNSW stops at ef_search rows before the scope filter runs; an
    # iterative scan keeps reading until the chunk depth is met in scope.
    if deadline is not None:
        deadline.check("search")
    try:
        with db.transaction() as client:
            if deadline is not None:
                deadline.bound(client, "search")
            client.query("SET LOCAL hnsw.iterative_scan = relaxed_order")
            scope = client.query(SCOPE, [named, kind])
            projects = [row["name"] for row in scope]
            filled = [row["name"] for row in scope if row["filled"]]
            rows = client.query(
                HYBRID,
                [
                    named,
                    kind,
                    pattern,
                    query,
                    literal,
                    depth,
                    chunk_depth,
                    terms["terms"],
                    terms["names"],
                    DF_CAP,
                    directories,
                    terms["words"],
                    lexical,
                    terms["whole"],
                    projects,
                    filled,
                    [name for name in projects if name not in filled],
                    len(query.split()) <= NAME_WORDS,
                ],
            )
            embedded = any(row["vector_rank"] is not None for row in rows)
            if not embedded and vector is not None:
                probe = client.query(EMBEDDED_PROBE, [named, kind])
                embedded = bool(probe[0]["embedded"]) if probe else False
    except QueryCanceled as cancelled:
        if deadline is None:
            raise
        raise DeadlineHit("search") from cancelled
    if watch is not None:
        watch.lap("sql")
    shown = with_snippets(rows, deadline) if snippets else rows
    if watch is not None:
        watch.lap("snippets")
    return {
        "rows": shown,
        "vectorAvailable": vector is not None,
        "embedded": embedded,
    }


def with_snippets(rows: list[db.Row], deadline: Deadline | None = None) -> list[db.Row]:
    """Show what matched: a summary, or source read from its tree."""
    wanted = [
        {
            "project": row["project"],
            "path": row["file_path"],
            "start": row["start_line"],
            "end": row["end_line"],
        }
        if row.get("matched") in ("source", "docstring", "value", "section")
        and row["file_path"] is not None
        and row["start_line"] is not None
        and row["end_line"] is not None
        else None
        for row in rows
    ]
    texts = iter(read_ranges([one for one in wanted if one is not None], deadline))
    shown = []
    for row, one in zip(rows, wanted, strict=True):
        if one is not None:
            text = next(texts)
            snippet = None if text is None else text[:SNIPPET_CHARS]
        elif row.get("matched") == "summary":
            snippet = (row["summary"] or "")[:SNIPPET_CHARS] or None
        else:
            snippet = None
        shown.append({**row, "snippet": snippet})
    return shown


def semantic_note(result: dict[str, Any]) -> str | None:
    """Say which halves answered, or None when both did.

    A lexical-only answer to a question asked in words is a weaker answer,
    and the caller has no other way to tell that is what it got.
    """
    if not result["vectorAvailable"]:
        return (
            "Semantic half unavailable: no embedding server answered, so "
            "these are lexical matches only. `search_code` gains the "
            "vector half once embedding is switched on for the project in "
            "the dashboard settings and its queue has drained."
        )
    if any(row["vector_rank"] is not None for row in result["rows"]):
        return None
    if result["embedded"]:
        return (
            "Semantic half matched nothing in scope, so these are lexical matches only."
        )
    return (
        "Semantic half returned nothing: nothing in scope has embeddings "
        "yet, so these are lexical matches only."
    )


def mode_note(mode: str, result: dict[str, Any]) -> str:
    """Name the mode that was asked for, and what it left out."""
    if mode == "lexical":
        return (
            "Mode lexical: the query was not embedded and the vector half "
            "was not run, as asked."
        )
    if mode == "vector":
        return "Mode vector: the lexical half was not run, as asked."
    semantic = semantic_note(result)
    return "Mode hybrid." if semantic is None else f"Mode hybrid. {semantic}"
