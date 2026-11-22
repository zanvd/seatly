import csv
from typing import TYPE_CHECKING, Any, Final, cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.views import redirect_to_login
from django.contrib.messages.views import SuccessMessageMixin
from django.core.paginator import Page, Paginator
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views import View
from django.views.generic import CreateView, DetailView, ListView, TemplateView, UpdateView

from accounts.mixins import OrganizerRequiredMixin
from accounts.models import User

from .booking import get_booking, my_reservations, my_waitlist_spots, waitlist_position
from .calendar import ICS_CONTENT_TYPE, reservation_ics
from .dashboard import ATTENDEES_CSV_HEADER, attendees_csv_rows, dashboard_rows
from .forms import EventFilterForm, EventForm
from .models import Event, Reservation, WaitlistEntry
from .models.event import EDITABLE_STATUSES
from .permissions import EventOwnerRequiredMixin, can_edit_event, can_manage_event, can_view_event, own_or_not_draft
from .ratelimit import rate_limit
from .services import (
    AlreadyReserved,
    AlreadyWaitlisted,
    EventFull,
    EventNotFull,
    EventNotOpen,
    EventStarted,
    HoldExpired,
    InvalidTransition,
    affected_attendees,
    cancel,
    cancel_event,
    confirm,
    is_cancellable,
    is_reservation_cancellable,
    join_waitlist,
    leave_waitlist,
    promote_waitlist,
    publish_event,
    reserve,
)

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


class VisibleEventDetailView(DetailView[Event]):
    """Looks an event up by its slug for an event's page and its fragments: a draft is only for its owner, and anyone
    else gets the same 404 as for a missing event."""

    model = Event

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
            raise event_not_found()
        return event


@method_decorator(login_not_required, name='dispatch')
class EventDetailView(VisibleEventDetailView):
    """An event's page."""

    template_name = 'events/event_detail.html'

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        try:
            booking = get_booking(self.object, self.request.user)
        except Event.DoesNotExist:
            # Deleted between its lookup and the seat count.
            raise event_not_found() from None
        can_manage = can_manage_event(self.request.user, self.object)
        return super().get_context_data(**kwargs) | {
            'booking': booking,
            # Per user, like the booking, so the owner's actions stay outside any cache of the details too.
            'can_edit': can_edit_event(self.request.user, self.object),
            'can_publish': can_manage and self.object.status == Event.Status.DRAFT,
            'can_cancel': can_manage and is_cancellable(self.object),
            # base.html adds it to the header's Log in and Sign up links, so they come back here.
            'next': self.request.path,
        }

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        response = super().render_to_response(context, **response_kwargs)
        if context['booking'].hold_seconds_left:
            # The countdown starts from the seconds left when the page was rendered. A copy the browser kept, such as
            # the one it shows on Back, would start it again from there, so it must fetch the page again instead.
            add_never_cache_headers(response)
        return response


@method_decorator(login_not_required, name='dispatch')
class EventSeatsView(VisibleEventDetailView):
    """The seats-left line of an event's page, as a fragment the page polls to keep it current (static/js/seats.js).

    Visible to the same people as the page, so a draft is only for its owner. The count is the same for everyone, so
    it's read without a user. The response is never cached, by the server or the browser: a stale count is the one
    thing it must not give.
    """

    template_name = 'events/_event_seats.html'
    http_method_names = ['get', 'head', 'options']

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        try:
            booking = get_booking(self.object, AnonymousUser())
        except Event.DoesNotExist:
            raise event_not_found() from None
        # Not DetailView's own context: the seats are all the fragment shows.
        return {'event': self.object, 'booking': booking}

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        response = super().render_to_response(context, **response_kwargs)
        add_never_cache_headers(response)
        return response


def event_not_found() -> Http404:
    # DetailView's own message for a missing object, so every such 404 reads the same, even with DEBUG on.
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
        # Someone else's draft is a 404 (see own_or_not_draft()). A cancelled event is a 404 for everyone: it stays
        # cancelled.
        events = Event.objects.filter(own_or_not_draft(self.request.user), status__in=EDITABLE_STATUSES)
        if self.request.method == 'POST':
            # So no seat is taken between the capacity check and the save, as long as seat holds lock the event too.
            events = events.select_for_update()
        return events

    def get_object(self, queryset: QuerySet[Event] | None = None) -> Event:
        # The access check has already looked it up.
        return self.event

    def form_valid(self, form: EventForm) -> HttpResponse:
        # Validating the form has already put the posted values on the event, so the stored capacity is in initial.
        capacity_raised = form.cleaned_data['capacity'] > form.initial['capacity']
        response = super().form_valid(form)
        if capacity_raised:
            # In the view's transaction (see dispatch()), so the seats it added and their holds are saved together.
            promote_waitlist(self.event)
        return response

    def get_success_url(self) -> str:
        return reverse('events:event_edit', args=[self.event.slug])


