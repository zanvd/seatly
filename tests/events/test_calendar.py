from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_django import Settings

from accounts.models import User
from events.calendar import escape_text, fold, reservation_ics, vtimezone
from events.models import Event, Reservation
from tests.factories import MakeEvent, MakeReservation, MakeUser

pytestmark = pytest.mark.django_db

CONFIRMED = Reservation.Status.CONFIRMED


@pytest.fixture
def attendee(make_user: MakeUser) -> User:
    return make_user()


@pytest.fixture
def reservation(attendee: User, make_event: MakeEvent, make_reservation: MakeReservation) -> Reservation:
    event = make_event(
        title='Jazz, Night; live',
        venue='The Blue Room',
        status=Event.Status.PUBLISHED,
        starts_at=datetime(2030, 7, 1, 18, 0, tzinfo=UTC),
        ends_at=datetime(2030, 7, 1, 20, 30, tzinfo=UTC),
    )
    return make_reservation(event=event, user=attendee, status=CONFIRMED)


def url(reservation: Reservation) -> str:
    return reverse('events:reservation_calendar', args=[reservation.pk])


def test_owner_downloads_ics(client: Client, attendee: User, reservation: Reservation, settings: Settings) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'
    client.force_login(attendee)
    response = client.get(url(reservation))
    assert response.status_code == 200
    assert response['Content-Type'].startswith('text/calendar')
    assert 'attachment' in response['Content-Disposition']
    assert response['Content-Disposition'].endswith(f'{reservation.event.slug}.ics"')
    body = response.content.decode()
    assert body.startswith('BEGIN:VCALENDAR\r\n')
    assert body.endswith('END:VCALENDAR\r\n')
    assert 'SUMMARY:Jazz\\, Night\\; live\r\n' in body
    assert 'LOCATION:The Blue Room\r\n' in body
    assert 'DTSTART;TZID=Europe/Ljubljana:20300701T200000\r\n' in body
    assert 'DTEND;TZID=Europe/Ljubljana:20300701T223000\r\n' in body


def test_vtimezone_matches_tzid(reservation: Reservation, settings: Settings) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'
    body = reservation_ics(reservation)
    assert 'BEGIN:VTIMEZONE\r\nTZID:Europe/Ljubljana\r\n' in body
    assert body.index('BEGIN:VTIMEZONE') < body.index('BEGIN:VEVENT')
    # July: daylight saving time, UTC+2.
    assert 'BEGIN:DAYLIGHT\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0200\r\n' in body
    assert body.count('BEGIN:VTIMEZONE') == body.count('END:VTIMEZONE') == 1


def test_vtimezone_has_second_observance_when_offset_changes(
    attendee: User, make_event: MakeEvent, make_reservation: MakeReservation, settings: Settings
) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'
    # The clocks go back at 01:00 UTC on 2030-10-27.
    event = make_event(
        status=Event.Status.PUBLISHED,
        starts_at=datetime(2030, 10, 26, 23, 0, tzinfo=UTC),
        ends_at=datetime(2030, 10, 27, 3, 0, tzinfo=UTC),
    )
    body = reservation_ics(make_reservation(event=event, user=attendee, status=CONFIRMED))
    assert body.count('TZOFFSETFROM:') == 2
    assert 'DTSTART:20301027T030000\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100' in body
    assert 'DTSTART;TZID=Europe/Ljubljana:20301027T010000' in body
    assert 'DTEND;TZID=Europe/Ljubljana:20301027T040000' in body


@pytest.mark.parametrize(
    ('zone', 'offset', 'local_start'),
    [
        ('America/New_York', '-0400', '20300701T140000'),
        ('Asia/Kolkata', '+0530', '20300701T233000'),
        ('Asia/Kathmandu', '+0545', '20300701T234500'),
        ('America/St_Johns', '-0230', '20300701T153000'),
    ],
)
def test_vtimezone_offsets_for_negative_and_half_hour_zones(
    reservation: Reservation, settings: Settings, zone: str, offset: str, local_start: str
) -> None:
    settings.TIME_ZONE = zone
    body = reservation_ics(reservation)
    assert f'TZID:{zone}\r\n' in body
    assert f'TZOFFSETFROM:{offset}\r\nTZOFFSETTO:{offset}\r\n' in body
    assert f'DTSTART;TZID={zone}:{local_start}\r\n' in body
    # The 1970 observance starts at local midnight, whatever the offset.
    assert 'DTSTART:19700101T000000\r\n' in body


