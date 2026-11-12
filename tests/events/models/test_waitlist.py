from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.utils import timezone

from events.models import WaitlistEntry
from tests.factories import MakeEvent, MakeUser, MakeWaitlistEntry
from tests.helpers import violated_constraint


def test_user_cannot_join_waitlist_twice_for_one_event(
    make_waitlist_entry: MakeWaitlistEntry,
    make_user: MakeUser,
    make_event: MakeEvent,
) -> None:
    user, event = make_user(), make_event()
    make_waitlist_entry(event=event, user=user)
    with pytest.raises(IntegrityError) as exc_info:
        make_waitlist_entry(event=event, user=user)
    assert violated_constraint(exc_info) == 'waitlist_entry_unique'


def test_other_users_and_events_are_not_blocked(
    make_waitlist_entry: MakeWaitlistEntry,
    make_user: MakeUser,
    make_event: MakeEvent,
) -> None:
    user, event = make_user(), make_event()
    make_waitlist_entry(event=event, user=user)
    make_waitlist_entry(event=event, user=make_user())
    make_waitlist_entry(event=make_event(), user=user)
    assert WaitlistEntry.objects.count() == 3


def test_full_clean_rejects_duplicate_entry(
    make_waitlist_entry: MakeWaitlistEntry,
    make_user: MakeUser,
    make_event: MakeEvent,
) -> None:
    user, event = make_user(), make_event()
    make_waitlist_entry(event=event, user=user)
    with pytest.raises(ValidationError) as exc_info:
        WaitlistEntry(event=event, user=user).full_clean()
    assert exc_info.value.messages == ['This user is already on the waitlist for this event.']


def test_entries_are_ordered_by_created_at(make_waitlist_entry: MakeWaitlistEntry, make_event: MakeEvent) -> None:
    event = make_event()
    entries = [make_waitlist_entry(event=event) for _ in range(3)]
    now = timezone.now()
    # Each entry is older than the one before it. Updating in PK order keeps the rows stored in PK order,
    # so neither PK order nor storage order matches created_at order.
    for minutes_ago, e in enumerate(entries):
        WaitlistEntry.objects.filter(pk=e.pk).update(created_at=now - timedelta(minutes=minutes_ago))
    assert list(WaitlistEntry.objects.all()) == entries[::-1]


def test_created_at_ties_are_broken_by_pk(make_waitlist_entry: MakeWaitlistEntry, make_event: MakeEvent) -> None:
    event = make_event()
    entries = [make_waitlist_entry(event=event) for _ in range(3)]
    created_at = timezone.now()
    # Updating in reverse PK order also stores the rows in reverse PK order, so only the PK tie-breaker
    # can return them in PK order.
    for e in reversed(entries):
        WaitlistEntry.objects.filter(pk=e.pk).update(created_at=created_at)
    assert list(WaitlistEntry.objects.all()) == entries


@pytest.mark.parametrize('relation', ['event', 'user'])
def test_deleting_event_or_user_removes_their_entries(make_waitlist_entry: MakeWaitlistEntry, relation: str) -> None:
    entry = make_waitlist_entry()
    getattr(entry, relation).delete()
    assert not WaitlistEntry.objects.exists()
