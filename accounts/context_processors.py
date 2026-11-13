from django.http import HttpRequest

from .roles import is_organizer


def roles(request: HttpRequest) -> dict[str, bool]:
    # A page rendered before AuthenticationMiddleware runs has no request.user, such as the 400 page for a bad Host.
    if not hasattr(request, 'user'):
        return {'is_organizer': False}
    return {'is_organizer': is_organizer(request.user)}
