---
layout: default
title: Evaluation
nav_order: 9
---

## What it checks

Lint and type checks do not catch a query that PostgreSQL rejects, a queue
that never drains, or a reranker change that makes half the answers worse.
The evaluation harness checks each of those against a real database:

| Layer     | Where                                | Needs a stack |
| --------- | ------------------------------------ | ------------- |
| unit      | `packages/*/tests/`                  | no            |
| SQL       | `packages/core/tests/test_sql_db.py` | database      |
| benchmark | `packages/mcp/eval/run.py`           | database      |
| MCP tools | `packages/mcp/tests/test_e2e.py`     | MCP server    |

The SQL layer collects every SQL literal in the sources and `PREPARE`s it
against the migrated schema, so a new query is covered without being
registered anywhere. It also drives the embedding queue through enqueue,
claim, finish and fail inside a rolled-back transaction.

## The eval stack

`docker-compose.eval.yaml` is a separate compose project, `enggraph-eval`. Its
database lives on tmpfs, and it binds only loopback ports: `55432` for
PostgreSQL, `53000` for MCP and `53004` for its gateway. It never touches the
main stack.

`make eval-up` makes a database password and an internal token for each run
and keeps them in `.eval-stack/`, readable by you alone: `env` for compose and
`pgpass` for the checks run on the host, which find it through `PGPASSFILE`.
`make eval-down` removes both. Connecting to the database by hand while the
stack runs:

```bash
PGPASSFILE=.eval-stack/pgpass psql -h 127.0.0.1 -p 55432 -U eval eval
```

The MCP server and the dashboard on loopback take no token: there is no
gateway in front of them, and they serve `eval/corpus` alone.

`make eval-up` builds the [host agent](agent.md) with cargo and migrates the
database. It then runs the agent on this machine to serve `eval/corpus/alpha`
and `eval/corpus/beta`, approves and binds both, and indexes them under those
names. `make eval-down` stops the agent and removes its state.

The corpus is a small synthetic service: TypeScript auth and payments code,
a Python worker, tests on both sides, a Dockerfile and a compose file. Every
name in it is neutral.

## Running it

The suites a change reaches, in one call:

```bash
make test
```

The change is the working tree against `HEAD`, untracked files included, or
the last commit when the tree is clean. A package's tests run when the change
touches that package or one it depends on, through its `pyproject.toml` or
its tests' imports. The eval stack runs when the change touches `core`,
`indexer`, `api` or `mcp` outside their tests, `eval/`,
`docker-compose.eval.yaml` or `skills/`. The host agent's tests run when the
change touches `packages/agent/` or the signing vectors they read. The target
prints what it picked and every file no suite reads; a change to the docs alone
runs nothing.

Every suite, whatever changed:

```bash
make test-all
```

It runs `test-py`, the suite that needs no stack. Then `test-eval` builds
the images from the working tree, brings up the eval stack on them, runs the
benchmark against the baseline and then the SQL and MCP tool tests, and
removes the stack whether they pass or not. `agent-test` runs last, the host
agent's own suite. Each target also runs alone, and `ARGS` reaches pytest, in
`make test` too:

```bash
make test-py ARGS="-k chunks"
make test-eval
```

To iterate on the benchmark, keep a stack up between runs. `eval-up` starts
the images as they are, so build them first when the code changed:

```bash
make build
make eval-up
make eval
make eval-down
```

`make eval` runs the benchmark first, then `eval-checks`, which is what
`test-eval` runs on its own stack. Pass benchmark flags through `ARGS`:

```bash
make eval ARGS=--rerank=false
make eval ARGS=--update-baseline
make eval ARGS=--tolerance=0.05
make eval ARGS=--repeat=5
make eval ARGS=--ab
make eval ARGS=--suite=heldout
```

Each query is asked once to warm the caches and then `--repeat` times, 3 by
default, and the median time of those is what the latency metrics read.

To re-record the baseline in one step - build, a fresh stack, the benchmark
with `--update-baseline`, and the stack removed:

```bash
make eval-baseline
```

## Reading the benchmark

Each query in `eval/queries.yaml` names the files a good answer must reach,
and most also name its `nodes`: the symbols and other nodes it should hold.
The benchmark scores the reranked `search_code` rows and the `get_context`
packet for every query:

| Metric                | Meaning                                                 |
| --------------------- | ------------------------------------------------------- |
| `recall_at_5`, `10`   | share of expected files in the top 5 or 10 search files |
| `mrr`                 | 1 / rank of the first expected file the search returns  |
| `search_rank`         | `context_rank` of the files the search returns          |
| `context_recall`      | share of expected files present in the packet           |
| `context_precision`   | share of packet entries that sit in an expected file    |
| `context_rank`        | mean of 1 / place of each expected file, 0 when missing |
| `tight_recall`        | `context_recall` of a packet cut to 900 tokens          |
| `node_recall_at_10`   | share of expected nodes in the top 10 search rows       |
| `context_node_recall` | share of expected nodes present in the packet           |
| `tokens_mean`         | tokens the packet spent                                 |
| `*_ms_p50`, `p95`     | latency of the search and of the packet                 |