class EventPublishView(EventOwnerRequiredMixin, View):
    """Publish the owner's draft, then go back to its page. POST only."""

    http_method_names = ['post']

    def get_event_queryset(self) -> QuerySet[Event]:
        # Someone else's draft is a 404, as on the edit page (see own_or_not_draft()).
        return Event.objects.filter(own_or_not_draft(self.request.user))

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            published = publish_event(self.event)
        except Event.DoesNotExist:
            # Deleted since the access check looked it up, such as in the admin.
            raise event_not_found() from None
        if published:
            messages.success(request, 'Event published.')
        elif self.event.status == Event.Status.PUBLISHED:
            # Such as from a second click on the button.
            messages.info(request, 'This event is already published.')
        else:
            messages.error(request, "A cancelled event can't be published.")
        return redirect('events:event_detail', self.event.slug)


CANCELLED_MESSAGE: Final = 'Event cancelled. Everyone who had a reservation or a waitlist spot gets an email.'


class EventCancelView(EventOwnerRequiredMixin, TemplateView):
    """Cancel the owner's event, if it's published and hasn't ended (see is_cancellable()).

    A GET asks to confirm, and a POST cancels, then goes back to the event's page.
    """

    template_name = 'events/event_cancel.html'

    def get_event_queryset(self) -> QuerySet[Event]:
        # Someone else's draft is a 404, as on the edit page (see own_or_not_draft()).
        return Event.objects.filter(own_or_not_draft(self.request.user))

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not is_cancellable(self.event):
            # Nothing to confirm: the event's page says it's a draft, cancelled or over.
            return redirect('events:event_detail', self.event.slug)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return super().get_context_data(**kwargs) | {
            'event': self.event,
            'attendee_count': affected_attendees(self.event).count(),
        }

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            cancelled = cancel_event(self.event)
        except Event.DoesNotExist:
            # Deleted since the access check looked it up, such as in the admin.
            raise event_not_found() from None
        # cancel_event() has refreshed the event, so these go by its stored status and end time.
        if cancelled:
            messages.success(request, CANCELLED_MESSAGE)
        elif self.event.status == Event.Status.CANCELLED:
            # Such as from a second click on the button.
            messages.info(request, 'This event was already cancelled.')
        elif self.event.status == Event.Status.DRAFT:
            messages.error(request, "A draft can't be cancelled.")
        else:
            messages.error(request, "An event that has ended can't be cancelled.")
        return redirect('events:event_detail', self.event.slug)


# The pages other than its event's that a change to a reservation or a waitlist spot can go back to, by the name a back
# field gives. Names rather than URLs, so the field can't send anyone to another site.
BACK_PAGES: Final = {'my_reservations': 'events:my_reservations'}


class BackPageMixin:
    """For a view whose change goes back to the page its back field names (see BACK_PAGES), else to its event's page."""

    request: HttpRequest

    def back_page(self) -> str:
        """The page the request's back field names, if it's in BACK_PAGES, else ''.

        A form sends the field with its POST, and a link has it in its query string.
        """
        params = self.request.POST if self.request.method == 'POST' else self.request.GET
        back = params.get('back', '')
        return back if back in BACK_PAGES else ''

    def back_url(self, event: Event) -> str:
        """Where the change goes back to: the page back_page() names, else the event's page."""
        back = self.back_page()
        return reverse(BACK_PAGES[back]) if back else reverse('events:event_detail', args=[event.slug])


