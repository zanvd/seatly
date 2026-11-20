from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from accounts.roles import ORGANIZERS_GROUP
from events.models import Event, Reservation, WaitlistEntry

# Published in the README: demo accounts are for local development only.
DEMO_PASSWORD: Final = 'demo-pass-123'

ORGANIZER_COUNT: Final = 2
ATTENDEE_COUNT: Final = 10

# Longer than SEAT_HOLD_MINUTES, so the demo's holds are still on screen after the expiry job's first runs.
DEMO_HOLD: Final = timedelta(hours=24)

Status = Reservation.Status


@dataclass(frozen=True)
class DemoEvent:
    title: str
    organizer: int  # 1-based, as in organizer1
    status: Event.Status
    capacity: int
    starts_in: timedelta
    venue: str
    description: str = ''
    # Attendee numbers (1-based, as in attendee1) per reservation status, and for the waitlist, in joining order.
    reservations: dict[str, list[int]] = field(default_factory=dict)
    waitlist: list[int] = field(default_factory=list)


DAY: Final = timedelta(days=1)

DEMO_EVENTS: Final = (
    DemoEvent(
        title='Spring Roadmap Workshop',
        organizer=1,
        status=Event.Status.DRAFT,
        capacity=30,
        starts_in=30 * DAY,
        venue='Studio 4, Old Mill',
        description='A draft: only its organizer sees it.',
    ),
    DemoEvent(
        title='Winter Hackathon',
        organizer=1,
        status=Event.Status.CANCELLED,
        capacity=40,
        starts_in=10 * DAY,
        venue='Innovation Hub',
        description='Cancelled by its organizer; the reservations are cancelled too.',
        reservations={Status.CANCELLED: [1, 2, 3]},
    ),
    DemoEvent(
        title='Intro to Rust Night',
        organizer=1,
        status=Event.Status.PUBLISHED,
        capacity=4,
        starts_in=5 * DAY,
        venue='Library Annex',
        description='Full, with a waitlist.',
        reservations={Status.CONFIRMED: [1, 2, 3], Status.HELD: [4]},
        waitlist=[5, 6],
    ),
    DemoEvent(
        title='Django Meetup',
        organizer=1,
        status=Event.Status.PUBLISHED,
        capacity=10,
        starts_in=7 * DAY,
        venue='Café Central',
        description='One seat left.',
        reservations={Status.CONFIRMED: [1, 2, 3, 4, 5, 6, 7], Status.HELD: [8, 9]},
    ),
    DemoEvent(
        title='Sunrise Photography Walk',
        organizer=2,
        status=Event.Status.PUBLISHED,
        capacity=6,
        starts_in=3 * DAY,
        venue='Riverside Park, north gate',
        description='One seat left.',
        reservations={Status.CONFIRMED: [2, 4, 6, 8, 10]},
    ),
    DemoEvent(
        title='Board Games Evening',
        organizer=2,
        status=Event.Status.PUBLISHED,
        capacity=20,
        starts_in=2 * DAY,
        venue='The Meeple Room',
        description='Plenty of seats, plus a cancelled and an expired reservation.',
        reservations={Status.CONFIRMED: [1, 3, 5], Status.CANCELLED: [7], Status.EXPIRED: [9]},
    ),
    DemoEvent(
        title='Sourdough Baking Class',
        organizer=2,
        status=Event.Status.PUBLISHED,
        capacity=12,
        starts_in=14 * DAY,
        venue='Community Kitchen',
        description='No reservations yet.',
    ),
    DemoEvent(
        title='Jazz in the Park',
        organizer=2,
        status=Event.Status.PUBLISHED,
        capacity=50,
        starts_in=-3 * DAY,
        venue='Bandstand Lawn',
        description='Already over.',
        reservations={Status.CONFIRMED: [3, 5, 9]},
    ),
)


class Command(BaseCommand):
    help = (
        'Create demo organizers, attendees and events covering every state the UI shows. '
        'Safe to run again: users and events that exist are left as they are, '
        'except that the organizers are put back in the organizers group.'
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            '--force',
            action='store_true',
            help='Run even with DEBUG off. The demo accounts share a published password: never on a real site.',
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.DEBUG and not options['force']:
            raise CommandError('Refusing to create accounts with a published password while DEBUG is off. Use --force.')
        self._seed()

    @transaction.atomic
    def _seed(self) -> None:
        # Not get(): the data migration's row is gone after a flush (as in transactional tests).
        group, _ = Group.objects.get_or_create(name=ORGANIZERS_GROUP)
        organizers = [self._user(f'organizer{n}') for n in range(1, ORGANIZER_COUNT + 1)]
        for organizer in organizers:
            organizer.groups.add(group)
        attendees = [self._user(f'attendee{n}') for n in range(1, ATTENDEE_COUNT + 1)]

        created = 0
        for demo in DEMO_EVENTS:
            if Event.objects.filter(title=demo.title).exists():
                continue
            self._event(demo, organizers[demo.organizer - 1], attendees)
            created += 1
        self.stdout.write(self.style.SUCCESS(f'Demo data ready: {created} new event(s), {len(DEMO_EVENTS)} in all.'))

    def _user(self, username: str) -> User:
        email = f'{username}@example.com'
        user = User.objects.filter(username=username).first()
        if user is not None:
            return user
        if User.objects.filter(email__iexact=email).exists():
            raise CommandError(f'Cannot create {username}: another user already has the email {email}.')
        return User.objects.create_user(username=username, email=email, password=DEMO_PASSWORD)

    def _event(self, demo: DemoEvent, organizer: User, attendees: list[User]) -> None:
        now = timezone.now()
        starts_at = now + demo.starts_in
        event = Event.objects.create(
            organizer=organizer,
            title=demo.title,
            description=demo.description,
            venue=demo.venue,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
            capacity=demo.capacity,
            status=demo.status,
        )
        for status, numbers in demo.reservations.items():
            for n in numbers:
                Reservation.objects.create(
                    event=event,
                    user=attendees[n - 1],
                    status=status,
                    expires_at=now + DEMO_HOLD if status == Status.HELD else None,
                    confirmed_at=now if status == Status.CONFIRMED else None,
                )
        for n in demo.waitlist:
            WaitlistEntry.objects.create(event=event, user=attendees[n - 1])