def test_vtimezone_transition_in_negative_zone(
    attendee: User, make_event: MakeEvent, make_reservation: MakeReservation, settings: Settings
) -> None:
    settings.TIME_ZONE = 'America/New_York'
    # The clocks go back at 06:00 UTC on 2030-11-03.
    event = make_event(
        status=Event.Status.PUBLISHED,
        starts_at=datetime(2030, 11, 3, 4, 0, tzinfo=UTC),
        ends_at=datetime(2030, 11, 3, 9, 0, tzinfo=UTC),
    )
    body = reservation_ics(make_reservation(event=event, user=attendee, status=CONFIRMED))
    assert 'DTSTART:20301103T020000\r\nTZOFFSETFROM:-0400\r\nTZOFFSETTO:-0500' in body
    assert 'BEGIN:DAYLIGHT\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:-0400\r\nTZOFFSETTO:-0400\r\n' in body
    assert 'BEGIN:STANDARD\r\nDTSTART:20301103T020000' in body


def test_vtimezone_transition_in_southern_hemisphere(
    attendee: User, make_event: MakeEvent, make_reservation: MakeReservation, settings: Settings
) -> None:
    settings.TIME_ZONE = 'Australia/Sydney'
    # The clocks go forward at 16:00 UTC on 2030-10-05.
    event = make_event(
        status=Event.Status.PUBLISHED,
        starts_at=datetime(2030, 10, 5, 14, 0, tzinfo=UTC),
        ends_at=datetime(2030, 10, 5, 18, 0, tzinfo=UTC),
    )
    body = reservation_ics(make_reservation(event=event, user=attendee, status=CONFIRMED))
    assert 'BEGIN:STANDARD\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:+1000\r\nTZOFFSETTO:+1000\r\n' in body
    assert 'BEGIN:DAYLIGHT\r\nDTSTART:20301006T020000\r\nTZOFFSETFROM:+1000\r\nTZOFFSETTO:+1100\r\n' in body


@pytest.mark.parametrize('boundary', ['start', 'end'])
def test_vtimezone_transition_at_the_event_boundary(
    attendee: User, make_event: MakeEvent, make_reservation: MakeReservation, settings: Settings, boundary: str
) -> None:
    settings.TIME_ZONE = 'Europe/Ljubljana'
    # The clocks go back at 01:00 UTC on 2030-10-27.
    change = datetime(2030, 10, 27, 1, 0, tzinfo=UTC)
    starts_at, ends_at = (
        (change - timedelta(hours=2), change) if boundary == 'end' else (change, change + timedelta(hours=2))
    )
    event = make_event(status=Event.Status.PUBLISHED, starts_at=starts_at, ends_at=ends_at)
    body = reservation_ics(make_reservation(event=event, user=attendee, status=CONFIRMED))
    if boundary == 'end':
        # The end is the first instant after the change.
        assert 'BEGIN:STANDARD\r\nDTSTART:20301027T030000\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100' in body
    else:
        # Starting at the change: one observance, the new offset.
        assert body.count('TZOFFSETFROM:') == 1
        assert 'TZOFFSETTO:+0100' in body


def test_negative_dst_amount_is_not_daylight() -> None:
    # Europe/Dublin's tzdata (as built with negative DST) has a winter DST amount below zero.
    winter = datetime(2030, 1, 15, 12, 0, tzinfo=UTC)
    assert 'BEGIN:DAYLIGHT' not in '\n'.join(vtimezone(ZoneInfo('Europe/Dublin'), winter, winter + timedelta(hours=1)))


