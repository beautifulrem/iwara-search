.DEFAULT_GOAL := help
.PHONY: help install fmt lint typecheck jscheck pre-commit test cov perf e2e check serve sync migrate docker build release

help: ## Show this help
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

install: ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

fmt: ## Format code
	uv run ruff format .
	uv run ruff check --fix .

lint: ## Lint (ruff)
	uv run ruff format --check .
	uv run ruff check .

typecheck: ## Static types (mypy --strict)
	uv run mypy

jscheck: ## Type-check the browser scripts (tsc --checkJs, needs Node)
	@test -x node_modules/.bin/tsc || npm ci
	npm run typecheck

pre-commit: ## Run all pre-commit hooks on all files
	uv run pre-commit run --all-files --show-diff-on-failure

test: ## Fast test suite
	uv run pytest -m "not slow and not e2e" -n auto

cov: ## Tests with coverage gate
	uv run pytest -m "not slow and not e2e" -n auto --cov

perf: ## Performance budgets on a 200k-movie synthetic database
	uv run pytest -m slow

e2e: ## Browser end-to-end + axe accessibility tests
	uv sync --group e2e
	uv run playwright install chromium
	uv run pytest -m e2e

check: lint typecheck jscheck pre-commit cov ## Everything CI runs except perf/e2e

serve: ## Development server with auto-reload
	uv run search-iwara serve --reload --port 8765

sync: ## Incremental sync
	uv run search-iwara sync latest

migrate: ## Create/upgrade the database schema
	uv run search-iwara db migrate

docker: ## Build the container image locally
	docker build -t search-iwara:local .

build: ## Build wheel and sdist into dist/
	uv build --out-dir dist

release: ## Prepare a release (usage: make release VERSION=0.3.0)
	@test -n "$(VERSION)" || (echo "usage: make release VERSION=X.Y.Z" >&2; exit 1)
	uv run python scripts/release.py prepare "$(VERSION)"
