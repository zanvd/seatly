import os

from celery import Celery, Task

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('config')

# Read every CELERY_-prefixed Django setting: CELERY_BROKER_URL is broker_url.
app.config_from_object('django.conf:settings', namespace='CELERY')

# Find the tasks.py module of every installed app.
app.autodiscover_tasks()


@app.task(bind=True, ignore_result=True)
def debug_task(self: Task[[], None]) -> None:
    print(f'Request: {self.request!r}')
