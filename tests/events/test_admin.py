import logging
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import pytest
from django.conf import settings
from django.contrib.admin import ChoicesFieldListFilter, DateFieldListFilter, FieldListFilter
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.admin.views.main import ChangeList
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.core.mail import EmailMessage
from django.db import OperationalError, connection
from django.http import HttpRequest
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.html import escape
from pytest_django import DjangoCaptureOnCommitCallbacks
from pytest_django.asserts import (
    assertContains,
    assertNotContains,
    assertRedirects,
    assertTemplateNotUsed,
    assertTemplateUsed,
)
from pytest_django.fixtures import Settings

from accounts.models import User
from events.admin import CANCEL_CONFIRMATION_TEMPLATE, CANCEL_HISTORY_MESSAGE, EventAdmin, EventFilter
from events.models import Event, Reservation, WaitlistEntry
from events.services import cancel_event, publish_event
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

Status = Reservation.Status
DRAFT = Event.Status.DRAFT
PUBLISHED = Event.Status.PUBLISHED
CANCELLED = Event.Status.CANCELLED

EVENT_CHANGELIST = 'admin:events_event_changelist'
RESERVATION_CHANGELIST = 'admin:events_reservation_changelist'
WAITLIST_CHANGELIST = 'admin:events_waitlistentry_changelist'

MAKERS = {'reservation': 'make_reservation', 'waitlistentry': 'make_waitlist_entry'}

# For tests that post the change form, which sends local times: a time of year when no time zone changes its clocks,
# so the posted time is never ambiguous, whatever TIME_ZONE is.
FIXED_START = datetime(2030, 6, 15, 12, tzinfo=UTC)


def event_change_url(event: Event) -> str:
    return reverse('admin:events_event_change', args=[event.pk])


def split_datetime(value: datetime) -> tuple[str, str]:
    local = timezone.localtime(value)
    return local.date().isoformat(), local.time().isoformat(timespec='seconds')


def change_form_data(client: Client, event: Event, **overrides: Any) -> dict[str, Any]:
    """POST data for the event change form, as a browser sends it after loading the page."""
    [inline] = client.get(event_change_url(event)).context['inline_admin_formsets']
    formset = inline.formset
    starts_date, starts_time = split_datetime(event.starts_at)
    ends_date, ends_time = split_datetime(event.ends_at)
    data: dict[str, Any] = {
        'organizer': event.organizer_id,
        'title': event.title,
        'description': event.description,
        'venue': event.venue,
        'starts_at_0': starts_date,
        'starts_at_1': starts_time,
        'ends_at_0': ends_date,
        'ends_at_1': ends_time,
        'capacity': event.capacity,
        'status': event.status,
    }
    management = formset.management_form
    data |= {management.add_prefix(name): value for name, value in management.initial.items()}
    for form in formset.initial_forms:
        data |= {form.add_prefix('id'): form.instance.pk, form.add_prefix('event'): event.pk}
    return data | overrides


def field_filters(cl: ChangeList) -> dict[str, FieldListFilter]:
    return {spec.field_path: spec for spec in cl.filter_specs if isinstance(spec, FieldListFilter)}


def filter_types(cl: ChangeList) -> dict[str, type[FieldListFilter]]:
    # The filters the admin declares. Asserting on results alone isn't enough: the changelist also accepts
    # status__exact or event__id__exact in the URL when no filter is declared.
    return {path: type(spec) for path, spec in field_filters(cl).items()}


def event_filter_choices(cl: ChangeList) -> set[str]:
    spec = field_filters(cl)['event']
    return {str(choice['display']) for choice in spec.choices(cl)} - {'All'}


