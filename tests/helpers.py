import pytest
from django.db import IntegrityError
from psycopg.errors import CheckViolation, UniqueViolation

# Django's own message for AbstractUser.username clashes.
USERNAME_TAKEN_MESSAGE = 'A user with that username already exists.'


def violated_constraint(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    cause = exc_info.value.__cause__
    assert isinstance(cause, CheckViolation | UniqueViolation)
    return cause.diag.constraint_name
