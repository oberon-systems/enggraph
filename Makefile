# Developer entry points for enggraph. Run `make` for the target list.

NAME := enggraph
VENV ?= .venv
PYTHON := $(VENV)/bin/python3
PIP := $(VENV)/bin/pip
# Core first: the other packages name it as a dependency.
PY_PACKAGES := core indexer api embed summarize viewer mcp web
# Touched once the packages are installed, so a test run reinstalls them only
# when a manifest naming their dependencies is newer.
PY_INSTALLED := $(VENV)/.packages-installed

VERSION := $(shell sed -n 's/^  version: \(.*\)/\1/p' .cz.yaml)

COMPOSE ?= docker compose
DOCKER ?= docker

# The files the stack is started from. Once `make pull` fetched it, the
# release's compose file names every image of the stack by version and digest;
# `make build` removes it, so a local build is what runs. The user's override
# and, when its files are there, the OIDC client's mount come after.
RELEASE_COMPOSE := docker-compose.release.yaml
RELEASES = https://github.com/$(NAMESPACE)/releases/download
STACK_FILES = -f $(if $(wildcard $(RELEASE_COMPOSE)),$(RELEASE_COMPOSE),docker-compose.yaml) \
	$(if $(wildcard docker-compose.override.yaml),-f docker-compose.override.yaml) \
	$(if $(wildcard secrets/oidc_client_secret),-f docker-compose.oidc.yaml)
STACK = $(COMPOSE) $(STACK_FILES)
# The group the dashboard reads the OIDC client's files as: the one owning them.
export OIDC_SECRETS_GID := $(shell stat -c %g secrets 2> /dev/null)

# Inherited by the service Makefiles the same way TAG is: each one repeats the
# default so it still builds standalone, and a value set here wins. The images
# are named for the registry they are published to, so a local build replaces
# the reference docker-compose.yaml pins instead of producing one nothing runs.
REGISTRY ?= ghcr.io
NAMESPACE ?= oberon-systems/enggraph
TAG ?= latest
export TAG

# One image per Python service, each built from packages/<name>/Dockerfile
# with the repository root as its context.
PY_IMAGES := api embed summarize viewer mcp web
PY_REFS := $(foreach one,$(PY_IMAGES),$(REGISTRY)/$(NAMESPACE)/$(one):$(TAG))

MIGRATIONS_DIR := packages/core

# One CPU and memory budget for the whole stack (STACK_CPUS, STACK_MEM), split
# into per-service limits every compose call below is started with.
$(foreach limit,$(shell COMPOSE='$(STACK)' scripts/limits.sh),$(eval export $(limit)))

# Process substitution in the shell target needs bash, not sh.
SHELL := /bin/bash

.DEFAULT_GOAL := help

# `make db new` reads as a subcommand, but make sees two goals. Absorb
# everything after the subdivision name into do-nothing rules so only the
# delegation runs. Root target names are left alone, otherwise make warns about
# the override.
SUBS := db
ROOT_GOALS := help init install reregister shell lint check build pull up down \
	restart logs ps status limits \
	backup restore psql clean build-py \
	llm-model-install api-logs eval eval-up eval-down eval-checks \
	eval-baseline replay parity parity-record parity-web parity-web-record \
	test test-all test-py test-eval \
	agent agent-test agent-fmt agent-clippy agent-lock $(SUBS)
ifneq (,$(filter $(firstword $(MAKECMDGOALS)),$(SUBS)))
SUBARGS := $(wordlist 2,$(words $(MAKECMDGOALS)),$(MAKECMDGOALS))
$(eval $(filter-out $(ROOT_GOALS),$(SUBARGS)):;@:)
endif

.PHONY: help init install reregister limits \
	shell lint check build pull up down restart logs ps web-logs \
	token auth-secret \
	status backup restore psql clean build-py lock \
	db zones \
	llm-model-install api-logs eval eval-up eval-down eval-checks \
	replay parity parity-record parity-web parity-web-record \
	test test-all test-py test-eval \
	agent agent-test agent-fmt agent-clippy agent-lock \
	require-venv require-env require-not-root require-model

help:  ## Show the current version and the available targets
	@echo "$(NAME) $(VERSION)"
	@echo
	@echo "Targets:"
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-10s %s\n", $$1, $$2}' \
		$(MAKEFILE_LIST)
	@echo
	@echo "  db <target>"
	@echo
	@$(MAKE) --no-print-directory -C $(MIGRATIONS_DIR) \
		help | sed 's/^\(.\)/      \1/'
	@echo