# LoginRequiredMixin checks the login, not LoginRequiredMiddleware: the middleware would send a visitor back here after
# logging in, and these URLs take a POST, which a redirect can't repeat.
@method_decorator(login_not_required, name='dispatch')
class EventBookingView(LoginRequiredMixin, View):
    """A change the user makes to their place at an event, a seat or a waitlist spot, then back to the event's page,
    unless a view says otherwise. POST only, unless a view adds a page to confirm it.

    Someone else's draft is a 404, as on its page. Whatever the service refuses becomes a message on the event's page.
    """

    http_method_names = ['post']

    def handle_no_permission(self) -> HttpResponseRedirect:
        # Back to the event's page after logging in, rather than to this URL, which mainly takes a POST.
        return redirect_to_login(reverse('events:event_detail', args=[self.kwargs['slug']]))

    def get_event(self, user: User, slug: str) -> Event:
        event = get_object_or_404(Event.objects.filter(own_or_not_draft(user)), slug=slug)
        if not can_view_event(user, event):
            # Only the owner gets here, after leaving the organizers group: their draft's page is a 404 too.
            raise event_not_found()
        return event


class EventReserveView(EventBookingView):
    """Hold a seat of the event for the user, then go back to its page, which shows the hold.

    At most 5 attempts a minute per user, across all events: the 6th gets a 429 page (see rate_limit()).
    """

    # On post(), not dispatch(), so LoginRequiredMixin has sent a visitor to log in first and the limit goes by a user.
    @method_decorator(rate_limit('reserve', limit=5, period=60))
    def post(self, request: HttpRequest, slug: str) -> HttpResponse:
        # LoginRequiredMixin lets only a logged-in user through.
        user = cast('User', request.user)
        event = self.get_event(user, slug)
        try:
            reservation = reserve(user, event)
        except Event.DoesNotExist:
            # Deleted since it was looked up, such as in the admin.
            raise event_not_found() from None
        except AlreadyReserved:
            # Such as from a second click on the button.
            messages.info(request, 'You already have a reservation for this event.')
        except EventFull:
            # The event's page then offers the waitlist, or shows the user's place on it.
            if WaitlistEntry.objects.filter(event=event, user=user).exists():
                messages.warning(request, 'Sorry, this event is full. You keep your place on the waitlist.')
            else:
                messages.warning(request, 'Sorry, this event is full. You can join the waitlist instead.')
        except EventNotOpen:
            # A draft, or an event cancelled or started since its page was shown. The event's page says which.
            messages.error(request, "This event can't be reserved.")
        else:
            if reservation.expires_at == reservation.event.starts_at:
                # No later than SEAT_HOLD_MINUTES, so the hold ends then (see reserve()). The page counts it down.
                messages.success(request, 'Seat held until the event starts.')
            else:
                minutes = settings.SEAT_HOLD_MINUTES
                message = ngettext('Seat held for %(count)d minute.', 'Seat held for %(count)d minutes.', minutes)
                messages.success(request, message % {'count': minutes})
        return redirect('events:event_detail', event.slug)


class EventWaitlistView(BackPageMixin, EventBookingView):
    """Put the user on the event's waitlist, or take them off it, then go back (see back_url()).

    One URL for both. A form says which it means in its intent field, join or leave, and a POST without one does
    whichever fits: it takes the user off the list if they're on it, else puts them on. The field stops a repeated or
    stale submit from doing the opposite: a second click on Join says the user is on the list, instead of taking them
    off, and a second click on Leave says they're off it, instead of putting them back at the end. Joining is refused
    unless the event is full and the user has no seat (see join_waitlist()), and leaving never is.

    A GET asks to confirm leaving, as it costs the user their place: joining again puts them at the end. Joining needs
    no such step. A GET for a user who isn't on the list goes to the event's page, which says what they can do.
    """

    # HEAD and OPTIONS too, as for a TemplateView, such as EventCancelView's page.
    http_method_names = ['get', 'post', 'head', 'options']
    template_name = 'events/waitlist_leave.html'

    def get(self, request: HttpRequest, slug: str) -> HttpResponse:
        # LoginRequiredMixin lets only a logged-in user through.
        user = cast('User', request.user)
        event = self.get_event(user, slug)
        entry = WaitlistEntry.objects.filter(event=event, user=user).first()
        if entry is None:
            # Nothing to confirm, such as from a link kept after leaving: the event's page, whatever back names.
            return redirect('events:event_detail', event.slug)
        context = {
            'event': event,
            'position': waitlist_position(entry),
            # The form passes back on, and Keep my place goes there.
            'back': self.back_page(),
            'back_url': self.back_url(event),
        }
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, slug: str) -> HttpResponse:
        # LoginRequiredMixin lets only a logged-in user through.
        user = cast('User', request.user)
        event = self.get_event(user, slug)
        intent = request.POST.get('intent')
        try:
            # A form that said join never leaves, and one that said leave never joins. A bare POST tries to leave first.
            if intent != 'join' and leave_waitlist(user, event):
                messages.success(request, 'You left the waitlist.')
            elif intent == 'leave':
                # Another request of theirs left first, such as from a double click.
                messages.info(request, "You're not on the waitlist for this event.")
            else:
                entry = join_waitlist(user, event)
                messages.success(request, f"You joined the waitlist. You're number {waitlist_position(entry)}.")
        except Event.DoesNotExist:
            # Deleted since it was looked up, such as in the admin.
            raise event_not_found() from None
        except AlreadyWaitlisted:
            # Another request of theirs joined first, such as from a double click: the unique constraint caught it.
            messages.info(request, "You're already on the waitlist for this event.")
        except AlreadyReserved:
            messages.info(request, 'You already have a reservation for this event.')
        except EventNotFull:
            # A seat was freed since the page was shown. Its page then offers it.
            messages.info(request, 'This event has a free seat now, so you can reserve it instead.')
        except EventNotOpen:
            # A draft, or an event cancelled or started since its page was shown. The event's page says which.
            messages.error(request, "This event's waitlist can't be joined.")
        return redirect(self.back_url(event))


