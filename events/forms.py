from django import forms


class EventFilterForm(forms.Form):
    q = forms.CharField(required=False, label='Search', widget=forms.SearchInput)
    has_seats = forms.BooleanField(required=False, label='Only events with seats left')
