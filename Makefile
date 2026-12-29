# A thin layer over the commands CONTRIBUTING.md documents in full. Each target is
# one command that also works typed out by hand; this only saves the long
# .venv-check paths.

PY := .venv-check/bin/python

.PHONY: help setup check doctor test test-browser lint format typecheck security clean

help:       ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/'

setup:      ## Create .venv-check, install everything, install the git hook
	./dev/setup.sh

check:      ## Report what the development environment is missing, changing nothing
	./dev/setup.sh --check

doctor:     ## Run lint, type check, static analysis and the test suite for real
	./dev/setup.sh --doctor

test:       ## The test suite, in parallel, as in CI
	$(PY) -m pytest -q

test-browser: ## Only the browser tests (HR_BROWSER=webkit for Safari's engine)
	$(PY) -m pytest -q tests/test_browser.py

lint:       ## ruff check and format check
	$(PY) -m ruff check app/ tests/
	$(PY) -m ruff format --check app/ tests/

format:     ## ruff format (writes changes)
	$(PY) -m ruff format app/ tests/

typecheck:  ## mypy
	$(PY) -m mypy app/

security:   ## vulture and bandit
	$(PY) -m vulture app/ --min-confidence 80
	$(PY) -m bandit -r app/

clean:      ## Remove the caches the targets above leave behind
	rm -rf .ruff_cache .mypy_cache .pytest_cache .hypothesis .coverage
