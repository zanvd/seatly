from .settings import *  # noqa: F403

PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

# Run tasks in the calling process and raise what they raise, so that a failing task fails the test.
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

# Cache nothing, so no test needs Redis and none sees what another cached. A test of the cache asks for the
# memory_cache fixture (tests/events/conftest.py).
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.dummy.DummyCache'}}

# Tests don't run collectstatic, so keep the manifest storage out of them, whatever DEBUG is.
STORAGES = {
    **STORAGES,  # noqa: F405
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}