def reservation_not_found() -> Http404:
    # get_object_or_404()'s own message, so a reservation deleted after its lookup reads like a missing one.
    return Http404(f'No {Reservation._meta.object_name} matches the given query.')


STARTED_MESSAGE: Final = "This event has already started, so your reservation can't be changed."
EXPIRED_HOLD_MESSAGE: Final = 'Sorry, your hold expired before you confirmed it, so the seat is no longer yours.'


# Logged in by LoginRequiredMixin, not LoginRequiredMiddleware, so each view picks where a visitor goes to log in
# (see their handle_no_permission()).
@method_decorator(login_not_required, name='dispatch')
class OwnReservationView(BackPageMixin, LoginRequiredMixin, View):
    """A change the user makes to their own reservation, which then goes back to its event's page, or to the page its
    back field names (see back_url()).

    Anyone else's reservation is a 404, the same as a missing one, so its pk tells nobody that it exists.
    """

    def get_reservation(self, pk: int) -> Reservation:
        # LoginRequiredMixin lets only a logged-in user through.
        user = cast('User', self.request.user)
        return get_object_or_404(Reservation.objects.filter(user=user).select_related('event'), pk=pk)


class ReservationConfirmView(OwnReservationView):
    """Confirm the user's hold, if it hasn't expired (see confirm()). POST only."""

    http_method_names = ['post']

    def handle_no_permission(self) -> HttpResponseRedirect:
        # Not back to this URL, which only takes a POST, nor to the event's page: finding the event would mean looking
        # the reservation up, and a visitor could then tell which pks exist.
        return redirect(settings.LOGIN_URL)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        reservation = self.get_reservation(pk)
        # Read now: confirm() refreshes the reservation, which drops the event cached on it.
        event = reservation.event
        try:
            confirm(reservation)
        except Reservation.DoesNotExist, Event.DoesNotExist:
            # Deleted since it was looked up, such as in the admin.
            raise reservation_not_found() from None
        except EventStarted:
            # Such as from a page left open: the event's page offers no actions once it has started.
            messages.error(request, STARTED_MESSAGE)
        except HoldExpired:
            # Marked expired by confirm() if the expiry job hadn't done it yet, so the page it goes back to shows it
            # expired: the event's page, with its seat free, or My reservations.
            messages.error(request, EXPIRED_HOLD_MESSAGE)
        except InvalidTransition:
            # confirm() has refreshed the reservation, so this goes by its stored status.
            if reservation.status == Reservation.Status.CONFIRMED:
                # Such as from a second click on the button.
                messages.info(request, 'Your seat is already confirmed.')
            else:
                messages.error(request, "This reservation was cancelled, so it can't be confirmed.")
        else:
            messages.success(request, "Seat confirmed. We're emailing you a confirmation.")
        return redirect(self.back_url(event))


