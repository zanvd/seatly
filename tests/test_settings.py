import os
import runpy
from pathlib import Path
from unittest import mock

from django.conf import settings

BASE_DIR = Path(settings.BASE_DIR)


def test_seat_hold_minutes_comes_from_the_environment() -> None:
    # Such as 1 for the definition-of-done check. patch.dict() restores whatever reading .env adds, too.
    with mock.patch.dict(os.environ, {'SEAT_HOLD_MINUTES': '1'}):
        namespace = runpy.run_path(str(BASE_DIR / 'config' / 'settings.py'))

    assert namespace['SEAT_HOLD_MINUTES'] == 1


def test_env_example_holds_seats_for_10_minutes() -> None:
    assert 'SEAT_HOLD_MINUTES=10' in (BASE_DIR / '.env.example').read_text().splitlines()
