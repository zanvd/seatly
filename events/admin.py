from typing import Final, cast

from django import forms
from django.contrib import admin
from django.db.models import QuerySet
from django.forms.models import BaseInlineFormSet
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import urlencode
from django_stubs_ext import WithAnnotations

from .models import Event, Reservation, WaitlistEntry
from .models.event import EventQuerySet, SeatsLeft

INLINE_RESERVATIONS: Final = 50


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
