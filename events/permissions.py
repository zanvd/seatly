from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db.models import Q, QuerySet
from django.shortcuts import get_object_or_404

from accounts.mixins import OrganizerRequiredMixin
from accounts.models import User
from accounts.roles import is_organizer

from .models import Event
from .models.event import EDITABLE_STATUSES


def is_event_owner(user: User | AnonymousUser, event: Event) -> bool:
    # Compares ids, so it doesn't fetch event.organizer.
    return user.is_authenticated and event.organizer_id == user.pk


def can_manage_event(user: User | AnonymousUser, event: Event) -> bool:
    """Whether the user is the event's owner and still in the organizers group: whom EventOwnerRequiredMixin lets in."""
    # Ownership first: it needs no query.
    return is_event_owner(user, event) and is_organizer(user)


def can_view_event(user: User | AnonymousUser, event: Event) -> bool:
    """Whether the user may see the event's page: anyone may, except that a draft is only for its owner.

    As with EventOwnerRequiredMixin, the owner must still be in the organizers group.
    """
    return event.status != Event.Status.DRAFT or can_manage_event(user, event)


def can_edit_event(user: User | AnonymousUser, event: Event) -> bool:
    """Whether the user may open the event's edit page: only its owner may, and not once it's cancelled.

    It mirrors what EventUpdateView lets through, so the owner must still be in the organizers group.
    """
    return event.status in EDITABLE_STATUSES and can_manage_event(user, event)


def own_or_not_draft(user: User | AnonymousUser) -> Q:
    """The user's own events and anyone's but drafts, for any view that looks up an event by its slug.

    Someone else's draft is then a 404, as on its event page, so it can't be told from a missing slug. What the view
    does with the other events is up to it: an EventOwnerRequiredMixin view's get_event_queryset() still has its access
    check refuse them with a 403, while the reserve view lets anyone reserve them.
    """
    return Q(organizer_id=user.pk) | ~Q(status=Event.Status.DRAFT)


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