`context_rank` counts each file of the packet once, at its first entry.
`tight_recall` builds a second, untimed packet, small enough for the order to
decide what is left out. A metric the baseline lacks is not gated.

The two node metrics are means over the queries that list `nodes`, counted in
`node_queries`, and are left out of a row with none. A file expectation is met
by any entry of the file, a node expectation only by that node: a packet that
holds `src/auth/jwt.ts` but not its `sign` method misses `.sign()`. A node of
another project, written `beta:<id>`, counts only in the packet, because the
search reads the project of the query alone. The `linked` queries expect such
nodes, the ones `get_context` reaches through the names two projects trade.
Every expectation the packet missed is printed below the table.

Below the table, `packet stages` gives p50 and p95 of every stage of
`get_context`: `embed`, `sql`, `snippets`, `rerank`, `hop1`, `chunks1` and
the rest, as the server logs them.

The results go to `eval/results/<mode>.json`, which git ignores. The mode is
`lexical` when no embedding server answered and `hybrid` when one did, with
`-norerank` appended for `--rerank=false`, and then the name of the suite for
any suite but `queries`. Each mode has its own baseline in
`eval/baseline.<mode>.json`.

A `callers`, `tests` or `impact` query that names a `symbol` is also asked of
`find_callers`, `find_tests` or `impact_analysis`. The files of the answer,
the definition first, are scored as `recall_at_5`, `recall` and `mrr` under
`by_tool`, beside the search score for the same query. `by_tool` is reported,
not gated.

An `overview` query expects directories, by their id (`src/auth/`), and its
packet is built with `detail: "summary"`. Every other kind is built with
`detail: "source"`, so its scores stay comparable with the baselines recorded
before the summary ladder existed.

## The baseline gate

The run fails when any quality metric falls more than the tolerance (0.02 by
default) below the checked-in baseline. Tokens are reported but never gated.
A latency above the baseline by more than `--time-tolerance` (15 % by
default) and by more than `--time-floor-ms` (1 ms) both is printed as
`SLOWER`, but does not fail the run: the baseline was timed on another
machine. An improvement does not update the baseline on its own: record it
on purpose with `--update-baseline` and commit the file with the change that
earned it.

## The graph gate

`--ab` asks every query twice in one run, with `MCP_GRAPH_RANK` off and on,
and alternates which side goes first so a warm cache favours neither. It
prints both summaries, their difference and the stages of each side, writes
`eval/results/<mode>-ab.json`, and fails when the side with the graph:

- loses more than `--tolerance` on a quality metric, zero by default here,
- is slower on `context_ms` over all queries, or on `search_ms` over the
  queries whose search runs no extra statement, at p50 or p95, by more than
  `--time-tolerance` and `--time-floor-ms` both,
- is slower on an overview query by more than the rounds below allow, or
- is slower on `search_ms` over the queries whose search runs the extra
  statement by more than their own rounds allow.

The directory credit reorders overview queries only, too few to move the times
of the whole suite. Each is timed again in `--rounds` rounds, 300 by default and
rounded up to a multiple of six. A round asks it with the switch off, on and
off again as the control, and the six orders are used equally often.

The table gives the median change against off, round by round, with the
bounds of its 95 % interval, the queries sharing the 5 % between them.
`rerank_ms` leaves the SQL out, so it shows costs the other times hide. Its
`low` bound in an `on` row may reach `--rerank-limit-ms`, 0.021 by default: the
accepted cost of the directory credit, about 0.1 % of a `get_context` call.
That of `search_ms` and `context_ms` may not be above zero. Anything higher
fails the run. These rounds hold medians, and only those of overview queries.
They leave out the other calls, which check for directories and for a question
about tests or callers, and the new order of those questions. The control is
never gated: a control interval that leaves out zero may mean a noisy machine.
An `on` interval that spans zero shows no slowdown, but does not rule out one
up to its `high` bound.

A question about tests or callers can make `search_code` run one more
statement, and any other question can make `search_code` and `get_context` run
two more when two tests are among its hits, at an accepted cost. The benchmark sees which queries do, so there
is no list of them to keep, and it prints how many there are. Check that
number: a query that starts to run the statement moves to the looser limit.
One pass over them is too noisy to hold a limit, so they get their own rounds:
`--related-rounds`, 60 by default and rounded up to a multiple of six, in the
same orders. A round asks all of them. On each side a query is asked once to
warm the caches and then five times, and the median of the five is its time,
as when the cost was measured. The p50 and p95 of `search_ms` over the queries
are compared with off. The run fails when the `low` bound of either change, at
95 % each, is above `--related-limit-ms`, 2.2 by default: the upper bound of
the p95 change measured then. A smaller further slowdown can pass. With 23 such
queries, these rounds add about 8 minutes to a run.

A query that got worse while the mean held is listed as `worse`.

Both sides run on the same stack in the same minute, so this is the gate that
holds the time of a ranking change. The floor is there because the corpus
answers in about 10 ms, where a fraction of one is noise.

On a live stack, the server logs one line per `get_context` and `search_code`
call with the time of each stage. `stages.py` reads those lines and prints
p50, p95 and the maximum of each stage, so a stretch of real calls with
`MCP_GRAPH_RANK=0` can be laid beside one with it on:

```bash
docker compose logs --no-color --since 1h mcp-server | .venv/bin/python packages/mcp/eval/stages.py --tool=get_context
```

Add `--scope=<project>` to read the calls of one project only, and narrow
`--since` to the stretch one setting of the switch was live. The statements of
`get_context` and `search_code` are the same either way.

## Adding a query

Add an entry to `eval/queries.yaml` with an `id`, a `kind` (`discovery`,
`config`, `symbol`, `callers`, `tests`, `impact`, `overview` or `linked`), the
`query` and the `expect` list. A `callers`, `tests` or `impact` query takes a
`symbol` as well, which is what the matching tool is asked about. When the
answer is a symbol rather than a whole file, list it under `nodes`: the node id
as the graph has it, without the `@L<line>` it ends in, so
`src/payments/service.ts::.refund()` for a method and
`src/auth/jwt.ts::JwtProvider` for a class. Take the id from the graph,
`get_code_graph_neighbors` on the file lists them. If the answer needs code the corpus lacks, add it to
`eval/corpus/alpha` first. Then run the benchmark and update the baseline,
because a new query moves every mean: `make eval-baseline`.

`eval/heldout.yaml` holds queries in the same format that are kept out of
tuning. Choose a variant on `queries.yaml`, then run `--suite=heldout` once
for that variant and once for the code before it. The suite has no baseline, so
compare the two result files. Its queries have been used for the order of
`get_context`, and those of `eval/heldout-search.yaml` (`--suite=heldout-search`)
are for that of `search_code`. Write new ones before judging another variant.

## Scoring the search by name

The benchmark does not ask `search_code_nodes`. `packages/mcp/eval/nodes.py`
asks the tool every query of `eval/nodes.yaml` and prints where the expected
nodes are:

```bash
EVAL_DATABASE_URL=postgresql://eval@127.0.0.1:55432/eval PGPASSFILE=$PWD/.eval-stack/pgpass .venv/bin/python packages/mcp/eval/nodes.py
```

A query names its expected nodes by id, without the line of a symbol. Its rank
is the mean of 1 / place over them, 0 for one that is missing. A query that
expects no node scores 1 only when no row comes back. `limit` is the limit of
the call. The results go to `eval/results/<suite>.json`. Nothing is gated, so
compare the files of two versions.

`eval/heldout-nodes.yaml` (`--suite=heldout-nodes`) is kept out of tuning, as
`heldout.yaml` is. It has been used for the order of whole matches: write new
queries before judging another variant.

## Checking the paths of the text search

`packages/mcp/eval/text.py` asks the running server every query of
`eval/text.yaml` with `search_text`, and fails when `paths` holds another file
or directory than expected, misses one, or has no note when there are too many:

```bash
.venv/bin/python packages/mcp/eval/text.py
```

`eval/heldout-text.yaml` (`--suite=heldout-text`) is kept out of tuning, as
`heldout.yaml` is. The time of the call is not measured.

## Replaying the suggestions

The corpus is small and written by hand; the questions the graph actually
failed on are recorded with the gaps. A suggestion saved with `query` and
`nodes` names a question and the code that should have answered it, and
`make replay` asks every such question of the running stack again:

```bash
make replay
```

It prints the share of questions whose node `search_code` ranks in its first
five and ten results, the share `get_context` reaches, the same for resolved
suggestions alone, and each question still missed. The full result lands in
`eval/results/replay-<time>.json`. It reads the fifty most hit suggestions and
gates nothing: a resolved suggestion whose question still misses is a fix that
did not land.

## Holding the tools to their answers

A change that must not alter what the tools answer - a refactoring, a
dependency upgrade - is checked against a recording. Record on the code as
it was, then check the code as it is, each on a freshly built eval stack:

```bash
make parity-record
make parity
```

Both make the same calls: every tool once, then other scopes, shapes and
refusals. `make parity` prints a diff for every answer that changed. Times
and hashes are masked, and files found by text search are compared in one
order, since the tree search returns them as it finds them. The recording is
`eval/parity/answers.json`, kept in git: commit it with the change that moved
the answers.

The dashboard's `/api` is held the same way, on the same stack:

```bash
make parity-web-record
make parity-web
```

That walk asks every address once, then its refusals, then writes that put
back what they changed. Its recording is `eval/parity/web.json`, which git
ignores.

## Where the code is

- `packages/mcp/eval/run.py` - the benchmark runner.
- `packages/mcp/eval/replay.py` - the suggestion replay.
- `packages/mcp/eval/parity.py` - the recorder behind `make parity`.
- `packages/web/eval/parity.py` - the recorder behind `make parity-web`.
- `packages/mcp/tests/` - the MCP server's unit tests and `test_e2e.py`, the
  MCP tool test, marker `db`.
- `packages/core/tests/test_sql_db.py` - every package's SQL and the queue,
  marker `db`.
- `docker-compose.eval.yaml` - the throwaway stack.
- `.github/workflows/test.yml` - CI: unit tests on every push, then the eval
  stack built from the commit's own images.
