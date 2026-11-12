from datetime import UTC, datetime
from typing import Any

import pytest
from django.conf import settings
from django.contrib.admin import ChoicesFieldListFilter, DateFieldListFilter, FieldListFilter
from django.contrib.admin.views.main import ChangeList
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import formats, timezone
from pytest_django.asserts import assertContains

from accounts.models import User
from events.admin import EventAdmin, EventFilter
from events.models import Event, Reservation
from tests.factories import MakeEvent, MakeReservation, MakeUser, MakeWaitlistEntry

Status = Reservation.Status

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