init:  ## Create the virtualenv and install the pre-commit hooks
	python3 -m venv --prompt $(NAME) $(VENV)
	$(PIP) install --require-hashes -r requirements-tools.txt
	# The commit adapter is optional. Where it cannot be installed, commitizen
	# falls back to its own rules and .cz.yaml has to stop naming this one.
	-$(PIP) install --require-hashes -r requirements-cz.txt
	@rm -f $(PY_INSTALLED)
	@$(MAKE) --no-print-directory $(PY_INSTALLED)
	$(VENV)/bin/pre-commit install --install-hooks
	@test -f .env || install -m 0600 .env.example .env
	@echo "Initialization complete. Edit .env, then run 'make build && make up'."

# Everything a codebase needs to be usable from an agent, in one pass: the
# `enggraph` server registered for both agents, an instruction file, the
# selection generated from what the tree actually holds and stored on the
# project row, and the projects row the rest of the stack addresses the tree
# by. Nothing is written into the tree being onboarded except the agent files
# themselves; the skills arrive from the MCP server.
#
# AGENT_ROOT is the codebase being onboarded; it defaults to the directory make
# was called from, so `make -C` here from inside a codebase onboards it (-C
# moves CURDIR but leaves PWD naming the caller). Nothing it writes replaces a
# file that exists, which is what makes a second run safe: it fills in
# whatever is missing and reports the rest as kept.
#
# TYPE= categorises the project for the cross-project search - codebase, docs
# or config - and is stored with the row; empty keeps whatever a project was
# registered as before. SHELL_RC= names the rc file the shell aliases earlier
# versions wrote are taken out of. PERMISSIONS=0 leaves
# ~/.claude/settings.json alone,
# at the price of a confirmation prompt on every call the agent makes.
# GEMINI_TRUST=1 writes `trust: true` for Gemini, which skips its prompts.
# ALLOW_PLAIN_HTTP=1 lets STACK_URL be plain http to another machine.
# MAKE_PREFIX is how the onboarded codebase reaches these targets, substituted
# into the instruction file: a plain `make` from inside this repository, and
# `make -C` here from anywhere else, since the stack lives here and nothing of
# it is in the other repository. A codebase reaching this through a proxy
# target of its own passes that instead.
AGENT_ROOT ?= $(or $(realpath $(PWD)),$(CURDIR))
MAKE_PREFIX ?= $(if $(filter $(abspath $(AGENT_ROOT)),$(CURDIR)),make,make -C $(CURDIR))
SHELL_RC ?=
PERMISSIONS ?=
GEMINI_TRUST ?=
ALLOW_PLAIN_HTTP ?=

# Which tree the onboarded project reads, which is AGENT_ROOT itself unless
# it is said otherwise. SOURCE=none registers the project without a tree at
# all: the row, the agent files and the address exist, and what it holds is
# other projects - which is what an organization is.
SOURCE ?= $(AGENT_ROOT)
EMPTY = $(filter none,$(SOURCE))

# The one command a codebase needs. It offers the tree through its host agent,
# installing the agent when it is missing, waits for an operator to bind it and
# writes the agent files - but it does not index. That is a button in the
# dashboard, because an index run is not part of setting up.
#
# FORCE=1 turns a re-run into a refresh: every file this version would write
# and the tree already has is shown as a diff and asked about, one at a time.
#
# STACK_URL names a stack on another host, AGENT_LAYOUT= is xdg or system,
# AGENT_FROM_SOURCE=1 builds the binary here and AGENT_WAIT= is how many seconds
# an operator gets to bind the project.
install: require-not-root  ## Onboard AGENT_ROOT through its host agent (SOURCE=none leaves it empty, TYPE= categorises it)
	@STACK_URL='$(STACK_URL)' \
		AGENT_LAYOUT='$(AGENT_LAYOUT)' AGENT_FROM_SOURCE='$(AGENT_FROM_SOURCE)' \
		AGENT_WAIT='$(AGENT_WAIT)' \
		AGENT_ROOT='$(abspath $(AGENT_ROOT))' PROJECT_NAME='$(PROJECT_NAME)' \
		MAKE_PREFIX='$(MAKE_PREFIX)' SHELL_RC='$(SHELL_RC)' \
		PERMISSIONS='$(PERMISSIONS)' GEMINI_TRUST='$(GEMINI_TRUST)' FORCE='$(FORCE)' \
		ALLOW_PLAIN_HTTP='$(ALLOW_PLAIN_HTTP)' \
		SOURCE='$(if $(EMPTY),none,$(abspath $(SOURCE)))' \
		TYPE='$(TYPE)' scripts/install.sh

