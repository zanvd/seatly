import re

from django.views import debug


class SafeExceptionReporterFilter(debug.SafeExceptionReporterFilter):
    """Django's filter, which also hides the Redis and database URLs on error pages and in error emails.

    A password is a part of its URL, and Django hides only names such as PASSWORD or SECRET_KEY. CACHES is hidden whole,
    as the Redis URL is its LOCATION. The names match in request.META too, where runserver puts the environment,
    DATABASE_URL among it.
    """

    hidden_settings = re.compile(
        f'{debug.SafeExceptionReporterFilter.hidden_settings.pattern}'
        '|REDIS_URL|BROKER_URL|RESULT_BACKEND|DATABASE_URL|CACHES',
        flags=re.IGNORECASE,
    )
