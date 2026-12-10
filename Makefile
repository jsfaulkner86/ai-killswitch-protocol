.PHONY: install test sandbox lint format format-check validate drift clean help

PYTHON := python3
PIP    := pip

help:  ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*##"}; {printf "  %-14s %s\n", $$1, $$2}'

install:  ## Install all dependencies
	$(PIP) install -r requirements.txt
	$(PIP) install -r requirements-dev.txt

sandbox:  ## Run opt-in integration tests against public SMART/FHIR sandboxes (network)
	pytest tests/sandbox -m sandbox -v --tb=short

lint:  ## Run ruff linter
	ruff check integrations/ digital_twins/ tests/

format:  ## Run black formatter
	black integrations/ digital_twins/ tests/

format-check:  ## Check formatting without modifying files
	black --check integrations/ digital_twins/ tests/

test:  ## Run full pytest suite
	pytest tests/ -v --tb=short

validate:  ## Run IoT validator example
	$(PYTHON) -m integrations.iot_validator

drift:  ## Run drift detection example
	$(PYTHON) -m digital_twins.drift_detection

clean:  ## Remove __pycache__ and .pytest_cache
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name '*.pyc' -delete 2>/dev/null || true