# Onboarding writes each codebase's agent files once, so a codebase onboarded
# before this project was renamed still addresses the server as `context`.
# This runs the registration step alone over every project that reads a whole
# tree, which moves that entry under the new key.
reregister: require-env  ## Rewrite every onboarded codebase's agent configuration
	@COMPOSE='$(STACK)' scripts/reregister.sh

shell: require-venv  ## Open an interactive subshell with the virtualenv activated
	@$(SHELL) --rcfile <(cat ~/.bashrc 2> /dev/null; \
		echo 'source $(CURDIR)/$(VENV)/bin/activate') -i || true

lint: require-venv  ## Run the pre-commit hooks over every file, cargo only when the host agent changed
	$(VENV)/bin/pre-commit run --all-files

check: lint  ## Alias for lint

# Run after any pin changes, in a pyproject.toml or in requirements.toml: the
# images and the virtualenv install only what these files hash.
lock:  ## Resolve every pin into the hashed requirement files (needs uv)
	@python3 scripts/lock.py

# Both services build under the reference compose runs, so a build replaces
# what the stack starts. That is worth saying out loud: the summary is how you
# see the image id actually moved, and a running stack still holds the previous
# one until it is recreated.
build: build-py  ## Build every service image
	@if [ -f $(RELEASE_COMPOSE) ]; then rm -f $(RELEASE_COMPOSE); \
		echo "  removed $(RELEASE_COMPOSE): 'make up' runs this build"; fi
	@for ref in $(PY_REFS); do \
		$(DOCKER) image ls --format \
			'{{.Repository}}:{{.Tag}}  {{.ID}}  {{.Size}}' "$$ref" \
			| sed 's/^/  /'; \
	done
	@test -z "$$($(STACK) ps -q 2> /dev/null)" \
		|| echo "  stack is running, 'make up' recreates it with these"

build-py:
	@for one in $(PY_IMAGES); do \
		$(DOCKER) build -f packages/$$one/Dockerfile \
			-t $(REGISTRY)/$(NAMESPACE)/$$one:$(TAG) . || exit 1; \
	done

# The other end of `build`: the release this checkout is at, its compose file
# naming every image by digest, so what runs is what the release pushed and
# not whatever a moving :latest points at today.
pull:  ## Fetch the release's compose file and pull the images it names by digest
	@curl -fsSL --proto '=https' --tlsv1.2 -o $(RELEASE_COMPOSE).part \
		'$(RELEASES)/v$(VERSION)/$(RELEASE_COMPOSE)' \
		|| { rm -f $(RELEASE_COMPOSE).part; echo "release v$(VERSION) carries no" \
			"$(RELEASE_COMPOSE); 'make build' builds the images here" >&2; exit 1; }
	@if grep -E '^[[:space:]]*image:' $(RELEASE_COMPOSE).part | grep -v '@sha256:'; then \
		rm -f $(RELEASE_COMPOSE).part; \
		echo "an image of release v$(VERSION) is not named by digest" >&2; exit 1; fi
	@mv -f $(RELEASE_COMPOSE).part $(RELEASE_COMPOSE)
	$(STACK) --profile index pull

# The viewer is named here rather than left to a bare `up` so that /graph,
# which the dashboard proxies, answers on a stack this target started.
#
# Compose loads an override by itself, so one `make mounts` generated would
# go on mounting trees the agents now serve. It is the user's file to delete.
# Read the way compose reads them: the environment first, then .env.
GATEWAY_BIND ?= $(shell sed -n 's/^GATEWAY_BIND=//p' .env 2>/dev/null | tail -1)
AUTH_ENFORCE ?= $(shell sed -n 's/^AUTH_ENFORCE=//p' .env 2>/dev/null | tail -1)
COMPOSE_PROFILES ?= $(shell sed -n 's/^COMPOSE_PROFILES=//p' .env 2>/dev/null | tail -1)
comma := ,
AUTH_SERVICES := $(if $(filter auth,$(subst $(comma), ,$(COMPOSE_PROFILES))),rauthy)

