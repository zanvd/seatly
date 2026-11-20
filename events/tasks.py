from celery import shared_task

# Celery imports the tasks.py of every installed app when the worker starts. The email tasks are defined in emails.py,
# which services.py imports to queue them, so this module only imports them for the worker to register.
from .emails import send_event_cancelled_email, send_reservation_confirmed_email, send_waitlist_promoted_email
from .services import expire_overdue_holds

__all__ = (
    'expire_holds',
    'send_event_cancelled_email',
    'send_reservation_confirmed_email',
    'send_waitlist_promoted_email',
)


@shared_task(ignore_result=True)
def expire_holds() -> None:
    """Expire the holds past their expires_at and promote their events' waitlists. Celery Beat runs it every minute."""
    expire_overdue_holds()
