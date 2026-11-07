dc = docker compose
# One-off web container without db and redis, for tools that don't need them.
tool = $(dc) run --rm --no-deps web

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
	$(tool) ruff check
	$(tool) ruff format --check

.PHONY: format
format:
	$(tool) ruff check --fix
	$(tool) ruff format