def test_utc_uses_z_times_without_vtimezone(reservation: Reservation, settings: Settings) -> None:
    settings.TIME_ZONE = 'UTC'
    body = reservation_ics(reservation)
    assert 'VTIMEZONE' not in body
    assert 'TZID' not in body
    assert 'DTSTART:20300701T180000Z\r\n' in body
    assert 'DTEND:20300701T203000Z\r\n' in body


def test_other_user_gets_404(client: Client, make_user: MakeUser, reservation: Reservation) -> None:
    client.force_login(make_user())
    assert client.get(url(reservation)).status_code == 404


def test_anonymous_is_sent_to_log_in(client: Client, reservation: Reservation) -> None:
    response = client.get(url(reservation))
    assert response.status_code == 302
    assert '/login' in response['Location']


@pytest.mark.parametrize('status', [Reservation.Status.HELD, Reservation.Status.CANCELLED, Reservation.Status.EXPIRED])
def test_unconfirmed_reservation_gets_404(
    client: Client, attendee: User, make_event: MakeEvent, make_reservation: MakeReservation, status: str
) -> None:
    event = make_event(status=Event.Status.PUBLISHED)
    reservation = make_reservation(
        event=event, user=attendee, status=status, expires_at=timezone.now() + timedelta(minutes=5)
    )
    client.force_login(attendee)
    assert client.get(url(reservation)).status_code == 404


def test_cancelled_event_gets_404(client: Client, attendee: User, reservation: Reservation) -> None:
    Event.objects.filter(pk=reservation.event_id).update(status=Event.Status.CANCELLED)
    client.force_login(attendee)
    assert client.get(url(reservation)).status_code == 404


def test_post_is_not_allowed(client: Client, attendee: User, reservation: Reservation) -> None:
    client.force_login(attendee)
    assert client.post(url(reservation)).status_code == 405


def test_linked_from_my_reservations_and_event_page(client: Client, attendee: User, reservation: Reservation) -> None:
    client.force_login(attendee)
    link = url(reservation)
    assert link in client.get('/me/reservations/').content.decode()
    assert link in client.get(reverse('events:event_detail', args=[reservation.event.slug])).content.decode()


def test_held_reservation_has_no_link(
    client: Client, attendee: User, make_event: MakeEvent, make_reservation: MakeReservation
) -> None:
    event = make_event(status=Event.Status.PUBLISHED)
    held = make_reservation(event=event, user=attendee)
    client.force_login(attendee)
    link = url(held)
    assert link not in client.get('/me/reservations/').content.decode()
    assert link not in client.get(reverse('events:event_detail', args=[event.slug])).content.decode()


def test_escape_text() -> None:
    assert escape_text('a\\b;c,d\ne') == 'a\\\\b\\;c\\,d\\ne'


def test_escape_text_carriage_returns() -> None:
    assert escape_text('a\r\nb\rc') == 'a\\nb\\nc'


def test_fold_multibyte_text() -> None:
    folded = fold('SUMMARY:' + 'š' * 100)
    lines = folded.split('\r\n')
    assert len(lines) > 1
    assert all(len(line.encode()) <= 75 for line in lines)
    assert all(line.startswith(' ') for line in lines[1:])
    assert ''.join([lines[0], *(line[1:] for line in lines[1:])]) == 'SUMMARY:' + 'š' * 100


def test_ics_has_uid_and_dtstamp(reservation: Reservation) -> None:
    body = reservation_ics(reservation)
    assert f'UID:reservation-{reservation.pk}@seatly\r\n' in body
    assert 'DTSTAMP:' in body
    assert 'PRODID:-//Seatly//Events//EN\r\n' in body


def test_fold_long_line() -> None:
    folded = fold('X' * 200)
    lines = folded.split('\r\n')
    assert all(len(line.encode()) <= 75 for line in lines)
    assert ''.join([lines[0], *(line[1:] for line in lines[1:])]) == 'X' * 200
