"""``{% load wagtail_notion_sync %}{% notion_color_css %}``."""

from django import template
from django.utils.html import format_html
from django.utils.safestring import SafeString, mark_safe

from wagtail_notion_sync._css import color_css

register = template.Library()


@register.simple_tag
def notion_color_css() -> SafeString:
    """A <style> block for the configured Notion colour palette, if any."""
    css = color_css()
    if not css:
        return mark_safe("")  # noqa: S308 (empty string)
    # color_css() is built only from validated class names and hex values.
    return format_html("<style>{}</style>", mark_safe(css))  # noqa: S308