up: require-env  ## Start the database, the services, the embedder and the entry point
	@if [ -f docker-compose.override.yaml ] \
			&& head -n 1 docker-compose.override.yaml \
				| grep -q "^# Generated by 'make mounts'"; then \
		echo "docker-compose.override.yaml was generated by 'make mounts'," \
			"which is gone: every tree is read through its host agent." \
			"Delete the file, then run 'make up' again." >&2; \
		exit 1; \
	fi
	@case "$(or $(GATEWAY_BIND),0.0.0.0)" in \
		127.*|localhost|::1|'[::1]') ;; \
		*) [ "$(or $(AUTH_ENFORCE),on)" = on ] || echo "WARNING: the gateway" \
			"binds $(GATEWAY_BIND) with AUTH_ENFORCE=$(or $(AUTH_ENFORCE),on):" \
			"anonymous requests from the network are passed on." >&2 ;; \
	esac
	$(STACK) up -d postgres valkey embedder worker-api embed summarize \
		mcp-server viewer web nginx $(AUTH_SERVICES)

limits:  ## Show the CPU and memory each service gets from STACK_CPUS and STACK_MEM
	@COMPOSE='$(STACK)' scripts/limits.sh

# The index job sits behind a profile, so a plain `down` does not see it: a
# indexer container left over from a run keeps the network alive and
# the teardown ends in "Resource is still in use". Name the profile so the
# whole project goes.
down:  ## Stop the stack, keeping the database volume
	$(STACK) --profile index down --remove-orphans

restart: down up  ## Recreate the running services

GATEWAY_PORT ?= $(shell sed -n 's/^GATEWAY_PORT=//p' .env 2>/dev/null)
GATEWAY_PORT := $(or $(GATEWAY_PORT),3000)

api-logs:  ## Follow the API log
	$(STACK) logs -f worker-api

web-logs:  ## Follow the dashboard log, where AUTH_ENFORCE=warn names anonymous requests
	$(STACK) logs -f web

KIND ?= mcp
TOKEN_PROJECTS ?= *
SCOPES ?= read
token:  ## Issue a token and print it once: WHO=<name> [KIND=mcp|api|operator] [TOKEN_PROJECTS=*] [SCOPES=read]
	@test -n "$(WHO)" || { echo "WHO= is required" >&2; exit 1; }
	@$(STACK) exec -T web python -m enggraph.core.authn issue \
		--kind '$(KIND)' --name '$(WHO)' --projects '$(TOKEN_PROJECTS)' \
		--scopes '$(SCOPES)'

# Rauthy generates the dashboard client's secret on its first start; this
# reads it back into the files the dashboard is pointed at.
auth-secret:  ## Write the Rauthy client id and secret under secrets/
	@install -d -m 0750 secrets && chmod 0750 secrets
	@umask 027 && printf 'enggraph\n' > secrets/oidc_client_id.part
	@umask 027 && $(STACK) --profile auth exec -T rauthy /app/rauthy bootstrap \
		get --kind client --id enggraph --field secret \
		| sed 's/^[A-Z0-9_]*=//' > secrets/oidc_client_secret.part \
		&& [ "$$(tr -d '\n' < secrets/oidc_client_secret.part | wc -c)" -eq 64 ] \
		|| { rm -f secrets/oidc_client_*.part; exit 1; }
	@# Yours and your group's: the dashboard is given that group, and no uid of yours.
	@chmod 0640 secrets/oidc_client_id.part secrets/oidc_client_secret.part
	@mv -f secrets/oidc_client_id.part secrets/oidc_client_id
	@mv -f secrets/oidc_client_secret.part secrets/oidc_client_secret
	@[ "$$(id -gn)" = "$$(id -un)" ] || echo "WARNING: secrets/ belongs to the" \
		"group $$(id -gn), whose other members read the client secret too" >&2
	@echo "wrote secrets/oidc_client_id and secrets/oidc_client_secret;" \
		"'make up' hands the dashboard the group that reads them"

logs:  ## Follow the logs of the running services
	$(STACK) logs -f

ps:  ## Show the state of every service
	$(STACK) ps

