from typing import Any

from django.db.models import QuerySet
from django.forms import ModelForm
from django.http import HttpRequest, HttpResponse
from django.urls import path
from django.views import View
from django.views.generic import ListView, UpdateView

from events.models import Event, Reservation
from events.permissions import EventOwnerRequiredMixin


class EventTitleView(EventOwnerRequiredMixin, View):
    # Never calls get_object(), so the mixin has to check the owner itself.
    def get(self, request: HttpRequest, slug: str) -> HttpResponse:
        return HttpResponse(self.event.title)


class OpenEventTitleView(EventTitleView):
    def get_event_queryset(self) -> QuerySet[Event]:
        return Event.objects.exclude(status=Event.Status.CANCELLED)


class OpenEventUpdateView(EventOwnerRequiredMixin, UpdateView[Event, ModelForm[Event]]):
    # Narrows its own queryset, which get_object() must still use.
    fields = ['title']
    success_url = '/done/'

    def get_queryset(self) -> QuerySet[Event]:
        return Event.objects.exclude(status=Event.Status.CANCELLED)


class ReservationCountView(EventOwnerRequiredMixin, ListView[Reservation]):
    def get_queryset(self) -> QuerySet[Reservation]:
        return self.event.reservations.all()

    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        return HttpResponse(str(len(context['object_list'])))


urlpatterns = [
    path('events/<slug:slug>/', EventTitleView.as_view(), name='event-title'),
    path('events/<slug:slug>/open/', OpenEventTitleView.as_view(), name='open-event-title'),
    path('events/<slug:slug>/edit/', OpenEventUpdateView.as_view(), name='event-edit'),
    path('events/<slug:slug>/reservations/', ReservationCountView.as_view(), name='event-reservations'),
]