class ReservationCancelView(OwnReservationView):
    """Cancel the user's held or confirmed reservation, which gives its seat to the waitlist (see cancel()).

    A GET asks to confirm, as cancelling can't be undone, and a POST cancels, then goes back (see back_url()).
    """

    # HEAD and OPTIONS too, as for a TemplateView, such as EventCancelView's page.
    http_method_names = ['get', 'post', 'head', 'options']
    template_name = 'events/reservation_cancel.html'

    def handle_no_permission(self) -> HttpResponseRedirect:
        # Back here after logging in: a GET of this URL asks to confirm, and coming back needs no lookup. With the query
        # string, so its back field still counts.
        return redirect_to_login(self.request.get_full_path())

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        reservation = self.get_reservation(pk)
        event = reservation.event
        if not is_reservation_cancellable(reservation):
            # Nothing to confirm, so the event's page, whatever back names: it says the event has started, or shows the
            # reservation is no longer active.
            return redirect('events:event_detail', event.slug)
        context = {
            'reservation': reservation,
            'event': event,
            # The form passes back on, and Keep it goes there.
            'back': self.back_page(),
            'back_url': self.back_url(event),
        }
        return render(request, self.template_name, context)

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        reservation = self.get_reservation(pk)
        # Read now: cancel() refreshes the reservation, which drops the event cached on it.
        event = reservation.event
        try:
            cancel(reservation)
        except Reservation.DoesNotExist, Event.DoesNotExist:
            # Deleted since it was looked up, such as in the admin.
            raise reservation_not_found() from None
        except EventStarted:
            # Such as from a page left open: the event's page offers no actions once it has started.
            messages.error(request, STARTED_MESSAGE)
        except HoldExpired:
            # Marked expired by cancel() if the expiry job hadn't done it yet. Its seat is free either way.
            messages.info(request, 'Your hold had already expired, so there was nothing to cancel.')
        except InvalidTransition:
            # Such as from a second click on the button.
            messages.info(request, 'This reservation was already cancelled.')
        else:
            messages.success(request, 'Reservation cancelled.')
        return redirect(self.back_url(event))


class ReservationCalendarView(OwnReservationView):
    """Download the user's confirmed reservation as an .ics calendar file.

    Anyone else's reservation, one that isn't confirmed and one for a cancelled event are a 404, the same as a missing
    one.
    """

    http_method_names = ['get']

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        reservation = self.get_reservation(pk)
        if reservation.status != Reservation.Status.CONFIRMED or reservation.event.status == Event.Status.CANCELLED:
            raise reservation_not_found()
        response = HttpResponse(reservation_ics(reservation), content_type=ICS_CONTENT_TYPE)
        response['Content-Disposition'] = content_disposition_header(True, f'{reservation.event.slug}.ics')
        add_never_cache_headers(response)
        return response


class MyReservationsView(LoginRequiredMixin, TemplateView):
    """The user's reservations and waitlist spots for events that haven't started (see my_reservations())."""

    template_name = 'events/my_reservations.html'

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        # LoginRequiredMixin lets only a logged-in user through.
        user = cast('User', self.request.user)
        reservations = my_reservations(user)
        return super().get_context_data(**kwargs) | {
            'reservations': reservations,
            'waitlist_spots': my_waitlist_spots(user),
            'hold_running': any(row.hold_seconds_left for row in reservations),
        }

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        response = super().render_to_response(context, **response_kwargs)
        if context['hold_running']:
            # As on the event page: a copy the browser kept would start the countdown again from its old count.
            add_never_cache_headers(response)
        return response


class DashboardView(OrganizerRequiredMixin, TemplateView):
    """The organizer's own events, in any status, with how many seats are confirmed, held and waitlisted (see
    dashboard_rows()).

    Other organizers' events are left out by the query, so nobody sees them here.
    """

    template_name = 'events/dashboard.html'

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        # OrganizerRequiredMixin lets only a logged-in user through.
        user = cast('User', self.request.user)
        return super().get_context_data(**kwargs) | {'rows': dashboard_rows(user)}


class EventAttendeesCsvView(EventOwnerRequiredMixin, View):
    """Download the owner's event's confirmed attendees as a CSV attachment named after the event's slug.

    Anyone else is refused as on the event's other organizer pages. It lists personal data, so the browser is told not
    to keep a copy.
    """

    def get_event_queryset(self) -> QuerySet[Event]:
        # Someone else's draft is a 404, as on the edit page (see own_or_not_draft()).
        return Event.objects.filter(own_or_not_draft(self.request.user))

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = content_disposition_header(True, f'{self.event.slug}.csv')
        add_never_cache_headers(response)
        writer = csv.writer(response)
        writer.writerow(ATTENDEES_CSV_HEADER)
        writer.writerows(attendees_csv_rows(self.event))
        return response
