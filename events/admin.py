import logging
from typing import Final, cast

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.db import transaction
from django.db.models import QuerySet
from django.forms.models import BaseInlineFormSet
from django.http import HttpRequest
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import urlencode
from django.utils.translation import ngettext
from django_stubs_ext import WithAnnotations

from .models import Event, Reservation, WaitlistEntry
from .models.event import EventQuerySet, SeatsLeft
from .services import cancel_event, count_cancellation_emails, is_cancellable, promote_waitlist

# Not under the django logger: with DEBUG off and no LOGGING setting, Django's own loggers drop errors, while Python
# still prints this one's to stderr.
logger = logging.getLogger(__name__)

INLINE_RESERVATIONS: Final = 50

CANCEL_CONFIRMATION_TEMPLATE: Final = 'admin/events/event/cancel_selected_confirmation.html'
# The fields the confirmation page's form posts besides one for each event: the CSRF token, the action and post=yes.
CANCEL_CONFIRMATION_EXTRA_FIELDS: Final = 3
CANCEL_HISTORY_MESSAGE: Final = 'Cancelled with the "Cancel selected events" action.'


class EventFilter(admin.RelatedOnlyFieldListFilter):
    def has_output(self) -> bool:
        # The base class hides itself when fewer than two events can be chosen, and the changelist then ignores the
        # event__id__exact URL parameter: the link from a new event's page would list every event's rows.
        return True


class LatestReservationsFormSet(BaseInlineFormSet[Reservation, Event, forms.ModelForm[Reservation]]):
    def get_queryset(self) -> QuerySet[Reservation]:
        # Cached: the formset calls this for every row and for len(), and a new slice would query again each time.
        if not hasattr(self, '_latest'):
            self._latest = super().get_queryset()[:INLINE_RESERVATIONS]
        return self._latest


class ReservationInline(admin.TabularInline[Reservation, Event]):
    """An event's latest reservations, view-only. Each row links to its reservation; the event links to all of them.

    The event form posts every inline row back, and Django rejects a POST of more than DATA_UPLOAD_MAX_NUMBER_FIELDS
    (1000) fields. A view-only row posts 2, an editable one 8, and cancelled and expired reservations are never deleted,
    so without the cap a busy event would grow until it could no longer be saved.
    """

    model = Reservation
    formset = LatestReservationsFormSet
    verbose_name_plural = 'latest reservations'
    fields = ('user', 'status', 'expires_at', 'confirmed_at', 'created_at')
    readonly_fields = ('created_at',)  # not editable, so the inline's model form can't include it
    ordering = ('-created_at', '-pk')
    extra = 0
    show_change_link = True

    def get_queryset(self, request: HttpRequest) -> QuerySet[Reservation]:
        # Each row shows str(reservation), which reads both. The formset doesn't attach the parent event to the rows.
        return super().get_queryset(request).select_related('user', 'event')

    def has_add_permission(self, request: HttpRequest, obj: Event | None) -> bool:  # type: ignore[override]
        return False

    def has_change_permission(self, request: HttpRequest, obj: Event | None = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Event | None = None) -> bool:
        return False


