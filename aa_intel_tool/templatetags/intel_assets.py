"""Render Intel Tool bundles with either version of django-sri used by Auth."""

# Third Party
import sri

# Django
from django import template
from django.conf import settings
from django.forms.utils import flatatt
from django.templatetags.static import static
from django.utils.html import format_html

register = template.Library()


@register.simple_tag
def intel_static(path: str) -> str:
    """Keep the manifest URL and integrity hash tied to the same static file."""
    attrs = {}
    if getattr(settings, "USE_SRI", not settings.DEBUG):
        # django-sri 1.0 renamed the Python API and removed the sri_static tag.
        if hasattr(sri, "get_sri_of_static"):
            attrs["integrity"] = sri.get_sri_of_static(path)
        else:
            attrs["integrity"] = sri.calculate_integrity_of_static(path)
        attrs["crossorigin"] = "anonymous"

    if path.endswith(".css"):
        return format_html(
            '<link rel="stylesheet" href="{}"{}>', static(path), flatatt(attrs)
        )
    return format_html('<script src="{}"{}></script>', static(path), flatatt(attrs))
