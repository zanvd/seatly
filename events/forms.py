from datetime import datetime
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.functional import cached_property

from .models import Event, Reservation
from .models.event import EDITABLE_STATUSES


class EventFilterForm(forms.Form):
    q = forms.CharField(required=False, label='Search', widget=forms.SearchInput)
    has_seats = forms.BooleanField(required=False, label='Only events with seats left')


class DateTimeLocalInput(forms.DateTimeInput):
    """The browser's date and time picker. It needs local time with a T, and DateTimeField parses it as ISO 8601."""

    input_type = 'datetime-local'

    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        super().__init__(attrs, format='%Y-%m-%dT%H:%M')


class EventForm(forms.ModelForm[Event]):
    """An organizer's event. The view sets the organizer and the model generates the slug, so neither is a field.

    Each check reports on its field, so the model's matching constraints, which would report on the whole form, are
    skipped: a ModelForm leaves out constraints on fields that already have errors.
    """

    capacity = forms.IntegerField(min_value=1)
    status = forms.ChoiceField(
        choices=[(status.value, status.label) for status in EDITABLE_STATUSES],
        # Declaring the field loses the model field's default, which a new event's form would show.
        initial=Event.Status.DRAFT,
    )

    class Meta:
        model = Event
        fields = ('title', 'description', 'venue', 'starts_at', 'ends_at', 'capacity', 'status')
        widgets = {'starts_at': DateTimeLocalInput, 'ends_at': DateTimeLocalInput}

    @cached_property
    def _seats_taken(self) -> int:
        # Read once for both checks that need it, while the edit view holds the event's lock.
        return Reservation.objects.active().filter(event=self.instance).count()

    def _keep_stored_seconds(self, name: str) -> datetime:
        """The posted time, or the stored one when the posted time is the stored one to the minute.

        The picker works to the minute, so without this, saving the form would drop the seconds of a time it didn't
        change, such as one set in the admin.
        """
        posted: datetime = self.cleaned_data[name]
        if not self.instance._state.adding:
            stored: datetime = getattr(self.instance, name)
            if posted == stored.replace(second=0, microsecond=0):
                return stored
        return posted

    def clean_starts_at(self) -> datetime:
        starts_at = self._keep_stored_seconds('starts_at')
        # Only a new event: an existing one can still be edited once it has started.
        if self.instance._state.adding and starts_at <= timezone.now():
            raise ValidationError('The event must start in the future.', code='not_in_future')
        return starts_at

    def clean_ends_at(self) -> datetime:
        return self._keep_stored_seconds('ends_at')

    def clean_capacity(self) -> int:
        capacity: int = self.cleaned_data['capacity']
        # Only a lowered capacity is checked, so an event that's already over capacity, such as after bookings in the
        # admin, can still have its other details edited.
        if self.instance._state.adding or capacity >= self.instance.capacity:
            return capacity
        if capacity < self._seats_taken:
            raise ValidationError(
                "Capacity can't be lowered below the seats already held or confirmed (%(taken)d).",
                code='below_seats_taken',
                params={'taken': self._seats_taken},
            )
        return capacity

    def clean_status(self) -> str:
        status: str = self.cleaned_data['status']
        # A draft's page is only for its owner, so its attendees would lose the event while their seats still count.
        going_back_to_draft = status == Event.Status.DRAFT and self.instance.status == Event.Status.PUBLISHED
        if going_back_to_draft and not self.instance._state.adding and self._seats_taken:
            raise ValidationError(
                "A published event can't go back to draft while seats are held or confirmed (%(taken)d).",
                code='seats_taken',
                params={'taken': self._seats_taken},
            )
        return status

    def clean(self) -> dict[str, Any]:
        super().clean()
        starts_at = self.cleaned_data.get('starts_at')
        ends_at = self.cleaned_data.get('ends_at')
        if starts_at and ends_at and ends_at <= starts_at:
            self.add_error('ends_at', ValidationError('The event must end after it starts.', code='not_after_start'))
        return self.cleaned_data
