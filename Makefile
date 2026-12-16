# Developer shortcuts. `make dev` makes ./.venv (with uv when it is
# installed, otherwise python3 -m venv) and installs labkeeper into it in
# editable mode, with pytest. `make test` runs the tests in it.
VENV := .venv
PY := $(VENV)/bin/python

.PHONY: dev test lint clean
dev:
	@if command -v uv >/dev/null 2>&1; then \
		uv venv --allow-existing $(VENV) && \
		uv pip install --python $(PY) -r requirements.lock -e . pytest; \
	else \
		python3 -m venv $(VENV) && \
		$(PY) -m pip install -r requirements.lock -e . pytest; \
	fi

test:
	@test -x $(PY) || $(MAKE) dev
	$(PY) -m pytest -q

lint:
	@if command -v ruff >/dev/null 2>&1; then ruff check src tests; else $(PY) -m pyflakes src tests; fi

clean:
	rm -rf .venv .pytest_cache .ruff_cache
