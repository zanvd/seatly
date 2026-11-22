from collections.abc import Collection
from typing import Any, Final, Self, TypedDict, cast

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db import IntegrityError, models, transaction
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone
from django.utils.text import slugify
from django_stubs_ext import WithAnnotations
from psycopg.errors import UniqueViolation

from .reservation import Reservation, ReservationStatus

RESERVED_SLUGS: Final = frozenset({'new'})

SLUG_MAX_LENGTH: Final = 160
SLUG_BASE_MAX_LENGTH: Final = 150  # leaves room for a '-<counter>' suffix
SLUG_CONSTRAINT: Final = 'event_slug_unique'
SLUG_SAVE_ATTEMPTS: Final = 5

SEARCH_CONFIG: Final = 'english'
# Also the expression behind the GIN index: the index is only used when a query's vector is written the same way.
SEARCH_VECTOR: Final = SearchVector('title', weight='A', config=SEARCH_CONFIG) + SearchVector(
    'description',
    weight='B',
    config=SEARCH_CONFIG,
)


class SeatsLeft(TypedDict):
    seats_left: int


class AttendanceCounts(TypedDict):
    confirmed_count: int
    held_count: int
    waitlisted_count: int


def violates(exc: IntegrityError, constraint_name: str) -> bool:
    """Whether the error is a violation of the unique constraint of that name."""
    cause = exc.__cause__
    return isinstance(cause, UniqueViolation) and cause.diag.constraint_name == constraint_name


# Generic so that with_seats_left() and with_attendance_counts() can return the same queryset class with annotated rows.
class EventQuerySet[M: Event = Event](models.QuerySet[M]):
    def search(self, text: str) -> Self:
        """Events matching the text in their title or description, best match first (a title match counts more).
        Ties stay in the queryset's own order, then by pk so pages are stable.
        Call it after upcoming() and other ordering: a later order_by() replaces the rank order."""
        query = SearchQuery(text, config=SEARCH_CONFIG, search_type='websearch')
        return (
            # Matching with @@ (the vector lookup) is what lets Postgres use the GIN index; the rank only orders.
            self.alias(search_vector=SEARCH_VECTOR, search_rank=SearchRank(SEARCH_VECTOR, query))
            .filter(search_vector=query)
            .order_by('-search_rank', *self.query.order_by, 'pk')
        )

    def published(self) -> Self:
        return self.filter(status=Event.Status.PUBLISHED)

    def upcoming(self) -> Self:
        return self.filter(starts_at__gt=timezone.now()).order_by('starts_at', 'pk')

    def with_seats_left(self) -> EventQuerySet[WithAnnotations[Event, SeatsLeft]]:
        """Annotate seats_left: capacity minus held and confirmed reservations, but never below 0.

        A hold past its expires_at still takes a seat until the expiry job marks it expired.
        """
        # A correlated subquery rather than Count() over a join: it adds no GROUP BY to this query,
        # so it doesn't inflate or clash with other annotations.
        active = (
            Reservation.objects.active()
            .filter(event=OuterRef('pk'))
            .order_by()
            .values('event')
            .annotate(n=Count('pk'))
            .values('n')
        )
        # Coalesce is needed: Postgres' GREATEST ignores NULLs, so an event with no reservations
        # would get 0 instead of its capacity.
        annotated = self.annotate(seats_left=Greatest(F('capacity') - Coalesce(Subquery(active), 0), 0))
        return cast('EventQuerySet[WithAnnotations[Event, SeatsLeft]]', annotated)

    def with_attendance_counts(self) -> EventQuerySet[WithAnnotations[Event, AttendanceCounts]]:
        """Annotate confirmed_count, held_count and waitlisted_count, all in the one query.

        It joins both relations, so each reservation is repeated for every waitlist entry of its event, and the other
        way round. distinct=True counts each reservation and each entry once. An event with none of either gets 0.

        This groups the query by event, which with_seats_left() avoids, so the two don't belong in one query.
        """
        return self.annotate(
            confirmed_count=Count(
                'reservations',
                filter=Q(reservations__status=ReservationStatus.CONFIRMED),
                distinct=True,
            ),
            held_count=Count(
                'reservations',
                filter=Q(reservations__status=ReservationStatus.HELD),
                distinct=True,
            ),
            waitlisted_count=Count('waitlist_entries', distinct=True),
        )


class Event(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        PUBLISHED = 'published', 'Published'
        CANCELLED = 'cancelled', 'Cancelled'

    organizer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.RESTRICT, related_name='organized_events')
    title = models.CharField(max_length=150)
    slug = models.SlugField(max_length=SLUG_MAX_LENGTH, blank=True, editable=False, db_index=False)
    description = models.TextField(blank=True)
    venue = models.CharField(max_length=200)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    capacity = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=Status, default=Status.DRAFT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = EventQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['slug'], name=SLUG_CONSTRAINT),
            models.CheckConstraint(
                # save() never produces these, but an explicit slug, update() or bulk_create() can.
                condition=~Q(slug__in=['', *sorted(RESERVED_SLUGS)]),
                name='event_slug_valid',
                violation_error_message='The slug must not be empty or reserved.',
            ),
            models.CheckConstraint(
                condition=Q(ends_at__gt=F('starts_at')),
                name='event_ends_after_starts',
                violation_error_message='The event must end after it starts.',
            ),
            models.CheckConstraint(
                condition=Q(capacity__gte=1),
                name='event_capacity_at_least_one',
                violation_error_message='Capacity must be at least 1.',
            ),
        ]
        indexes = [
            models.Index(fields=['status', 'starts_at'], name='event_status_starts_at_idx'),
            GinIndex(SEARCH_VECTOR, name='event_search_vector_idx'),
        ]

    def __str__(self) -> str:
        return self.title

    def save(self, **kwargs: Any) -> None:
        if self.slug:
            super().save(**kwargs)
            return
        for attempt in range(SLUG_SAVE_ATTEMPTS):
            self.slug = self._free_slug()
            try:
                with transaction.atomic():
                    super().save(**kwargs)
            except IntegrityError as exc:
                self.slug = ''
                if attempt == SLUG_SAVE_ATTEMPTS - 1 or not violates(exc, SLUG_CONSTRAINT):
                    raise
            else:
                return

    def validate_constraints(self, exclude: Collection[str] | None = None) -> None:
        if not self.slug:
            exclude = {*(exclude or ()), 'slug'}
        super().validate_constraints(exclude=exclude)

    def _free_slug(self) -> str:
        base = slugify(self.title)[:SLUG_BASE_MAX_LENGTH].strip('-_') or 'event'
        slug, n = base, 1
        while slug in RESERVED_SLUGS or Event.objects.filter(slug=slug).exists():
            slug = f'{base}-{n}'
            n += 1
        return slug


# What an organizer's form can show and set. Cancelling is for cancel_event(), and a cancelled event stays cancelled.
EDITABLE_STATUSES: Final = (Event.Status.DRAFT, Event.Status.PUBLISHED)
