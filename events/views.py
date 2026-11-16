from typing import TYPE_CHECKING, Any, cast

from django.contrib.auth.decorators import login_not_required
from django.contrib.messages.views import SuccessMessageMixin
from django.core.paginator import Page, Paginator
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.translation import gettext as _
from django.views.generic import CreateView, DetailView, ListView, UpdateView

from accounts.mixins import OrganizerRequiredMixin
from accounts.models import User

from .booking import get_booking
from .forms import EventFilterForm, EventForm
from .models import Event
from .models.event import EDITABLE_STATUSES
from .permissions import EventOwnerRequiredMixin, can_edit_event, can_view_event

if TYPE_CHECKING:
    # Exists only in django-stubs: the type ListView.paginate_queryset() takes and returns.
    from django.core.paginator import _SupportsPagination


@method_decorator(login_not_required, name='dispatch')
class EventListView(ListView[Event]):
    """Published events that haven't started yet, soonest first, with search and a has-seats filter."""

    template_name = 'events/event_list.html'
    context_object_name = 'events'
    paginate_by = 20

    @cached_property
    def filter_form(self) -> EventFilterForm:
        return EventFilterForm(self.request.GET)

    def get_queryset(self) -> QuerySet[Event]:
        events = Event.objects.published().upcoming().with_seats_left()
        if not self.filter_form.is_valid():
            # Only a null character in the search gets here; Postgres would reject it as a query parameter.
            return events.none()
        if q := self.filter_form.cleaned_data['q']:
            events = events.filter(Q(title__icontains=q) | Q(description__icontains=q))
        if self.filter_form.cleaned_data['has_seats']:
            events = events.filter(seats_left__gt=0)
        return events

    def paginate_queryset(
        self,
        queryset: _SupportsPagination[Event],
        page_size: int,
    ) -> tuple[Paginator[Event], Page[Event], _SupportsPagination[Event], bool]:
        # get_page() rather than ListView's 404: the list shrinks as events start, so a bookmarked page can fall past
        # the end. A page past the end shows the last page, and one that isn't a number shows the first.
        paginator = self.get_paginator(
            queryset,
            page_size,
            orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        page = paginator.get_page(self.request.GET.get(self.page_kwarg))
        return paginator, page, page.object_list, page.has_other_pages()

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return super().get_context_data(**kwargs) | {'filter_form': self.filter_form}


@method_decorator(login_not_required, name='dispatch')
class EventDetailView(DetailView[Event]):
    """An event's page. A draft is only for its owner; anyone else gets the same 404 as for a missing event."""

    model = Event
    template_name = 'events/event_detail.html'

    def get_queryset(self) -> QuerySet[Event]:
        # Other people's drafts are left out by the query, not refused after it. A hidden draft and a missing slug then
        # take the same path, with the same queries and the same response, down to the Vary: Cookie header that reading
        # the user adds.
        user = self.request.user
        visible = ~Q(status=Event.Status.DRAFT)
        if user.is_authenticated:
            visible |= Q(organizer_id=user.pk)
        return Event.objects.filter(visible)

    def get_object(self, queryset: QuerySet[Event] | None = None) -> Event:
        event = super().get_object(queryset)
        if not can_view_event(self.request.user, event):
            # Only the owner gets here, after leaving the organizers group; it's their own draft, so nothing leaks.
            raise self.not_found()
        return event

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        try:
            booking = get_booking(self.object, self.request.user)
        except Event.DoesNotExist:
            # Deleted between its lookup and the seat count.
            raise self.not_found() from None
        return super().get_context_data(**kwargs) | {
            'booking': booking,
            'can_edit': can_edit_event(self.request.user, self.object),
            # base.html adds it to the header's Log in and Sign up links, so they come back here.
            'next': self.request.path,
        }

    @staticmethod
    def not_found() -> Http404:
        # DetailView's own message for a missing object, so every 404 here reads the same, even with DEBUG on.
        return Http404(_('No %(verbose_name)s found matching the query') % {'verbose_name': Event._meta.verbose_name})


class EventCreateView(OrganizerRequiredMixin, SuccessMessageMixin[EventForm], CreateView[Event, EventForm]):
    form_class = EventForm
    template_name = 'events/event_form.html'
    success_message = 'Event created.'

    def form_valid(self, form: EventForm) -> HttpResponse:
        # OrganizerRequiredMixin lets only a logged-in user through.
        form.instance.organizer = cast('User', self.request.user)
        return super().form_valid(form)

    def get_success_url(self) -> str:
        assert self.object is not None  # form_valid() has saved it
        return reverse('events:event_edit', args=[self.object.slug])


class EventUpdateView(EventOwnerRequiredMixin, SuccessMessageMixin[EventForm], UpdateView[Event, EventForm]):
    form_class = EventForm
    template_name = 'events/event_form.html'
    success_message = 'Changes saved.'

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if request.method != 'POST':
            return super().dispatch(request, *args, **kwargs)
        # The access check locks the event on a POST (see get_event_queryset()), and the lock lasts until the save.
        with transaction.atomic():
            return super().dispatch(request, *args, **kwargs)

    def get_event_queryset(self) -> QuerySet[Event]:
        # Someone else's draft is a 404, as on its event page, so it can't be told from a missing slug. Their other
        # events are a 403, from the access check. A cancelled event is a 404 for everyone: it stays cancelled.
        mine_or_not_draft = Q(organizer_id=self.request.user.pk) | ~Q(status=Event.Status.DRAFT)
        events = Event.objects.filter(mine_or_not_draft, status__in=EDITABLE_STATUSES)
        if self.request.method == 'POST':
            # So no seat is taken between the capacity check and the save, as long as seat holds lock the event too.
            events = events.select_for_update()
        return events

    def get_object(self, queryset: QuerySet[Event] | None = None) -> Event:
        # The access check has already looked it up.
        return self.event

    def get_success_url(self) -> str:
        return reverse('events:event_edit', args=[self.event.slug])
