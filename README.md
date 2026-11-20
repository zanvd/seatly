# Seatly

An event-registration app.

## Run it

```bash
make up
```

This starts the stack and, after the migrations, runs `seed_demo` (below). The site is at http://localhost:8000.

## Demo data

`python manage.py seed_demo` creates 2 organizers (in the `organizers` group), 10 attendees and 8 events: a draft, a
cancelled event, a full one with a waitlist, two with one seat left, one with plenty of seats, an empty one and a past
one, with held, confirmed, cancelled and expired reservations. It is safe to run again: whatever exists is left alone.

`make up` runs it for you on every start. To run it by hand:

```bash
docker compose run --rm web python manage.py seed_demo
```

All demo accounts have the password `demo-pass-123` and are for local development only:

| Username                    | Email                       | Role      |
|-----------------------------|-----------------------------|-----------|
| `organizer1`, `organizer2`  | `<username>@example.com`    | organizer |
| `attendee1` to `attendee10` | `<username>@example.com`    | attendee  |

The command refuses to run with `DEBUG` off, because of that shared password; `--force` overrides it.

The demo holds last 24 hours, not `SEAT_HOLD_MINUTES`, so they are still on screen when you look.
