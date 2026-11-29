# quantdesk-api. Python repos share one venv at ../.venv (brief rule 7); CI passes VENV=.venv.
VENV ?= ../.venv
BIN := $(VENV)/bin
PY := $(BIN)/python
IMAGE ?= quantdesk-api:local
# quantdesk-core is pinned by commit (CORE_SHA) and installed on its own: pip cannot hash-lock a git dependency.
# Locally the sibling checkout must be at that commit; CI passes CORE_SRC=git+https://...@<sha>.
CORE_SHA := $(shell cat CORE_SHA)
CORE_SRC ?= ../quantdesk-core

.PHONY: ci bootstrap core core-export lint format typecheck test test-pg contracts contracts-write doubles docker lock

ci: lint typecheck test contracts doubles

bootstrap: core
	uv pip install --python $(PY) --require-hashes -r requirements-dev.txt

core:
	@if [ -d "$(CORE_SRC)/.git" ]; then \
	  dir=$$(mktemp -d) && git -C $(CORE_SRC) archive $(CORE_SHA) | tar -x -C "$$dir" && \
	  uv pip install --python $(PY) --no-deps "$$dir"; \
	else uv pip install --python $(PY) --no-deps "$(CORE_SRC)@$(CORE_SHA)"; fi

lint:
	$(BIN)/ruff check src scripts tests
	$(BIN)/ruff format --check src scripts tests

format:
	$(BIN)/ruff format src scripts tests
	$(BIN)/ruff check --fix src scripts tests

typecheck:
	$(BIN)/mypy

# The unit layer runs on SQLite (no Docker). The Postgres layer runs the same tests on a real Postgres 16 in a
# container (testcontainers) and is the CI job `test-postgres`; it needs Docker and `requirements-pg.txt`.
test:
	$(BIN)/pytest

test-pg:
	QD_TEST_POSTGRES=1 $(BIN)/pytest -m postgres

contracts:
	$(PY) scripts/contracts_hash.py --check

contracts-write:
	$(PY) scripts/contracts_hash.py --write

doubles:
	$(PY) scripts/check_no_test_doubles.py src/quantdesk_api

# The image builds offline from an export of core at CORE_SHA (git archive of the commit, never a working tree).
# CI makes the same export after its token checkout of core.
core-export:
	mkdir -p .core
	git -C $(CORE_SRC) archive $(CORE_SHA) | tar -x -C .core

docker: core-export
	docker build --build-context core=.core -t $(IMAGE) .

lock:
	uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.12 -c ../quantdesk-core/requirements.txt -o requirements.txt
	uv pip compile pyproject.toml --extra dev --generate-hashes --universal --python-version 3.12 -c ../quantdesk-core/requirements-dev.txt -o requirements-dev.txt
	uv pip compile pyproject.toml --extra dev --extra pg --generate-hashes --universal --python-version 3.12 -c ../quantdesk-core/requirements-dev.txt -o requirements-pg.txt
	uv pip compile requirements-build.in --generate-hashes --universal --python-version 3.12 -o requirements-build.txt