def test_event_changelist_shows_status_start_time_and_seats_left(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(capacity=5, status=Event.Status.PUBLISHED)
    for s in Status:
        make_reservation(event=event, status=s)

    response = admin_client.get(reverse(EVENT_CHANGELIST))

    starts_at = formats.localize(timezone.localtime(event.starts_at))
    assertContains(response, '<td class="field-status">Published</td>', html=True)
    assertContains(response, f'<td class="field-starts_at nowrap">{starts_at}</td>', html=True)
    # Held and confirmed reservations take a seat; cancelled and expired ones don't.
    assertContains(response, '<td class="field-seats_left">3</td>', html=True)


def test_event_changelist_sorts_by_seats_left(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    for active in [0, 2, 1]:
        event = make_event(capacity=5)
        for _ in range(active):
            make_reservation(event=event)

    column = EventAdmin.list_display.index('seats_left') + 1
    response = admin_client.get(reverse(EVENT_CHANGELIST), {'o': column})

    assert [e.seats_left for e in response.context['cl'].result_list] == [3, 4, 5]


def test_event_changelist_filters_by_status_and_start_date(admin_client: Client) -> None:
    response = admin_client.get(reverse(EVENT_CHANGELIST))

    assert filter_types(response.context['cl']) == {
        'status': ChoicesFieldListFilter,
        'starts_at': DateFieldListFilter,
    }


@pytest.mark.parametrize(('term', 'title'), [('jazz', 'Jazz Night'), ('big', 'Rock Night')], ids=['title', 'venue'])
def test_event_search_matches_title_and_venue(
    admin_client: Client,
    make_event: MakeEvent,
    term: str,
    title: str,
) -> None:
    make_event(title='Jazz Night', venue='Jazz Club')
    make_event(title='Rock Night', venue='Big Stage')

    response = admin_client.get(reverse(EVENT_CHANGELIST), {'q': term})

    assert [e.title for e in response.context['cl'].result_list] == [title]


def test_event_add_page_renders(admin_client: Client) -> None:
    response = admin_client.get(reverse('admin:events_event_add'))

    assert response.status_code == 200


def test_event_change_page_shows_latest_reservations_view_only(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr('events.admin.INLINE_RESERVATIONS', 2)
    event = make_event()
    _, middle, newest = [make_reservation(event=event) for _ in range(3)]

    response = admin_client.get(event_change_url(event))

    [inline] = response.context['inline_admin_formsets']
    assert [form.original for form in inline] == [newest, middle]
    assert not (inline.has_add_permission or inline.has_change_permission or inline.has_delete_permission)
    assertContains(response, reverse('admin:events_reservation_change', args=[newest.pk]))


def test_event_change_page_links_to_all_its_reservations(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event()
    make_reservation(event=event)
    make_reservation(event=event, status=Status.CANCELLED)

    response = admin_client.get(event_change_url(event))

    url = f'{reverse(RESERVATION_CHANGELIST)}?event__id__exact={event.pk}'
    assertContains(response, f'<a href="{url}">View all reservations (2)</a>', html=True)


@pytest.mark.parametrize(
    ('reservation_permissions', 'shown'),
    [([], False), (['view_reservation'], True), (['change_reservation'], True)],
    ids=['none', 'view', 'change-only'],
)
def test_event_change_page_shows_reservations_link_only_to_staff_who_can_view_reservations(
    client: Client,
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    reservation_permissions: list[str],
    shown: bool,
) -> None:
    staff = make_user()
    staff.is_staff = True
    staff.save()
    codenames = ['view_event', 'change_event', *reservation_permissions]
    staff.user_permissions.set(Permission.objects.filter(content_type__app_label='events', codename__in=codenames))
    client.force_login(staff)
    event = make_event()
    make_reservation(event=event)

    response = client.get(event_change_url(event))

    assert response.status_code == 200
    assert ('View all reservations (1)' in response.content.decode()) == shown


def test_event_change_page_query_count_does_not_grow_with_reservations(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    def queries_for_change_page(reservations: int) -> int:
        event = make_event()
        for _ in range(reservations):
            make_reservation(event=event)
        with CaptureQueriesContext(connection) as ctx:
            admin_client.get(event_change_url(event))
        return len(ctx.captured_queries)

    queries_for_change_page(0)  # warms process-wide caches, such as the Event ContentType the page looks up
    assert queries_for_change_page(1) == queries_for_change_page(3)


def test_saving_event_with_reservations_leaves_them_untouched(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(title='Old Title', starts_at=FIXED_START)
    held = make_reservation(event=event, status=Status.HELD)
    confirmed = make_reservation(event=event, status=Status.CONFIRMED)

    response = admin_client.post(event_change_url(event), change_form_data(admin_client, event, title='New Title'))

    assert response.status_code == 302
    event.refresh_from_db()
    assert event.title == 'New Title'
    assert set(event.reservations.values_list('pk', 'status')) == {
        (held.pk, Status.HELD),
        (confirmed.pk, Status.CONFIRMED),
    }


def test_event_with_more_reservations_than_fit_in_one_post_can_be_saved(
    admin_client: Client,
    django_user_model: type[User],
    make_event: MakeEvent,
) -> None:
    limit = settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
    assert limit is not None
    rows = limit // 2 + 1  # at 2 posted fields per row, enough to go over the limit without the cap
    event = make_event(starts_at=FIXED_START)
    users = django_user_model.objects.bulk_create(
        django_user_model(username=f'bulk{i}', email=f'bulk{i}@example.com') for i in range(rows)
    )
    Reservation.objects.bulk_create(Reservation(event=event, user=u, status=Status.EXPIRED) for u in users)

    data = change_form_data(admin_client, event, status=Event.Status.PUBLISHED)
    response = admin_client.post(event_change_url(event), data)

    assert response.status_code == 302
    event.refresh_from_db()
    assert event.status == Event.Status.PUBLISHED


def test_raising_an_events_capacity_in_the_admin_gives_the_new_seat_to_the_waitlist(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    event = make_event(capacity=1, starts_at=FIXED_START, status=PUBLISHED)
    make_reservation(event=event, status=Status.CONFIRMED)
    first = make_waitlist_entry(event=event)
    second = make_waitlist_entry(event=event)
    data = change_form_data(admin_client, event, capacity=2)

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(event_change_url(event), data)

    assert response.status_code == 302
    event.refresh_from_db()
    assert event.capacity == 2
    [hold] = event.reservations.filter(status=Status.HELD)
    assert hold.user == first.user
    assert list(WaitlistEntry.objects.all()) == [second]
    [message] = mailoutbox
    assert message.to == [first.user.email]


@pytest.mark.parametrize('capacity', [3, 2], ids=['unchanged', 'lowered'])
def test_a_change_in_the_admin_that_does_not_raise_the_capacity_leaves_the_waitlist_alone(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
    capacity: int,
) -> None:
    # A free seat and a waitlist at once don't come from bookings, but from the admin, say.
    event = make_event(capacity=3, starts_at=FIXED_START, status=PUBLISHED)
    seat = make_reservation(event=event, status=Status.CONFIRMED)
    entry = make_waitlist_entry(event=event)
    data = change_form_data(admin_client, event, title='New Title', capacity=capacity)

    with django_capture_on_commit_callbacks() as callbacks:
        response = admin_client.post(event_change_url(event), data)

    assert response.status_code == 302
    event.refresh_from_db()
    assert (event.title, event.capacity) == ('New Title', capacity)
    assert list(Reservation.objects.all()) == [seat]
    assert list(WaitlistEntry.objects.all()) == [entry]
    assert callbacks == []


@pytest.mark.usefixtures('memory_cache')
def test_a_change_in_the_admin_shows_up_on_the_event_page_immediately(
    admin_client: Client,
    make_event: MakeEvent,
) -> None:
    event = make_event(venue='The Blue Room', starts_at=FIXED_START, status=PUBLISHED)
    page_url = reverse('events:event_detail', args=[event.slug])
    visitor = Client()
    # Reading the page caches the event's details.
    assertContains(visitor.get(page_url), 'The Blue Room')
    data = change_form_data(admin_client, event, venue='The Red Room')

    response = admin_client.post(event_change_url(event), data)

    assert response.status_code == 302
    after = visitor.get(page_url)
    assertContains(after, 'The Red Room')
    assertNotContains(after, 'The Blue Room')


def test_reservation_changelist_filters_by_status_and_event(
    admin_client: Client,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(title='Jazz Night')
    match = make_reservation(event=event, status=Status.CONFIRMED)
    make_reservation(event=event, status=Status.HELD)
    make_reservation(event=make_event(title='Rock Night'), status=Status.CONFIRMED)
    make_event(title='No Reservations')

    response = admin_client.get(
        reverse(RESERVATION_CHANGELIST),
        {'status__exact': Status.CONFIRMED, 'event__id__exact': str(event.pk)},
    )

    cl = response.context['cl']
    assert list(cl.result_list) == [match]
    assert filter_types(cl) == {'status': ChoicesFieldListFilter, 'event': EventFilter}
    assert event_filter_choices(cl) == {'Jazz Night', 'Rock Night'}


def test_waitlist_changelist_filters_by_event(
    admin_client: Client,
    make_event: MakeEvent,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    event = make_event(title='Jazz Night')
    match = make_waitlist_entry(event=event)
    make_waitlist_entry(event=make_event(title='Rock Night'))
    make_event(title='No Waitlist')

    response = admin_client.get(reverse(WAITLIST_CHANGELIST), {'event__id__exact': event.pk})

    cl = response.context['cl']
    assert list(cl.result_list) == [match]
    assert filter_types(cl) == {'event': EventFilter}
    assert event_filter_choices(cl) == {'Jazz Night', 'Rock Night'}


@pytest.mark.parametrize('model', MAKERS)
def test_event_filter_applies_to_an_event_without_rows(
    request: pytest.FixtureRequest,
    admin_client: Client,
    make_event: MakeEvent,
    model: str,
) -> None:
    # As linked from a new event's page, while only one other event has rows.
    request.getfixturevalue(MAKERS[model])(event=make_event())

    response = admin_client.get(reverse(f'admin:events_{model}_changelist'), {'event__id__exact': make_event().pk})

    assert list(response.context['cl'].result_list) == []


@pytest.mark.parametrize('term', ['casey', 'CASEY@example.com', 'jazz'], ids=['username', 'email', 'event-title'])
@pytest.mark.parametrize('model', MAKERS)
def test_reservation_and_waitlist_search_by_user_and_event(
    request: pytest.FixtureRequest,
    admin_client: Client,
    make_user: MakeUser,
    make_event: MakeEvent,
    model: str,
    term: str,
) -> None:
    make = request.getfixturevalue(MAKERS[model])
    match = make(user=make_user(username='casey'), event=make_event(title='Jazz Night'))
    make()

    response = admin_client.get(reverse(f'admin:events_{model}_changelist'), {'q': term})

    assert list(response.context['cl'].result_list) == [match]


# Cancel selected events

CANCEL_ACTION = 'cancel_events'
CANCELLED_MESSAGE = 'Everyone who had a reservation or a waitlist spot gets an email.'
SKIPPED_MESSAGE = "only published events that haven't ended can be cancelled."
FAILED_MESSAGE = (
    "Couldn't cancel 1 event because of an error, which has been logged. Try again: events that are already "
    'cancelled are skipped.'
)


def cancel_action_data(*events: Event, **extra: Any) -> dict[str, Any]:
    """POST data for the changelist's Go button, with the cancel action chosen and the events ticked."""
    return {'action': CANCEL_ACTION, 'index': 0, ACTION_CHECKBOX_NAME: [event.pk for event in events]} | extra


def confirm_cancel_data(*events: Event) -> dict[str, Any]:
    """POST data for the confirmation page's Yes button, for the events.

    test_cancel_confirmation_page_posts_only_the_events_it_lists_for_cancelling() checks that the page sends the same.
    """
    return {'action': CANCEL_ACTION, 'post': 'yes', ACTION_CHECKBOX_NAME: [event.pk for event in events]}


class HiddenInputs(HTMLParser):
    """Collect the name and value of each hidden input, by form."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[list[tuple[str, str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == 'form':
            self.forms.append([])
        elif tag == 'input' and attributes.get('type') == 'hidden' and self.forms:
            self.forms[-1].append((attributes.get('name') or '', attributes.get('value') or ''))


def confirmation_form_data(content: bytes) -> dict[str, list[str]]:
    """What the confirmation page's form posts, the CSRF token included."""
    parser = HiddenInputs()
    parser.feed(content.decode())
    # Not the admin header's logout form.
    [fields] = [form for form in parser.forms if ('post', 'yes') in form]
    data: dict[str, list[str]] = {}
    for name, value in fields:
        data.setdefault(name, []).append(value)
    return data


def flashed(request: HttpRequest) -> list[tuple[str, str]]:
    return [(message.level_tag, str(message)) for message in get_messages(request)]


def stored_statuses(*objects: Event | Reservation) -> list[str]:
    for obj in objects:
        obj.refresh_from_db()
    return [obj.status for obj in objects]


def test_cancel_action_asks_to_confirm_first(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    jazz, rock, draft = make_event(status=PUBLISHED), make_event(status=PUBLISHED), make_event()
    reservation = make_reservation(event=jazz)
    make_waitlist_entry(event=rock)

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(jazz, rock, draft))

    assertTemplateUsed(response, CANCEL_CONFIRMATION_TEMPLATE)
    assert set(response.context['cancellable']) == {jazz, rock}
    assert response.context['skipped'] == [draft]
    assertContains(response, '2 emails in all')
    # Nothing has changed yet.
    assert stored_statuses(jazz, rock, draft) == [PUBLISHED, PUBLISHED, DRAFT]
    assert stored_statuses(reservation) == [Status.HELD]
    assert WaitlistEntry.objects.filter(event=rock).exists()
    assert mailoutbox == []


def test_cancel_confirmation_page_posts_only_the_events_it_lists_for_cancelling(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
) -> None:
    published, draft = make_event(status=PUBLISHED), make_event()
    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(published, draft))
    data = confirmation_form_data(response.content)

    assert data.pop('csrfmiddlewaretoken')
    assert data == {'action': [CANCEL_ACTION], 'post': ['yes'], ACTION_CHECKBOX_NAME: [str(published.pk)]}

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), data)

    assertRedirects(response, reverse(EVENT_CHANGELIST), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('success', f'Cancelled 1 event. {CANCELLED_MESSAGE}')]
    assert stored_statuses(published, draft) == [CANCELLED, DRAFT]


def test_cancel_confirmation_leaves_a_skipped_event_alone_when_it_is_published_in_the_meantime(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    published, draft = make_event(status=PUBLISHED), make_event()
    reservation = make_reservation(event=published)
    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(published, draft))
    assert response.context['skipped'] == [draft]
    # Its organizer publishes it, and someone books, before the admin clicks Yes.
    publish_event(draft)
    booking = make_reservation(event=draft)

    with django_capture_on_commit_callbacks(execute=True):
        admin_client.post(reverse(EVENT_CHANGELIST), confirmation_form_data(response.content))

    assert stored_statuses(published, draft) == [CANCELLED, PUBLISHED]
    assert stored_statuses(booking) == [Status.HELD]
    assert [message.to for message in mailoutbox] == [[reservation.user.email]]


def test_cancel_confirmation_with_as_many_events_as_one_post_can_hold_can_be_sent(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    settings: Settings,
    make_event: MakeEvent,
) -> None:
    settings.DATA_UPLOAD_MAX_NUMBER_FIELDS = 5  # the CSRF token, action and post, and 2 events
    events = [make_event(status=PUBLISHED) for _ in range(2)]
    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(*events))
    data = confirmation_form_data(response.content)
    assert sum(len(values) for values in data.values()) == 5

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), data)

    assertRedirects(response, reverse(EVENT_CHANGELIST), fetch_redirect_response=False)
    assert stored_statuses(*events) == [CANCELLED, CANCELLED]


def test_cancel_action_with_more_events_than_one_post_can_hold_asks_for_fewer(
    admin_client: Client,
    settings: Settings,
    make_event: MakeEvent,
) -> None:
    settings.DATA_UPLOAD_MAX_NUMBER_FIELDS = 5  # the CSRF token, action and post, and 2 events
    events = [make_event(status=PUBLISHED) for _ in range(3)]

    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(events[0], select_across=1))

    assertTemplateNotUsed(response, CANCEL_CONFIRMATION_TEMPLATE)
    assertRedirects(response, reverse(EVENT_CHANGELIST), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [
        ('error', "Can't cancel 3 events at once: the most is 2. Select fewer, for example by filtering the list."),
    ]
    assert stored_statuses(*events) == [PUBLISHED, PUBLISHED, PUBLISHED]


def test_cancel_confirmation_after_select_all_lists_every_event(
    admin_client: Client,
    make_event: MakeEvent,
) -> None:
    # Ticking one row, then "Select all", as the changelist offers once every row on the page is ticked.
    events = [make_event(status=PUBLISHED) for _ in range(3)]

    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(events[0], select_across=1))

    assert set(response.context['cancellable']) == set(events)
    data = confirmation_form_data(response.content)
    assert sorted(data[ACTION_CHECKBOX_NAME]) == sorted(str(event.pk) for event in events)


def test_cancel_confirmation_says_when_nobody_gets_an_email(admin_client: Client, make_event: MakeEvent) -> None:
    event = make_event(status=PUBLISHED)

    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(event))

    assertContains(response, 'Nobody has a reservation or a waitlist spot yet, so no emails go out.')


def test_cancel_action_with_nothing_to_cancel_warns_without_asking(
    admin_client: Client,
    make_event: MakeEvent,
) -> None:
    draft, cancelled = make_event(), make_event(status=CANCELLED)

    response = admin_client.post(reverse(EVENT_CHANGELIST), cancel_action_data(draft, cancelled))

    assertTemplateNotUsed(response, CANCEL_CONFIRMATION_TEMPLATE)
    assertRedirects(response, reverse(EVENT_CHANGELIST), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('warning', f'Skipped 2 events: {SKIPPED_MESSAGE}')]


def test_cancel_action_cancels_the_selected_events_and_their_reservations(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    jazz, rock, unselected = (make_event(status=PUBLISHED) for _ in range(3))
    held = make_reservation(event=jazz)
    confirmed = make_reservation(event=rock, status=Status.CONFIRMED)
    expired = make_reservation(event=jazz, status=Status.EXPIRED)
    untouched = make_reservation(event=unselected, status=Status.CONFIRMED)
    make_waitlist_entry(event=jazz)
    waiting = make_waitlist_entry(event=unselected)

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(jazz, rock))

    assertRedirects(response, reverse(EVENT_CHANGELIST), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [('success', f'Cancelled 2 events. {CANCELLED_MESSAGE}')]
    assert stored_statuses(jazz, rock, unselected) == [CANCELLED, CANCELLED, PUBLISHED]
    assert stored_statuses(held, confirmed, expired, untouched) == [
        Status.CANCELLED,
        Status.CANCELLED,
        Status.EXPIRED,
        Status.CONFIRMED,
    ]
    assert list(WaitlistEntry.objects.all()) == [waiting]


def test_cancel_action_emails_each_affected_attendee_once(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    jazz = make_event(title='Jazz Night', status=PUBLISHED)
    rock = make_event(title='Rock Night', status=PUBLISHED)
    unselected = make_event(title='Folk Night', status=PUBLISHED)
    held, confirmed, waitlisted, both = make_user(), make_user(), make_user(), make_user()
    make_reservation(event=jazz, user=held)
    make_reservation(event=rock, user=confirmed, status=Status.CONFIRMED)
    make_waitlist_entry(event=rock, user=waitlisted)
    make_reservation(event=jazz, user=both, status=Status.CONFIRMED)
    make_waitlist_entry(event=jazz, user=both)
    # Nobody else gets one: not inactive reservations, nor the unselected event's attendees.
    make_reservation(event=jazz, status=Status.CANCELLED)
    make_reservation(event=unselected)
    make_waitlist_entry(event=unselected)

    with django_capture_on_commit_callbacks(execute=True):
        admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(jazz, rock))

    # One message per person and event, so attendees never see each other's addresses.
    assert sorted((message.subject, message.to) for message in mailoutbox) == sorted(
        [
            ('Cancelled: Jazz Night', [held.email]),
            ('Cancelled: Jazz Night', [both.email]),
            ('Cancelled: Rock Night', [confirmed.email]),
            ('Cancelled: Rock Night', [waitlisted.email]),
        ]
    )


def test_cancel_action_emails_an_attendee_of_two_selected_events_about_each(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_user: MakeUser,
    make_event: MakeEvent,
    make_reservation: MakeReservation,
    make_waitlist_entry: MakeWaitlistEntry,
) -> None:
    casey = make_user(username='casey')
    jazz = make_event(title='Jazz Night', status=PUBLISHED)
    rock = make_event(title='Rock Night', status=PUBLISHED)
    make_reservation(event=jazz, user=casey)
    make_waitlist_entry(event=rock, user=casey)

    with django_capture_on_commit_callbacks(execute=True):
        admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(jazz, rock))

    assert sorted((message.subject, message.to) for message in mailoutbox) == [
        ('Cancelled: Jazz Night', ['casey@example.com']),
        ('Cancelled: Rock Night', ['casey@example.com']),
    ]


def test_cancel_action_skips_drafts_cancelled_and_ended_events(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    now = timezone.now()
    published = make_event(status=PUBLISHED)
    draft = make_event()
    cancelled = make_event(status=CANCELLED)
    ended = make_event(starts_at=now - timedelta(hours=3), ends_at=now - timedelta(hours=1), status=PUBLISHED)
    # The admin can add reservations to a draft. An ended event's confirmed reservations record who came.
    kept = [make_reservation(event=event, status=Status.CONFIRMED) for event in (draft, ended)]

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(published, draft, cancelled, ended))

    assert flashed(response.wsgi_request) == [
        ('success', f'Cancelled 1 event. {CANCELLED_MESSAGE}'),
        ('warning', f'Skipped 3 events: {SKIPPED_MESSAGE}'),
    ]
    assert stored_statuses(published, draft, cancelled, ended) == [CANCELLED, DRAFT, CANCELLED, PUBLISHED]
    assert stored_statuses(*kept) == [Status.CONFIRMED, Status.CONFIRMED]
    assert mailoutbox == []


def test_cancel_action_skips_an_event_deleted_since_it_was_selected(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    make_event: MakeEvent,
) -> None:
    gone, event = make_event(status=PUBLISHED), make_event(status=PUBLISHED)

    def cancel_unless_gone(selected: Event) -> bool:
        if selected.pk == gone.pk:
            # What cancel_event() raises once the row is gone, such as after another admin deleted it.
            raise Event.DoesNotExist
        return cancel_event(selected)

    monkeypatch.setattr('events.admin.cancel_event', cancel_unless_gone)

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(gone, event))

    assert response.status_code == 302
    assert flashed(response.wsgi_request) == [('success', f'Cancelled 1 event. {CANCELLED_MESSAGE}')]
    assert stored_statuses(event) == [CANCELLED]


