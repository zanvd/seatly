from django.urls import path
from django.views.generic import TemplateView

app_name = 'events'

urlpatterns = [
    # A placeholder until the event list task replaces it with the real list view; keep the URL name.
    path('', TemplateView.as_view(template_name='events/event_list.html'), name='event_list'),
]
