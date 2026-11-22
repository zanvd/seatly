# Seatly

An event-registration app. Organizers publish events with a limited number of seats. Attendees hold a seat, confirm it
before the hold runs out, or join a waitlist when the event is full.

It is a Django app with Postgres, Redis and Celery (a worker, an expiry worker and Celery Beat), all run by Docker
Compose.

## Run it

You need Docker with Compose.

```bash
cp .env.example .env
docker compose up
```

`make up` does the same in the background and also builds the images (`make logs` follows the output, `make down`
stops the stack). Either way the stack runs the migrations and then `seed_demo` (below). The site is at
http://localhost:8000.

`.env.example` works as it is for local development. Docker Compose expands `${VAR}` in it, so write a literal `$` as
`$$`.

## Demo data

`python manage.py seed_demo` creates 2 organizers (in the `organizers` group), 10 attendees and 8 events: a draft, a
cancelled event, a full one with a waitlist, two with one seat left, one with plenty of seats, an empty one and a past
one, with held, confirmed, cancelled and expired reservations. It is safe to run again: users and events that exist
are left alone, except that `organizer1` and `organizer2` are put back in the `organizers` group.

The stack runs it for you on every start. To run it by hand:

```bash
docker compose run --rm web python manage.py seed_demo
```

Log in at http://localhost:8000/auth/login/. All demo accounts have the password `demo-pass-123` and are for local
development only:

| Username                    | Email                       | Role      |
|-----------------------------|-----------------------------|-----------|
| `organizer1`, `organizer2`  | `<username>@example.com`    | organizer |
| `attendee1` to `attendee10` | `<username>@example.com`    | attendee  |

The command refuses to run with `DEBUG` off, because of that shared password; `--force` overrides it.

The demo holds last 24 hours, not `SEAT_HOLD_MINUTES`, so they are still on screen when you look.

## JSON API

Published events that haven't started are also read-only JSON, the same ones the home page lists, soonest first and 20
to a page:

```bash
curl http://localhost:8000/api/events/
curl http://localhost:8000/api/events/<slug>/
```

Each event has `slug`, `title`, `description`, `venue`, `starts_at`, `ends_at`, `capacity` and `seats_left`, counted
live. A draft, cancelled or started event is a 404.

Requests are throttled, counted in Redis: 60 a minute for an anonymous client and 120 for a logged-in user, then a 429
with `Retry-After`. Clients are told apart by address, so set `API_NUM_PROXIES` to the number of reverse proxies in
front of the app (0 when there are none, the default). If Redis is down, requests go through uncounted.

## Development

Tests run in Docker Compose, so they get the same Postgres and Redis as the app:

```bash
make test
make test ARGS="tests/events"   # part of the suite
```

Ruff and mypy run on the host, through [uv](https://docs.astral.sh/uv/), so install it first:

```bash
make lint        # ruff check and ruff format --check
make format      # fix what ruff can fix, and format
make typecheck   # mypy
```

CI runs `make lint`, `make typecheck` and `make test`. `make hooks` turns on the repository's pre-commit hook, which
runs the first two.

Two more targets: `make migr-gen ARGS="events --name add_x"` makes a migration, and `make migr-run` applies migrations.

## Production setup

`compose.prod.yaml` is an override for `compose.yaml` that runs `web` under gunicorn, with `DEBUG` off, from an image
that holds the code and only the runtime dependencies (no pytest, mypy or ruff). The static files, the brand assets and
the web manifest are collected when the image is built and served by WhiteNoise.

```bash
docker compose -f compose.yaml -f compose.prod.yaml up --build -d
```

It reads the same `.env`: set a real `SECRET_KEY`, `ALLOWED_HOSTS` and `SITE_URL` there first. `make up` stays on the
development setup. It doesn't set up HTTPS: put a TLS-terminating proxy in front of it.

## Watching a hold expire

A new reservation holds its seat for `SEAT_HOLD_MINUTES` (10 by default). To see a hold run out without waiting, set it
to 1 in `.env` and recreate the stack:

```bash
sed -i.bak 's/^SEAT_HOLD_MINUTES=.*/SEAT_HOLD_MINUTES=1/' .env && rm .env.bak
docker compose up -d
```

Then reserve a seat as an attendee and watch the countdown on the event page. Celery Beat runs the expiry job every
minute, so the seat goes back, or to the first person on the waitlist, within a minute of the hold ending. The page
treats a hold past its time as expired straight away, before the job has marked it.

## Where the emails are

Seatly sends an email when a reservation is confirmed, when a waitlisted user is offered a seat, and when an event is
cancelled. Nothing is delivered in development: the console backend writes each email to the log of the Celery worker.

```bash
docker compose logs worker
docker compose logs --follow worker
```

The links in them start from `SITE_URL`.

## Design: seat locking

The risk is overbooking: two people taking the last seat at the same moment. These are the choices that rule it out.

- **A lock on the event row.** `reserve()` in [events/services.py](events/services.py) runs in a transaction and starts
  with `select_for_update()` on the event. Reservations for one event go through one at a time: the second waits for
  the first to commit, then counts that seat as taken. Different events don't wait for each other. Confirming,
  cancelling and promoting from the waitlist lock the same way.
- **A partial unique constraint.** A user can have only one held or confirmed reservation per event, enforced by the
  database (`reservation_active_unique`, on event and user, only where the status is held or confirmed). Cancelled and
  expired reservations don't count, so a user can reserve again. The constraint is the check itself: `reserve()`
  inserts and turns a violation into `AlreadyReserved`. It also covers writers that don't take the event lock, such as
  the admin.
- **Seats left is derived, not stored.** There is no counter to drift out of step. It is the event's capacity minus its
  held and confirmed reservations, computed in a query (`with_seats_left()`), never below 0. A hold past its
  `expires_at` still takes its seat until the expiry job marks it expired. The count is read on every request and never
  cached.
- **Idempotent tasks.** The expiry job can run twice, or late, without harm: running it again finds nothing to expire
  or promote. An email task takes ids, reads the stored rows when it runs and sends nothing if they no longer call for
  the email, such as a reservation cancelled after the task was queued. It skips stale work but doesn't deduplicate, so
  a repeat for a still-valid reservation can send a second email. If the broker is down when a task is queued, the
  failure is logged with the ids and the email is not sent.
- **Emails are sent on commit.** The tasks are queued with `transaction.on_commit()`, so a worker never reads a
  reservation that isn't committed yet, and a transaction that rolls back sends nothing.