# Answers two questions `ps` cannot: is the server reachable, and is anything
# actually using it. `sessions` in the health payload counts connected MCP
# clients, so zero there means no client attached however healthy the containers
# look. Every step is best-effort: a stopped stack reports what is missing
# rather than failing the target.
#
# GATEWAY_PORT is read out of .env rather than from `$(STACK) port`, which
# only answers while the container runs and would leave the address
# unprintable in exactly the case worth reporting.
#
# The service list goes through xargs rather than `tr`: compose prints a bare
# newline when nothing runs, and a translated newline is a space, which is not
# empty enough for the shell default to fire.
status: require-env  ## Show whether the stack runs and whether anything uses it
	@running=$$($(STACK) ps --services --filter status=running 2> /dev/null \
		| xargs); \
	echo "containers: $${running:-none running}"; \
	port=$$(sed -n 's/^GATEWAY_PORT=//p' .env | tail -1); \
	port=$${port:-3000}; \
	health=$$(curl -sS localhost:$$port/health 2> /dev/null); \
	echo "health:     $${health:-unreachable on localhost:$$port}"; \
	dash=$$(curl -sS localhost:$$port/api/health 2> /dev/null); \
	echo "dashboard:  $${dash:-unreachable on localhost:$$port/api}"; \
	graph=$$($(STACK) exec -T postgres psql -U "$${POSTGRES_USER:-user}" \
		-d "$${POSTGRES_DB:-context}" -tAc "select string_agg( \
			p.name || ' (' || c.nodes || ')', ', ' order by p.name) \
			from projects p, lateral ( \
				select count(*) as nodes from nodes g \
				 where g.project = p.name) c" \
		2> /dev/null | tr -d '\r'); \
	echo "graph:      $${graph:-unavailable}"; \
	schema=$$($(STACK) exec -T postgres psql -U "$${POSTGRES_USER:-user}" \
		-d "$${POSTGRES_DB:-context}" -tAc "select version_num \
			from alembic_version" 2> /dev/null | tr -d '\r'); \
	echo "schema:     $${schema:-unmigrated}"

BACKUP_DIR ?=
INDEXED := $(if $(PROJECT),$(abspath $(PROJECT)),)

# The weights the embedder runs. Mounted read-only at /models by compose, so
# MODEL_DIR is the host half of that mount and MODEL_NAME is the same file name
# on both sides - which is what stops the download and the container disagreeing
# about which model is in use.
#
# MODEL= picks one of the names below. The upstream file name is kept as it is,
# so several can sit in the directory at once.
MODEL ?= qwen-1.5b
# The table of models lives in worker/enggraph_worker/catalogue.py, which is also
# what the machine with the GPU reads: two copies would drift, and the Windows
# half cannot run this Makefile.
# Any interpreter answers: the catalogue is a table and imports nothing. The
# venv is preferred only so a machine without a system python3 still works.
CATALOGUE_PYTHON := $(if $(wildcard $(PYTHON)),$(PYTHON),python3)
CATALOGUE := PYTHONPATH='$(CURDIR)/worker' $(CATALOGUE_PYTHON) -m enggraph_worker.catalogue
MODELS := $(shell $(CATALOGUE) list 2>/dev/null)
MODEL_NAME := $(shell $(CATALOGUE) file '$(MODEL)' 2>/dev/null)
MODEL_DIR := $(HOME)/.local/share/enggraph/models
MODEL_FILE := $(MODEL_DIR)/$(MODEL_NAME)

# Downloaded beside the target name and moved into place only once it is a
# GGUF file: without `-f` curl saves the error page under the model's name and
# exits 0, and llama.cpp is then the one to report it, a run later.
llm-model-install: require-model  ## Download model weights (MODEL=, FORCE=1)
	@PYTHONPATH='$(CURDIR)/worker' $(CATALOGUE_PYTHON) -m enggraph_worker.download \
		--model '$(MODEL)' --dir '$(MODEL_DIR)' $(if $(FORCE),--force)

require-model:
	@test -n '$(MODEL_NAME)' || { \
		echo "unknown MODEL=$(MODEL), pick one of: $(MODELS)" >&2; \
		exit 1; \
	}