@admin.register(Event)
class EventAdmin(admin.ModelAdmin[Event]):
    list_display = ('title', 'status', 'starts_at', 'venue', 'seats_left')
    list_filter = ('status', 'starts_at')
    search_fields = ('title', 'venue')
    ordering = ('-starts_at',)
    autocomplete_fields = ('organizer',)
    readonly_fields = ('slug', 'all_reservations', 'created_at', 'updated_at')
    inlines = (ReservationInline,)
    actions = ('cancel_events',)

    def get_readonly_fields(self, request: HttpRequest, obj: Event | None = None) -> list[str] | tuple[str, ...]:
        fields = super().get_readonly_fields(request, obj)
        if not self.admin_site.get_model_admin(Reservation).has_view_permission(request):
            # The link goes to the reservation changelist, which would answer 403.
            return [f for f in fields if f != 'all_reservations']
        return fields

    def get_queryset(self, request: HttpRequest) -> QuerySet[Event]:
        # The base class types it as a plain QuerySet; Event's manager returns an EventQuerySet.
        qs = cast('EventQuerySet[Event]', super().get_queryset(request))
        return qs.with_seats_left()

    def save_model(self, request: HttpRequest, obj: Event, form: forms.ModelForm[Event], change: bool) -> None:
        # Read before saving: validating the form has already put the posted values on the event.
        capacity_raised = change and form.cleaned_data['capacity'] > form.initial['capacity']
        super().save_model(request, obj, form, change)
        if capacity_raised:
            # The change form saves in a transaction, so the seats it added and their holds are saved together.
            promote_waitlist(obj)

    @admin.display(description='Seats left', ordering='seats_left')
    def seats_left(self, event: WithAnnotations[Event, SeatsLeft]) -> int:
        return event.seats_left

    @admin.display(description='Reservations')
    def all_reservations(self, event: Event) -> str:
        if event.pk is None:  # the add form
            return self.get_empty_value_display()
        url = reverse('admin:events_reservation_changelist')
        query = urlencode({'event__id__exact': event.pk})
        return format_html('<a href="{}?{}">View all reservations ({})</a>', url, query, event.reservations.count())

    @admin.action(description='Cancel selected events', permissions=['change'])
    def cancel_events(self, request: HttpRequest, queryset: QuerySet[Event]) -> TemplateResponse | None:
        """Cancel the selected events with cancel_event(), as an organizer's cancel does, once the admin confirms.

        The changelist's POST shows a confirmation page, as the delete action does, and the page's POST (with post=yes)
        cancels the events it lists for cancelling. cancel_event() skips drafts, cancelled events and events that have
        ended. When it would skip every selected event there's nothing to confirm, so the changelist says so straight
        away, as it does when there are more to cancel than the confirmation page could post.
        """
        events = list(queryset)
        if request.POST.get('post'):
            self._cancel_events(request, events)
            return None
        cancellable = [event for event in events if is_cancellable(event)]
        if not cancellable:
            self._report_skipped(request, len(events))
            return None
        limit = settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
        # Django answers 400 to a POST with more fields than that, so the page's Yes button would cancel nothing.
        if limit is not None and len(cancellable) + CANCEL_CONFIRMATION_EXTRA_FIELDS > limit:
            message = (
                "Can't cancel %(count)d events at once: the most is %(most)d. Select fewer, for example by filtering "
                'the list.'
            )
            most = limit - CANCEL_CONFIRMATION_EXTRA_FIELDS
            self.message_user(request, message % {'count': len(cancellable), 'most': most}, messages.ERROR)
            return None
        context = {
            **self.admin_site.each_context(request),
            'title': ngettext('Cancel %(count)d event', 'Cancel %(count)d events', len(cancellable))
            % {'count': len(cancellable)},
            'subtitle': None,
            'opts': self.opts,
            'media': self.media,
            'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
            'cancellable': cancellable,
            'skipped': [event for event in events if not is_cancellable(event)],
            'email_count': count_cancellation_emails(cancellable),
        }
        request.current_app = self.admin_site.name
        return TemplateResponse(request, CANCEL_CONFIRMATION_TEMPLATE, context)

    def _cancel_events(self, request: HttpRequest, events: list[Event]) -> None:
        """Cancel each event, with a history entry, and say how many were cancelled, skipped and failed.

        Each event is cancelled in its own transaction, which emails its attendees once it commits. One transaction for
        all of them would keep every selected event locked, and so closed to bookings, until the last one was done.
        """
        cancelled = skipped = failed = 0
        for event in events:
            try:
                # The history entry is saved with the cancel, so neither is saved without the other.
                with transaction.atomic():
                    done = cancel_event(event)
                    if done:
                        self.log_change(request, event, CANCEL_HISTORY_MESSAGE)
            except Event.DoesNotExist:
                # Deleted since the selection was read: there's nothing left to cancel, and the changelist no longer
                # lists it.
                continue
            except Exception:
                # Any error, so it costs only its own event: a 500 page would hide that the events before it are
                # cancelled. Logged with the event's pk, as a record of what to try again.
                logger.exception('Could not cancel event %s.', event.pk)
                failed += 1
                continue
            if done:
                cancelled += 1
            else:
                skipped += 1
        if cancelled:
            message = ngettext(
                'Cancelled %(count)d event. Everyone who had a reservation or a waitlist spot gets an email.',
                'Cancelled %(count)d events. Everyone who had a reservation or a waitlist spot gets an email.',
                cancelled,
            )
            self.message_user(request, message % {'count': cancelled}, messages.SUCCESS)
        if skipped:
            self._report_skipped(request, skipped)
        if failed:
            message = ngettext(
                "Couldn't cancel %(count)d event because of an error, which has been logged. Try again: events that "
                'are already cancelled are skipped.',
                "Couldn't cancel %(count)d events because of errors, which have been logged. Try again: events that "
                'are already cancelled are skipped.',
                failed,
            )
            self.message_user(request, message % {'count': failed}, messages.ERROR)

    def _report_skipped(self, request: HttpRequest, count: int) -> None:
        message = ngettext(
            "Skipped %(count)d event: only published events that haven't ended can be cancelled.",
            "Skipped %(count)d events: only published events that haven't ended can be cancelled.",
            count,
        )
        self.message_user(request, message % {'count': count}, messages.WARNING)


@admin.register(Reservation)
class ReservationAdmin(admin.ModelAdmin[Reservation]):
    list_display = ('user', 'event', 'status', 'created_at', 'expires_at', 'confirmed_at')
    list_select_related = ('user', 'event')
    list_filter = ('status', ('event', EventFilter))
    search_fields = ('user__username', 'user__email', 'event__title')
    ordering = ('-created_at',)
    autocomplete_fields = ('event', 'user')
    readonly_fields = ('created_at',)


@admin.register(WaitlistEntry)
class WaitlistEntryAdmin(admin.ModelAdmin[WaitlistEntry]):
    list_display = ('user', 'event', 'created_at')
    list_select_related = ('user', 'event')
    list_filter = (('event', EventFilter),)
    search_fields = ('user__username', 'user__email', 'event__title')
    autocomplete_fields = ('event', 'user')
    readonly_fields = ('created_at',)