def test_cancel_action_reports_an_event_it_could_not_cancel_and_cancels_the_others(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_event: MakeEvent,
) -> None:
    first, broken, last = (make_event(status=PUBLISHED) for _ in range(3))

    def cancel_or_fail(selected: Event) -> bool:
        if selected.pk == broken.pk:
            raise OperationalError('canceling statement due to lock timeout')
        return cancel_event(selected)

    monkeypatch.setattr('events.admin.cancel_event', cancel_or_fail)

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(first, broken, last))

    # Not a 500 page, which wouldn't say that the others are cancelled.
    assertRedirects(response, reverse(EVENT_CHANGELIST), fetch_redirect_response=False)
    assert flashed(response.wsgi_request) == [
        ('success', f'Cancelled 2 events. {CANCELLED_MESSAGE}'),
        ('error', FAILED_MESSAGE),
    ]
    assert stored_statuses(first, broken, last) == [CANCELLED, PUBLISHED, CANCELLED]
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    # Not a django logger, which drops errors with DEBUG off and no LOGGING setting.
    assert record.name == 'events.admin'
    # The pk says what to try again.
    assert record.getMessage() == f'Could not cancel event {broken.pk}.'
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], OperationalError)


def test_cancel_action_records_each_cancel_in_the_events_history(
    admin_client: Client,
    admin_user: User,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_event: MakeEvent,
) -> None:
    jazz, rock, draft = make_event(status=PUBLISHED), make_event(status=PUBLISHED), make_event()

    with django_capture_on_commit_callbacks(execute=True):
        admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(jazz, rock, draft))

    entries = LogEntry.objects.filter(content_type=ContentType.objects.get_for_model(Event))
    # None for the skipped draft.
    assert sorted(entries.values_list('object_id', 'user', 'action_flag', 'change_message')) == sorted(
        (str(event.pk), admin_user.pk, CHANGE, CANCEL_HISTORY_MESSAGE) for event in (jazz, rock)
    )
    response = admin_client.get(reverse('admin:events_event_history', args=[jazz.pk]))
    assertContains(response, escape(CANCEL_HISTORY_MESSAGE))


