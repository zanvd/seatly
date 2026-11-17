from datetime import datetime
from typing import Final, Self

from django.conf import settings
from django.db import models
from django.db.models import Q


class ReservationStatus(models.TextChoices):
    HELD = 'held', 'Held'
    CONFIRMED = 'confirmed', 'Confirmed'
    CANCELLED = 'cancelled', 'Cancelled'
    EXPIRED = 'expired', 'Expired'


ACTIVE_STATUSES: Final = (ReservationStatus.HELD, ReservationStatus.CONFIRMED)
ACTIVE_UNIQUE_CONSTRAINT: Final = 'reservation_active_unique'


class ReservationQuerySet(models.QuerySet['Reservation']):
    def active(self) -> Self:
        return self.filter(status__in=ACTIVE_STATUSES)


class Reservation(models.Model):
    Status = ReservationStatus

    # String reference: event.py imports this module for with_seats_left()
    event = models.ForeignKey('events.Event', on_delete=models.RESTRICT, related_name='reservations')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.RESTRICT, related_name='reservations')
    status = models.CharField(max_length=20, choices=Status, default=Status.HELD)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    objects = ReservationQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['event', 'user'],
                condition=Q(status__in=ACTIVE_STATUSES),
                name=ACTIVE_UNIQUE_CONSTRAINT,
                violation_error_message='This user already has an active reservation for this event.',
            ),
            models.CheckConstraint(
                # Without an expiry, a hold would never be released by the expiry job.
                condition=~Q(status=ReservationStatus.HELD) | Q(expires_at__isnull=False),
                name='reservation_held_has_expiry',
                violation_error_message='A held reservation must have an expiry time.',
            ),
            models.CheckConstraint(
                condition=~Q(status=ReservationStatus.CONFIRMED) | Q(confirmed_at__isnull=False),
                name='reservation_confirmed_has_confirmed_at',
                violation_error_message='A confirmed reservation must have a confirmation time.',
            ),
        ]
        indexes = [
            # Used by the expiry job (status = held AND expires_at <= now, as in is_hold_expired()). Partial, so it
            # holds only the current holds, not every reservation ever made.
            models.Index(
                fields=['expires_at'],
                condition=Q(status=ReservationStatus.HELD),
                name='reservation_held_expires_idx',
            ),
        ]

    def __str__(self) -> str:
        return f'{self.user} - {self.event} ({self.get_status_display()})'

    def is_hold_expired(self, now: datetime) -> bool:
        """Whether this is a hold at or past its expires_at, which the expiry job hasn't marked expired yet.

        It still takes its seat until then, but it can no longer be confirmed or cancelled: confirm() and cancel()
        expire it instead.
        """
        expires_at = self.expires_at  # set for every hold, by a check constraint
        return self.status == ReservationStatus.HELD and expires_at is not None and expires_at <= now
