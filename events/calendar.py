from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from .models import Reservation

ICS_CONTENT_TYPE = 'text/calendar; charset=utf-8'


def escape_text(value: str) -> str:
    """Escape a TEXT value as RFC 5545 asks: backslash, semicolon, comma and newlines."""
    value = value.replace('\\', '\\\\').replace(';', r'\;').replace(',', '\\,')
    return value.replace('\r\n', '\\n').replace('\n', '\\n').replace('\r', '\\n')


def fold(line: str) -> str:
    """Fold a line at 75 octets, continuing on lines that start with a space (RFC 5545, 3.1)."""
    parts: list[str] = []
    current = ''
    limit = 75
    for char in line:
        if len((current + char).encode()) > limit:
            parts.append(current)
            current = char
            limit = 74  # the leading space of a continuation line counts too
        else:
            current += char
    parts.append(current)
    return '\r\n '.join(parts)


def local_stamp(moment: datetime, tz: ZoneInfo) -> str:
    return moment.astimezone(tz).strftime('%Y%m%dT%H%M%S')


def format_offset(offset: timedelta) -> str:
    seconds = int(offset.total_seconds())
    sign = '+' if seconds >= 0 else '-'
    hours, rest = divmod(abs(seconds), 3600)
    return f'{sign}{hours:02d}{rest // 60:02d}'


def find_transition(start: datetime, end: datetime, tz: ZoneInfo) -> datetime:
    """The first whole second in (start, end] at which tz's UTC offset differs from its offset at start."""
    before = start.astimezone(tz).utcoffset()
    low = start.replace(microsecond=0)  # its offset is before
    high = end.replace(microsecond=0)  # its offset isn't
    while (gap := int((high - low).total_seconds())) > 1:
        middle = low + timedelta(seconds=gap // 2)
        if middle.astimezone(tz).utcoffset() == before:
            low = middle
        else:
            high = middle
    return high


def vtimezone(tz: ZoneInfo, starts_at: datetime, ends_at: datetime) -> list[str]:
    """A VTIMEZONE for the offsets tz has from the event's start to its end (RFC 5545, 3.6.5).

    One observance for the offset at the start, and a second if the offset changes before the end. Each is
    a one-off (no RRULE): it describes only the event's own span.
    """
    start_offset = starts_at.astimezone(tz).utcoffset() or timedelta(0)
    end_offset = ends_at.astimezone(tz).utcoffset() or timedelta(0)
    lines = ['BEGIN:VTIMEZONE', f'TZID:{tz.key}']

    def observance(moment: datetime, offset_from: timedelta, in_effect: datetime) -> None:
        # moment is when it begins, in_effect a time it applies at.
        local = in_effect.astimezone(tz)
        kind = 'DAYLIGHT' if (local.dst() or timedelta(0)) > timedelta(0) else 'STANDARD'
        offset_to = local.utcoffset() or timedelta(0)
        lines.extend(
            [
                f'BEGIN:{kind}',
                f'DTSTART:{(moment + offset_from).strftime("%Y%m%dT%H%M%S")}',
                f'TZOFFSETFROM:{format_offset(offset_from)}',
                f'TZOFFSETTO:{format_offset(offset_to)}',
                f'TZNAME:{local.tzname()}',
                f'END:{kind}',
            ]
        )

    observance(datetime(1970, 1, 1, tzinfo=UTC) - start_offset, start_offset, starts_at)
    if end_offset != start_offset:
        changed = find_transition(starts_at, ends_at, tz).astimezone(UTC)
        observance(changed, start_offset, ends_at)
    lines.append('END:VTIMEZONE')
    return lines


def reservation_ics(reservation: Reservation) -> str:
    """An iCalendar file with the reservation's event, its times in the configured time zone."""
    event = reservation.event
    tz = ZoneInfo(settings.TIME_ZONE)
    zone = [] if tz.key == 'UTC' else vtimezone(tz, event.starts_at, event.ends_at)
    if zone:
        start, end = (f';TZID={tz.key}:{local_stamp(m, tz)}' for m in (event.starts_at, event.ends_at))
    else:
        # UTC needs no zone definition: plain UTC times are valid and unambiguous.
        start, end = (f':{m.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")}' for m in (event.starts_at, event.ends_at))
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//Seatly//Events//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
        *zone,
        'BEGIN:VEVENT',
        f'UID:reservation-{reservation.pk}@seatly',
        f'DTSTAMP:{timezone.now().strftime("%Y%m%dT%H%M%SZ")}',
        f'DTSTART{start}',
        f'DTEND{end}',
        f'SUMMARY:{escape_text(event.title)}',
        f'LOCATION:{escape_text(event.venue)}',
        'END:VEVENT',
        'END:VCALENDAR',
    ]
    return ''.join(f'{fold(line)}\r\n' for line in lines)
