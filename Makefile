# quantdesk-api. Python repos share one venv at ../.venv (brief rule 7); CI passes VENV=.venv.
VENV ?= ../.venv
BIN := $(VENV)/bin
PY := $(BIN)/python
IMAGE ?= quantdesk-api:local
# quantdesk-core is pinned by commit (CORE_SHA) and installed on its own: pip cannot hash-lock a git dependency.
# Locally the sibling checkout must be at that commit; CI passes CORE_SRC=git+https://...@<sha>.
CORE_SHA := $(shell cat CORE_SHA)
CORE_SRC ?= ../quantdesk-core

.PHONY: ci bootstrap core lint format typecheck test test-pg contracts contracts-write doubles docker lock

ci: lint typecheck test contracts doubles

bootstrap: core
	uv pip install --python $(PY) --require-hashes -r requirements-dev.txt

core:
	@if [ -d "$(CORE_SRC)/.git" ]; then test "$$(git -C $(CORE_SRC) rev-parse HEAD)" = "$(CORE_SHA)" || { echo "$(CORE_SRC) is not at $(CORE_SHA)" >&2; exit 1; }; fi
	uv pip install --python $(PY) --no-deps "$(CORE_SRC)$(if $(findstring git+,$(CORE_SRC)),@$(CORE_SHA),)"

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

# GH_TOKEN reads the private quantdesk-core repository during the build (BuildKit secret, never stored in a layer).
docker:
	docker build --secret id=gh_token,env=GH_TOKEN -t $(IMAGE) .

lock:
	uv pip compile pyproject.toml --generate-hashes --universal --python-version 3.12 -c ../quantdesk-core/requirements.txt -o requirements.txt
	uv pip compile pyproject.toml --extra dev --generate-hashes --universal --python-version 3.12 -c ../quantdesk-core/requirements-dev.txt -o requirements-dev.txt
	uv pip compile pyproject.toml --extra dev --extra pg --generate-hashes --universal --python-version 3.12 -c ../quantdesk-core/requirements-dev.txt -o requirements-pg.txt
	uv pip compile requirements-build.in --generate-hashes --universal --python-version 3.12 -o requirements-build.txt
