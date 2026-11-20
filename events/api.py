"""A read-only JSON API for events: /api/events/ and /api/events/<slug>/.

It shows what the HTML list does: published events that haven't started, with their seats left counted live. Throttling
is DRF's, set in settings.py (REST_FRAMEWORK), and counted in the default cache, which is Redis.
"""

from django.db.models import QuerySet
from rest_framework import serializers, viewsets

from .models import Event


class EventSerializer(serializers.ModelSerializer[Event]):
    # Annotated on the queryset by with_seats_left(), so it's live and costs no query per event.
    seats_left = serializers.IntegerField(read_only=True)

    class Meta:
        model = Event
        fields = ['slug', 'title', 'description', 'venue', 'starts_at', 'ends_at', 'capacity', 'seats_left']
        read_only_fields = fields


class EventViewSet(viewsets.ReadOnlyModelViewSet[Event]):
    serializer_class = EventSerializer
    lookup_field = 'slug'
    # <slug:slug> in the other URLs; the same characters here.
    lookup_value_regex = '[-a-zA-Z0-9_]+'

    def get_queryset(self) -> QuerySet[Event]:
        # The list's own query, for the list and for one event alike: an event that isn't listed is a 404 here too.
        return Event.objects.published().upcoming().with_seats_left()
