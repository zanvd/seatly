import pytest
from django.test import RequestFactory
from django.views.debug import get_default_exception_reporter_filter
from pytest_django import Settings


@pytest.mark.parametrize(
    'name',
    [
        'REDIS_URL',
        # Its LOCATION is the Redis URL.
        'CACHES',
        'CELERY_BROKER_URL',
        'CELERY_RESULT_BACKEND',
        # Still what Django hides.
        'SECRET_KEY',
    ],
)
def test_error_reports_hide_the_setting(name: str) -> None:
    report_filter = get_default_exception_reporter_filter()

    assert report_filter.get_safe_settings()[name] == report_filter.cleansed_substitute


def test_error_reports_show_other_settings(settings: Settings) -> None:
    # The filter doesn't hide everything.
    assert get_default_exception_reporter_filter().get_safe_settings()['TIME_ZONE'] == settings.TIME_ZONE


@pytest.mark.parametrize(
    ('name', 'url'),
    [
        ('REDIS_URL', 'redis://:redis-password@redis:6379/0'),
        ('DATABASE_URL', 'postgres://seatly:db-password@db:5432/seatly'),
    ],
)
def test_error_reports_hide_the_url_in_the_request_environment(rf: RequestFactory, name: str, url: str) -> None:
    request = rf.get('/')
    # As runserver puts the environment in request.META.
    request.META[name] = url
    report_filter = get_default_exception_reporter_filter()

    assert report_filter.get_safe_request_meta(request)[name] == report_filter.cleansed_substitute