# The other maintenance pair: `backup` writes, `restore` puts back. Both take
# the same selectors the dashboard drops by - nothing named means everything -
# and both leave the destination directory to the script, which defaults it
# next to the database rather than reading a setting for it.
#
# FILE= names one file instead of the generated name, and then rotation leaves
# it alone: KEEP=N only ever prunes files this naming scheme produced, and each
# kind on its own.
backup: require-env  ## Back up the database, or PROJECT= / PROJECT_NAME= alone
	@COMPOSE='$(STACK)' BACKUP_PATH='$(INDEXED)' \
		BACKUP_NAME='$(PROJECT_NAME)' BACKUP_FILE='$(FILE)' \
		BACKUP_DIR='$(BACKUP_DIR)' KEEP='$(KEEP)' scripts/backup.sh

# No default here, for the reason a drop never has one: a bare invocation
# that replaces a database is the accident worth designing out.
restore: require-env  ## Restore FILE= over the database or over one project
	@COMPOSE='$(STACK)' BACKUP_FILE='$(FILE)' BACKUP_DIR='$(BACKUP_DIR)' \
		FORCE='$(FORCE)' scripts/restore.sh

psql: require-env  ## Open a psql session against the context database
	$(STACK) exec postgres psql -U "$${POSTGRES_USER:-user}" -d "$${POSTGRES_DB:-context}"

# The database lives in a bind mount, not a volume, so `down -v` never reached
# it: that flag only drops named and anonymous volumes. Emptying the directory
# here is what makes the next `up` a fresh database - the migrate service
# rebuilds the schema into it - and what stops a regenerated
# POSTGRES_PASSWORD from meeting a database that still
# holds the old one and refuses every connection.
#
# The files belong to the postgres uid, so the host user cannot remove them.
# Compose runs the deletion as root inside the postgres service itself, which
# also means the path stays resolved by compose rather than parsed again here.
clean: require-env  ## Remove the containers, the database and the built images
	@test -n "$(FORCE)" || { \
		echo "This empties the database, and the index goes with it."; \
		read -r -p "Continue? [y/N] " reply; \
		case "$$reply" in [yY]*) ;; *) echo "aborted"; exit 1 ;; esac; \
	}
	$(STACK) --profile index down --remove-orphans
	$(STACK) run --rm --no-deps --user root --entrypoint sh postgres -c \
		'rm -rf /var/lib/postgresql/data/..?* \
			/var/lib/postgresql/data/.[!.]* \
			/var/lib/postgresql/data/*'
	$(STACK) --profile index down -v --remove-orphans
	-$(DOCKER) image rm $(PY_REFS)

zones:  ## Refresh the IANA root zones a two-label host name is checked against
	@scripts/update_zones.sh

# The sub-Makefile owns its own target list, so everything after the
# subdivision name is passed straight through: `make db new NAME=<slug>`.
db:
	@$(MAKE) --no-print-directory -C $(MIGRATIONS_DIR) \
		COMPOSE='$(COMPOSE) -f $(CURDIR)/docker-compose.yaml' $(SUBARGS)

# The evaluation harness runs against a stack of its own: a tmpfs database on
# EVAL_DB_PORT, an MCP server on EVAL_MCP_PORT and the dashboard on
# EVAL_WEB_PORT, all on loopback.
EVAL_DB_PORT ?= 55432
EVAL_MCP_PORT ?= 53000
EVAL_WEB_PORT ?= 53002
EVAL_GATEWAY_PORT ?= 53004
# The database password and the internal token of one run, made by `eval-up`
# and readable by its user alone; the checks on the host read the pgpass file.
EVAL_SECRETS := .eval-stack
EVAL_ENV_FILE := --env-file $(EVAL_SECRETS)/env
EVAL_COMPOSE := EVAL_DB_PORT=$(EVAL_DB_PORT) EVAL_MCP_PORT=$(EVAL_MCP_PORT) \
	EVAL_WEB_PORT=$(EVAL_WEB_PORT) EVAL_GATEWAY_PORT=$(EVAL_GATEWAY_PORT) \
	EVAL_CORPUS=$(realpath eval/corpus) $(COMPOSE) $(EVAL_ENV_FILE) \
	-f docker-compose.eval.yaml
EVAL_AGENT = COMPOSE='$(COMPOSE) $(EVAL_ENV_FILE)' EVAL_GATEWAY_PORT='$(EVAL_GATEWAY_PORT)' \
	AGENT_BIN='packages/agent/target/$(AGENT_TARGET)/release/enggraph-agent' \
	scripts/eval-agent.sh
