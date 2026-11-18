from typing import Final

from django.conf import settings
from django.db import models

WAITLIST_UNIQUE_CONSTRAINT: Final = 'waitlist_entry_unique'


class WaitlistEntry(models.Model):
    event = models.ForeignKey(
        'events.Event',
        on_delete=models.CASCADE,
        related_name='waitlist_entries',
        db_index=False,  # the (event, user) unique index starts with event_id
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='waitlist_entries')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']
        constraints = [
            models.UniqueConstraint(
                fields=['event', 'user'],
                name=WAITLIST_UNIQUE_CONSTRAINT,
                violation_error_message='This user is already on the waitlist for this event.',
            ),
        ]
        verbose_name_plural = 'waitlist entries'

    def __str__(self) -> str:
        return f'{self.user} - {self.event}'
