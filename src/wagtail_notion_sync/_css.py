"""CSS for the optional Notion colour palette (RICH_TEXT_COLORS["COLORS"])."""

from wagtail_notion_sync._conf import ALL_COLORS, get_settings


def color_css() -> str:
    """CSS rules mapping each colour class to its hex value, or "".

    Values were validated as hex colours and class names as CSS identifiers
    when the settings were read, so the result is safe to inline.
    """
    colors = get_settings().rich_text_colors
    rules = []
    for color in ALL_COLORS:
        value = colors.colors.get(color)
        if not value:
            continue
        prop = "background-color" if color.endswith("_background") else "color"
        rules.append(f".{colors.class_name(color)}{{{prop}:{value}}}")
    return "".join(rules)