EVAL_ENV := EVAL_DATABASE_URL=postgresql://eval@127.0.0.1:$(EVAL_DB_PORT)/eval \
	PGPASSFILE=$(CURDIR)/$(EVAL_SECRETS)/pgpass \
	EVAL_MCP_URL=http://127.0.0.1:$(EVAL_MCP_PORT)
BENCHMARK := $(VENV)/bin/python packages/mcp/eval/run.py

eval-up: agent $(EVAL_SECRETS)/env  ## Start the throwaway eval stack, serve eval/corpus through a host agent and index it
	$(EVAL_COMPOSE) up -d --wait postgres mcp-server web gateway
	@$(EVAL_AGENT) up
	$(EVAL_COMPOSE) --profile index run --rm indexer
	$(EVAL_COMPOSE) --profile index run --rm indexer-beta

# Kept while the stack runs: its database was started with this password.
$(EVAL_SECRETS)/env:
	@umask 077 && mkdir -p $(EVAL_SECRETS) && chmod 0700 $(EVAL_SECRETS) \
		&& password="$$(python3 -c 'import secrets; print(secrets.token_hex(24))')" \
		&& token="$$(python3 -c 'import secrets; print(secrets.token_hex(24))')" \
		&& printf '127.0.0.1:%s:eval:eval:%s\n' '$(EVAL_DB_PORT)' "$$password" \
			> $(EVAL_SECRETS)/pgpass \
		&& printf 'EVAL_DB_PASSWORD=%s\nEVAL_WORKER_TOKEN=%s\n' "$$password" "$$token" \
			> $(EVAL_SECRETS)/env

# Compose reads the file to take the stack down too, so one is made if none is left.
eval-down: $(EVAL_SECRETS)/env  ## Stop its agent, remove the eval stack and its database
	@$(EVAL_AGENT) down
	$(EVAL_COMPOSE) --profile index down -v --remove-orphans
	@rm -f $(EVAL_SECRETS)/env $(EVAL_SECRETS)/pgpass
	@if [ -d $(EVAL_SECRETS) ]; then rmdir $(EVAL_SECRETS); fi

# The benchmark goes first: the tool check writes and restores, and a failed
# restore should not be what the benchmark scores. ARGS= reaches the benchmark.
eval: require-venv $(PY_INSTALLED)  ## Run the benchmark, SQL and MCP checks against the eval stack
	$(EVAL_ENV) $(BENCHMARK) $(ARGS)
	@$(MAKE) --no-print-directory eval-checks

eval-checks: require-venv $(PY_INSTALLED)  ## Run the SQL and MCP tool tests against a running eval stack
	$(EVAL_ENV) $(VENV)/bin/pytest -q -m db

# What the working tree changed against HEAD, or the last commit on a clean
# tree, picks the suites: scripts/affected.py says which and why.
test: require-venv $(PY_INSTALLED)  ## Run the test suites the changes reach, the stack ones only when needed
	@PYTEST='$(VENV)/bin/pytest' MAKE_BIN='$(MAKE)' ARGS='$(ARGS)' \
		$(PYTHON) scripts/affected.py

test-all: test-py test-eval  ## Run every test suite, the stack ones on a throwaway eval stack
	@$(MAKE) --no-print-directory agent-test ARGS=

test-py: require-venv $(PY_INSTALLED)  ## Run the Python tests that need no stack (ARGS= reaches pytest)
	$(VENV)/bin/pytest -q $(ARGS)

# Built first so the stack runs the working tree, not the last `make build`.
# The stack is removed whether the checks pass or not, and their status wins.
test-eval: require-venv  ## Build, start the eval stack, run the benchmark, SQL and MCP tool tests, remove it
	@$(MAKE) --no-print-directory build-py
	@status=0; $(MAKE) --no-print-directory eval-up && $(MAKE) --no-print-directory eval \
		|| status=$$?; $(MAKE) --no-print-directory eval-down; exit $$status

# The same throwaway stack as test-eval; only the benchmark runs, and it rewrites
# eval/baseline.<mode>.json instead of gating against it.
eval-baseline: require-venv  ## Build, start the eval stack, re-record the benchmark baseline, remove it
	@$(MAKE) --no-print-directory build-py
	@status=0; $(MAKE) --no-print-directory eval-up \
		&& $(EVAL_ENV) $(BENCHMARK) --update-baseline $(ARGS) \
		|| status=$$?; $(MAKE) --no-print-directory eval-down; exit $$status

