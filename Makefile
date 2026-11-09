dc = docker compose
mypy = uv run --locked mypy
ruff = uv run --locked ruff

.DEFAULT_GOAL := up

.PHONY: env
env: .env

.env:
	test -e .env || cp .env.example .env

.PHONY: up
up:
	$(dc) up --build -d

.PHONY: down
down:
	$(dc) down

.PHONY: logs
logs:
	$(dc) logs --follow

.PHONY: test
test:
	$(dc) run --rm web pytest

.PHONY: lint
lint:
	$(ruff) check
	$(ruff) format --check

.PHONY: format
format:
	$(ruff) check --fix
	$(ruff) format

.PHONY: typecheck
typecheck: .env
	$(mypy) .
