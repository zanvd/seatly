from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils.translation import gettext_lazy as _


class User(AbstractUser):
    email = models.EmailField(_('email address'))

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower('email'),
                name='user_email_ci_unique',
                condition=~Q(email=''),
                violation_error_message='A user with that email already exists.',
            )
        ]
