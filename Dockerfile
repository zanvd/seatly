FROM python:3.14-slim AS base

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

# Match UID with host's for volume mounting.
RUN groupadd --gid 1000 app \
 && useradd --uid 1000 --gid app --create-home app \
 && install -d -o app -g app /app

WORKDIR /app

COPY pyproject.toml uv.lock ./


# Production: runtime dependencies only, and the static files collected. Build it with --target prod (compose.prod.yaml
# does). It has no pytest, mypy, ruff or django-stubs, but keeps django-stubs-ext, which settings import.
FROM base AS prod

# --no-default-groups skips every dependency group: the `dev` one and also `lint`, which is a default group too.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-default-groups

COPY --chown=app:app . .

USER app

# Settings read all of these, but collectstatic touches neither the database nor Redis, so these are placeholders for
# this command only, not baked into the image.
RUN SECRET_KEY=build-only DEBUG=False ALLOWED_HOSTS=localhost TIME_ZONE=UTC SITE_URL=http://localhost:8000 \
    SEAT_HOLD_MINUTES=10 DATABASE_URL=postgres://build@localhost/build REDIS_URL=redis://localhost:6379/0 \
    python manage.py collectstatic --noinput

EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000"]


# Development, the default target: dev dependencies, and the code mounted over /app by Compose.
FROM base AS dev

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-group lint

COPY --chown=app:app . .

USER app

EXPOSE 8000
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]
