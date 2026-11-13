from django.http import HttpRequest, HttpResponse
from django.urls import path
from django.views import View

from accounts.mixins import OrganizerRequiredMixin


class OrganizersOnlyView(OrganizerRequiredMixin, View):
    def get(self, request: HttpRequest) -> HttpResponse:
        return HttpResponse('ok')


urlpatterns = [
    path('organizers-only/', OrganizersOnlyView.as_view(), name='organizers-only'),
]
