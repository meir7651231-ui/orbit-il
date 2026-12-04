# Building management backend. All targets run locally with PROVIDER_MODE=mock.
VENV ?= .venv
PY := $(VENV)/bin/python
WHEELS ?= vendor/wheels
PORT ?= 8000

.PHONY: install wheels test test-serial test-postgres run run-prod seed lint migrate clean backup restore-check docker

# `make test` uses every core when pytest-xdist is installed (it is part of the dev tools and of the
# offline wheelhouse); without it the suite runs on one core. PYTHONHASHSEED makes the workers
# collect parametrised tests in the same order.
PYTEST_PARALLEL ?= $(shell $(PY) -c "import xdist" 2>/dev/null && echo "-n auto")

# Creates a virtualenv and installs the project with dev tools.
# If a local wheelhouse exists ($(WHEELS), built by `make wheels` on a machine
# with network), the install is fully offline.
install:
	python3 -m venv $(VENV)
	@if [ -d "$(WHEELS)" ]; then \
		echo "Installing offline from $(WHEELS)"; \
		$(PY) -m pip install --no-index --find-links "$(WHEELS)" -e ".[dev]"; \
	else \
		$(PY) -m pip install -e ".[dev]"; \
	fi

# Run once on a machine with network to allow offline installs elsewhere.
wheels:
	mkdir -p $(WHEELS)
	$(PY) -m pip wheel -w $(WHEELS) ".[dev]" "setuptools>=68" wheel
	rm -f $(WHEELS)/building_mgmt-*.whl

migrate:
	$(PY) -m alembic upgrade head

test:
	PROVIDER_MODE=mock PYTHONHASHSEED=0 $(PY) -m pytest $(PYTEST_PARALLEL)

test-serial:
	PROVIDER_MODE=mock PYTHONHASHSEED=0 $(PY) -m pytest

# The same suite against PostgreSQL (needs the `prod` extra): one worker, one database.
#   TEST_DATABASE_URL=postgresql://user:password@localhost:5432/bm_test make test-postgres
test-postgres:
	@test -n "$(TEST_DATABASE_URL)" || (echo "set TEST_DATABASE_URL=postgresql://..." && exit 2)
	PROVIDER_MODE=mock PYTHONHASHSEED=0 TEST_DATABASE_URL="$(TEST_DATABASE_URL)" $(PY) -m pytest

# Demo building, then the extra dashboard demo state (package 6). Both do nothing when already there.
seed: migrate
	$(PY) scripts/seed_demo.py
	$(PY) scripts/seed_dashboard_demo.py

run: migrate
	$(PY) -m uvicorn app.main:app --host 127.0.0.1 --port $(PORT)

# How production starts (see Dockerfile / scripts/start.sh): ONE process (the scheduler and the
# rate limiter live in it), behind the host's proxy.
run-prod:
	sh scripts/start.sh

backup:
	sh scripts/backup.sh

restore-check:
	sh scripts/restore_check.sh

docker:
	docker build -t building-mgmt .

lint:
	$(PY) -m ruff check app tests scripts

clean:
	rm -rf var/* .pytest_cache
