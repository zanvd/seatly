from typing import TYPE_CHECKING, Any

from django.contrib.auth.decorators import login_not_required
from django.core.paginator import Page, Paginator
from django.db.models import Q, QuerySet
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.views.generic import ListView

from .forms import EventFilterForm
from .models import Event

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
