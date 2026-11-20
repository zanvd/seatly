"""The cached part of an event's page: what its own row holds, and nothing a request or a booking changes.

templates/events/event_detail.html wraps the details in
{% cache 60 event_details event.pk event.updated_at.timestamp %}, so it's one entry per event and version of its row,
for 60 seconds. Seats left, the user's reservation or waitlist spot
and the owner's actions stay outside it, computed on every request (see get_booking()).

Saving an event moves updated_at (auto_now, and publish_event() sets it in its update()), and the page reads the row
on every request, so the first request after the commit looks under a new key: an edit, a cancel or a publish shows at
once. Nothing is deleted. The old entry is never read again and expires on its own, so neither a request that read
the old row just before the commit nor a Redis that can't be reached at the time can bring the old details back.

Anything that changes an event without save() must set updated_at too, as publish_event() does.
"""

from typing import Final

from django.core.cache.utils import make_template_fragment_key

from .models import Event

# The fragment's name in the template tag.
EVENT_DETAILS_FRAGMENT: Final = 'event_details'


def event_details_key(event: Event) -> str:
    """The cache key the {% cache %} tag in event_detail.html stores the event's details under.

    Nothing in the app reads it: the tag builds the key itself. It's what states that key in Python, for the tests and
    for anyone looking up an entry by hand, and a test checks the two agree.
    """
    return make_template_fragment_key(EVENT_DETAILS_FRAGMENT, [event.pk, event.updated_at.timestamp()])
