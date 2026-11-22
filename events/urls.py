from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import api, views

router = SimpleRouter()
router.register('events', api.EventViewSet, basename='event')

app_name = 'events'

urlpatterns = [
    # Read-only JSON: /api/events/ and /api/events/<slug>/, named events:api:event-list and events:api:event-detail.
    path('api/', include((router.urls, 'api'))),
    path('', views.EventListView.as_view(), name='event_list'),
    # Before the event page's pattern, which matches it too. 'new' is a reserved slug, so no event has this URL.
    path('events/new/', views.EventCreateView.as_view(), name='event_create'),
    path('events/<slug:slug>/', views.EventDetailView.as_view(), name='event_detail'),
    path('events/<slug:slug>/seats/', views.EventSeatsView.as_view(), name='event_seats'),
    path('events/<slug:slug>/edit/', views.EventUpdateView.as_view(), name='event_edit'),
    path('events/<slug:slug>/publish/', views.EventPublishView.as_view(), name='event_publish'),
    path('events/<slug:slug>/cancel/', views.EventCancelView.as_view(), name='event_cancel'),
    path('events/<slug:slug>/reserve/', views.EventReserveView.as_view(), name='event_reserve'),
    path('events/<slug:slug>/waitlist/', views.EventWaitlistView.as_view(), name='event_waitlist'),
    path('reservations/<int:pk>/confirm/', views.ReservationConfirmView.as_view(), name='reservation_confirm'),
    path('reservations/<int:pk>/cancel/', views.ReservationCancelView.as_view(), name='reservation_cancel'),
    path('reservations/<int:pk>/calendar.ics', views.ReservationCalendarView.as_view(), name='reservation_calendar'),
    path('me/reservations/', views.MyReservationsView.as_view(), name='my_reservations'),
    path('dashboard/', views.DashboardView.as_view(), name='dashboard'),
    path('dashboard/<slug:slug>/attendees.csv', views.EventAttendeesCsvView.as_view(), name='event_attendees_csv'),
]
