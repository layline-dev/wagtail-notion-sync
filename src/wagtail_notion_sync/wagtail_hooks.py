"""Wagtail hooks: text colour features and editor CSS, admin views."""

from typing import Any

from django.utils.safestring import SafeString, mark_safe
from wagtail import hooks
from wagtail.admin.rich_text.converters.html_to_contentstate import (
    InlineStyleElementHandler,
)
from wagtail.admin.rich_text.editors.draftail.features import InlineStyleFeature

from wagtail_notion_sync._admin import ImportConfigViewSet, RunViewSet
from wagtail_notion_sync._conf import ALL_COLORS, get_settings
from wagtail_notion_sync._css import color_css


def _style_type(feature: str) -> str:
    return feature.upper().replace("-", "_")


@hooks.register("register_rich_text_features")
def register_color_features(features: Any) -> None:
    """One inline style per Notion colour, stored as a classed span.

    Registered whatever the import mode, so a field that lists the features
    keeps working if the mode changes. Only the classed span is stored; the
    hex palette lives in CSS.
    """
    colors = get_settings().rich_text_colors
    for color in ALL_COLORS:
        name = colors.feature_name(color)
        css_class = colors.class_name(color)
        style_type = _style_type(name)
        label = color.replace("_background", " background")
        features.register_editor_plugin(
            "draftail",
            name,
            InlineStyleFeature(
                {
                    "type": style_type,
                    "label": label[:2].upper(),
                    "description": f"Notion {label}",
                }
            ),
        )
        features.register_converter_rule(
            "contentstate",
            name,
            {
                "from_database_format": {
                    f'span[class="{css_class}"]': InlineStyleElementHandler(style_type)
                },
                "to_database_format": {
                    "style_map": {
                        style_type: {"element": "span", "props": {"class": css_class}}
                    }
                },
            },
        )


@hooks.register("insert_editor_css")
def editor_color_css() -> SafeString:
    css = color_css()
    if not css:
        return mark_safe("")  # noqa: S308 (empty string)
    return mark_safe(f"<style>{css}</style>")  # noqa: S308 (built from validated hex)


@hooks.register("register_admin_viewset")
def register_viewsets() -> list[Any]:
    return [ImportConfigViewSet(), RunViewSet()]
