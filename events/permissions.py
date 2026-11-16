from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet
from django.shortcuts import get_object_or_404

from accounts.mixins import OrganizerRequiredMixin
from accounts.models import User
from accounts.roles import is_organizer

from .models import Event
from .models.event import EDITABLE_STATUSES


def is_event_owner(user: User | AnonymousUser, event: Event) -> bool:
    # Compares ids, so it doesn't fetch event.organizer.
    return user.is_authenticated and event.organizer_id == user.pk


def can_view_event(user: User | AnonymousUser, event: Event) -> bool:
    """Whether the user may see the event's page: anyone may, except that a draft is only for its owner.

    As with EventOwnerRequiredMixin, the owner must still be in the organizers group.
    """
    if event.status != Event.Status.DRAFT:
        return True
    # Ownership first: it needs no query.
    return is_event_owner(user, event) and is_organizer(user)


def can_edit_event(user: User | AnonymousUser, event: Event) -> bool:
    """Whether the user may open the event's edit page: only its owner may, and not once it's cancelled.

    It mirrors what EventUpdateView lets through, so the owner must still be in the organizers group.
    """
    if event.status not in EDITABLE_STATUSES:
        return False
    return is_event_owner(user, event) and is_organizer(user)


class EventOwnerRequiredMixin(OrganizerRequiredMixin):
    """Let only the organizer of the event in the URL through.

    Anonymous users are sent to login and other non-organizers get 403, before the event is looked up. For
    organizers, a missing event is a 404 and someone else's is a 403. The owner must still be in the organizers group.

    The check runs in dispatch() and leaves the event in self.event, so it also covers views that never call
    get_object(), such as a ListView of the event's reservations. It doesn't change get_object(): an UpdateView of
    the event still looks it up with its own queryset. Override get_event_queryset() to narrow which events pass.

    Only the event named by the slug is checked. A view that looks anything up by pk, such as one of the event's
    reservations or the event itself on a route that also has a pk, must scope its queryset to self.event, as in
    self.event.reservations.all(). Otherwise the check passes on one event while the view acts on another.

    As with OrganizerRequiredMixin, list it before the view class and call super() in an overridden test_func().
    """

    event_slug_url_kwarg = 'slug'

    kwargs: dict[str, Any]
    event: Event

    def get_event_queryset(self) -> QuerySet[Event]:
        return Event.objects.all()

    def test_func(self) -> bool:
        if not super().test_func():
            return False
        self.event = get_object_or_404(self.get_event_queryset(), slug=self.kwargs[self.event_slug_url_kwarg])
        return is_event_owner(self.request.user, self.event)
