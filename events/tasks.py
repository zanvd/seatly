# Celery imports the tasks.py of every installed app when the worker starts. The tasks are defined in emails.py, which
# services.py imports to queue them, so this module only imports them for the worker to register.
from .emails import send_event_cancelled_email, send_reservation_confirmed_email, send_waitlist_promoted_email

__all__ = ('send_event_cancelled_email', 'send_reservation_confirmed_email', 'send_waitlist_promoted_email')
