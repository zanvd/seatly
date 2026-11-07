dc = docker compose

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
