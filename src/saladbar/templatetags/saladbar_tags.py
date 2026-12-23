from django import template
from django.http import QueryDict

from saladbar.conf import get_base_template

register = template.Library()


@register.simple_tag
def saladbar_base_template():
    """Return the configured base template path for use in {% extends %}."""
    return get_base_template()


@register.simple_tag(takes_context=True)
def query_replace(context, **kwargs):
    """Return the current query string with selected keys replaced or removed."""
    request = context.get("request")
    params = request.GET.copy() if request else QueryDict("", mutable=True)
    for key, value in kwargs.items():
        if value is None or value == "":
            params.pop(key, None)
        else:
            params[key] = value
    params.pop("page", None)
    encoded = params.urlencode()
    return f"?{encoded}" if encoded else "?"
