from django.core.exceptions import DisallowedHost
from django.http import HttpRequest
from django.templatetags.static import static


def og_image(request: HttpRequest) -> dict[str, str]:
    """The Open Graph image's URL, which must be absolute, on this request's host.

    Empty for a Host outside ALLOWED_HOSTS: the 400 page for a bad Host renders with that request, and get_host() would
    raise again and turn the 400 into a 500.
    """
    try:
        return {'og_image_url': request.build_absolute_uri(static('brand/og-image.png'))}
    except DisallowedHost:
        return {'og_image_url': ''}
