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

# make migr-gen ARGS="accounts --name add_x"
.PHONY: migr-gen
migr-gen:
	$(dc) run --rm web python manage.py makemigrations $(ARGS)

# make migr-run ARGS="accounts 0001"
.PHONY: migr-run
migr-run:
	$(dc) run --rm web python manage.py migrate $(ARGS)

# make test ARGS="tests/accounts"
.PHONY: test
test:
	$(dc) run --rm web pytest $(ARGS)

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

.PHONY: hooks
hooks:
	git config core.hooksPath .githooks
