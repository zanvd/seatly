import json
import re
import tomllib
from pathlib import Path
from typing import cast

from django.conf import settings
from django.core.management import call_command
from django.templatetags.static import static
from pytest_django.fixtures import Settings

from tests.test_settings import run_settings

BASE_DIR = Path(settings.BASE_DIR)

MANIFEST_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'


def test_whitenoise_follows_security_middleware_with_debug_off() -> None:
    middleware = cast(list[str], run_settings({'DEBUG': 'False'})['MIDDLEWARE'])

    assert middleware.index('whitenoise.middleware.WhiteNoiseMiddleware') == (
        middleware.index('django.middleware.security.SecurityMiddleware') + 1
    )


def test_whitenoise_is_off_with_debug_on() -> None:
    assert 'whitenoise.middleware.WhiteNoiseMiddleware' not in run_settings({'DEBUG': 'True'})['MIDDLEWARE']  # type: ignore[operator]


def test_static_files_use_the_manifest_storage_with_debug_off() -> None:
    namespace = run_settings({'DEBUG': 'False'})

    assert namespace['STORAGES']['staticfiles']['BACKEND'] == MANIFEST_STORAGE  # type: ignore[index]


def test_static_files_use_the_plain_storage_with_debug_on() -> None:
    namespace = run_settings({'DEBUG': 'True'})

    assert namespace['STORAGES']['staticfiles']['BACKEND'] == (  # type: ignore[index]
        'django.contrib.staticfiles.storage.StaticFilesStorage'
    )


def test_static_root_is_staticfiles_under_the_project() -> None:
    assert run_settings({})['STATIC_ROOT'] == BASE_DIR / 'staticfiles'


def test_gunicorn_and_whitenoise_are_runtime_dependencies() -> None:
    dependencies = tomllib.loads((BASE_DIR / 'pyproject.toml').read_text())['project']['dependencies']
    names = {re.split(r'[<>=\[]', dependency)[0] for dependency in dependencies}

    assert {'gunicorn', 'whitenoise', 'django-stubs-ext'} <= names


def test_prod_image_installs_runtime_dependencies_only() -> None:
    dockerfile = (BASE_DIR / 'Dockerfile').read_text()
    prod = dockerfile.split('AS prod')[1].split('AS dev')[0]

    assert 'uv sync --locked --no-install-project --no-default-groups' in prod
    assert '--no-dev' not in prod
    assert 'collectstatic --noinput' in prod
    assert 'gunicorn' in prod
    assert 'runserver' not in prod


def test_dev_image_stays_the_default_target() -> None:
    stages = re.findall(r'^FROM .* AS (\w+)$', (BASE_DIR / 'Dockerfile').read_text(), flags=re.MULTILINE)

    assert stages[-1] == 'dev'


def test_prod_compose_runs_gunicorn_from_the_prod_image_with_debug_off() -> None:
    compose = (BASE_DIR / 'compose.prod.yaml').read_text()

    assert 'target: prod' in compose
    assert 'DEBUG: "False"' in compose
    assert 'gunicorn config.wsgi:application' in compose
    assert 'runserver' not in compose
    assert 'volumes: !reset []' in compose


def test_collectstatic_gathers_the_brand_assets_and_manifest(tmp_path: Path, settings: Settings) -> None:
    settings.STATIC_ROOT = tmp_path
    settings.STORAGES = {
        **settings.STORAGES,
        'staticfiles': {'BACKEND': MANIFEST_STORAGE},
    }

    call_command('collectstatic', '--noinput', verbosity=0)

    # The web manifest and the icons it lists are served under the names the manifest gives.
    webmanifest = json.loads((tmp_path / 'brand' / 'site.webmanifest').read_text())
    for icon in webmanifest['icons']:
        assert (tmp_path / icon['src'].removeprefix('/static/')).is_file()
    assert (tmp_path / 'brand' / 'favicon.ico').is_file()
    # {% static %} resolves to a hashed name that exists.
    hashed = static('brand/site.webmanifest').removeprefix(settings.STATIC_URL)
    assert hashed != 'brand/site.webmanifest'
    assert (tmp_path / hashed).is_file()