# Every tool is asked the same questions before and after a change to the
# server: the first target records its answers, the second holds it to them.
PARITY := $(VENV)/bin/python packages/mcp/eval/parity.py

parity-record: require-venv  ## Record what the MCP server answers on a running eval stack
	$(PARITY) record --url http://127.0.0.1:$(EVAL_MCP_PORT)

parity: require-venv  ## Check the MCP server against the recorded answers on a running eval stack
	$(PARITY) check --url http://127.0.0.1:$(EVAL_MCP_PORT)

# The same gate for the dashboard's /api: its answers are what the pages show.
PARITY_WEB := $(VENV)/bin/python packages/web/eval/parity.py

parity-web-record: require-venv  ## Record what the dashboard API answers on a running eval stack
	$(PARITY_WEB) record --url http://127.0.0.1:$(EVAL_WEB_PORT)

parity-web: require-venv  ## Check the dashboard API against the recorded answers on a running eval stack
	$(PARITY_WEB) check --url http://127.0.0.1:$(EVAL_WEB_PORT)

# Each suggestion that kept its queries and names nodes is a question with a
# known answer, asked again of the running stack.
replay: require-venv  ## Replay the queries suggestions recorded against the live MCP server, reporting hit@k
	REPLAY_MCP_URL=http://127.0.0.1:$(GATEWAY_PORT) \
		$(VENV)/bin/python packages/mcp/eval/replay.py

# The musl target is what makes the release binary static.
AGENT_TARGET ?= $(shell uname -m)-unknown-linux-musl
AGENT_CARGO = cd packages/agent && cargo

agent:  ## Build the static host agent into packages/agent/target/<target>/release/
	$(AGENT_CARGO) build --release --locked --target $(AGENT_TARGET)

agent-test:  ## Run the host agent's tests (ARGS= reaches cargo test)
	$(AGENT_CARGO) test --locked $(ARGS)

agent-fmt:  ## Check the host agent's formatting
	$(AGENT_CARGO) fmt --check

agent-clippy:  ## Lint the host agent
	$(AGENT_CARGO) clippy --locked --all-targets -- -D warnings

# Run by `cz bump`, which moves the crate's version: only that line of the lock
# changes, and --locked would refuse the build until it does.
agent-lock:  ## Bring Cargo.lock to the crate's own version, writing it if missing
	$(AGENT_CARGO) update --workspace

$(PY_INSTALLED): requirements-dev.txt \
		$(foreach one,$(PY_PACKAGES),packages/$(one)/pyproject.toml) | require-venv
	$(PIP) install --require-hashes -r requirements-dev.txt
	$(PIP) install --no-deps --no-build-isolation \
		$(foreach one,$(PY_PACKAGES),-e packages/$(one))
	@touch $@

require-venv:
	@test -x $(PYTHON) || { \
		echo "$(VENV) is missing or broken, run 'make init' first" >&2; \
		exit 1; \
	}

require-env:
	@test -f .env || { \
		echo ".env is missing, copy .env.example and fill it in" >&2; \
		exit 1; \
	}
	@chmod 600 .env
	@grep -qE '^WORKER_API_TOKEN=.{16,}' .env || { \
		sed -i '/^WORKER_API_TOKEN=/d' .env; \
		printf 'WORKER_API_TOKEN=%s\n' "$$(openssl rand -hex 24)" >> .env; \
		echo "Generated WORKER_API_TOKEN in .env: the API serves file text" \
			"and refuses to start without one." >&2; \
	}
	@grep -qE '^POSTGRES_APP_PASSWORD=.{16,}' .env || { \
		sed -i '/^POSTGRES_APP_PASSWORD=/d' .env; \
		printf 'POSTGRES_APP_PASSWORD=%s\n' "$$(openssl rand -hex 24)" >> .env; \
		echo "Generated POSTGRES_APP_PASSWORD in .env: the services connect" \
			"with it, as a role the migrate job creates." >&2; \
	}

# Under sudo the agents' own state lives in /root, so an install would land
# where the user running them never looks.
require-not-root:
	@test -z "$$SUDO_USER" || { \
		echo "Run this without sudo: it registers the server for $$SUDO_USER" >&2; \
		exit 1; \
	}