def test_cancel_is_rolled_back_when_its_history_entry_cannot_be_saved(
    admin_client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
    mailoutbox: list[EmailMessage],
    make_event: MakeEvent,
    make_reservation: MakeReservation,
) -> None:
    event = make_event(status=PUBLISHED)
    reservation = make_reservation(event=event)

    def fail(*args: Any) -> None:
        raise OperationalError('database went away')

    monkeypatch.setattr(EventAdmin, 'log_change', fail)

    with django_capture_on_commit_callbacks(execute=True):
        response = admin_client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(event))

    # So no event is cancelled without a record of who did it.
    assert flashed(response.wsgi_request) == [('error', FAILED_MESSAGE)]
    assert stored_statuses(event) == [PUBLISHED]
    assert stored_statuses(reservation) == [Status.HELD]
    assert mailoutbox == []


@pytest.mark.parametrize(
    ('codenames', 'allowed'),
    [(['view_event'], False), (['view_event', 'change_event'], True)],
    ids=['view-only', 'change'],
)
def test_cancel_action_needs_permission_to_change_events(
    client: Client,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    make_user: MakeUser,
    make_event: MakeEvent,
    codenames: list[str],
    allowed: bool,
) -> None:
    staff = make_user()
    staff.is_staff = True
    staff.save()
    staff.user_permissions.set(Permission.objects.filter(content_type__app_label='events', codename__in=codenames))
    client.force_login(staff)
    event = make_event(status=PUBLISHED)

    offered = f'value="{CANCEL_ACTION}"' in client.get(reverse(EVENT_CHANGELIST)).content.decode()
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse(EVENT_CHANGELIST), confirm_cancel_data(event))

    assert offered == allowed
    assert stored_statuses(event) == [CANCELLED if allowed else PUBLISHED]
