import sys
from collections.abc import Iterator

import pytest
from celery import shared_task
from pytest_django import Settings

from config import celery_app
from config.celery import debug_task


@shared_task
def add(x: int, y: int) -> int:
    return x + y


@shared_task
def fail() -> None:
    raise RuntimeError('the task failed')


@pytest.fixture
def forget_taskapp_tasks() -> Iterator[None]:
    """Forget the tasks module of tests.taskapp and its task, before the test and after it.

    Before, so that only autodiscovery can bring the task back. After, so that no task of an app the test installed
    stays behind.
    """

    def forget() -> None:
        sys.modules.pop('tests.taskapp.tasks', None)
        celery_app.tasks.pop('tests.taskapp.tasks.ping', None)

    forget()
    yield
    forget()


def test_celery_app_reads_the_django_settings(settings: Settings) -> None:
    assert celery_app.main == 'config'
    assert celery_app.conf.broker_url == settings.CELERY_BROKER_URL
    assert celery_app.conf.result_backend == settings.CELERY_RESULT_BACKEND


@pytest.mark.usefixtures('forget_taskapp_tasks')
def test_celery_app_finds_the_tasks_of_installed_apps(settings: Settings) -> None:
    settings.INSTALLED_APPS = [*settings.INSTALLED_APPS, 'tests.taskapp']

    # As the worker does when it starts.
    celery_app.loader.import_default_modules()

    assert 'tests.taskapp.tasks.ping' in celery_app.tasks


def test_queued_task_runs_in_the_test() -> None:
    assert add.delay(2, 3).get() == 5


def test_failing_task_fails_the_test() -> None:
    with pytest.raises(RuntimeError, match='the task failed'):
        fail.delay()


def test_debug_task_prints_its_request(capsys: pytest.CaptureFixture[str]) -> None:
    debug_task.delay()

    assert "'task': 'config.celery.debug_task'" in capsys.readouterr().out
