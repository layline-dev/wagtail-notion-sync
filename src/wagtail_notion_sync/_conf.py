"""Reads and validates the WAGTAIL_NOTION_SYNC setting."""

import math
import re
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured

import wagtail_notion_sync

NOTION_COLORS = (
    "gray",
    "brown",
    "orange",
    "yellow",
    "green",
    "blue",
    "purple",
    "pink",
    "red",
)
# Every colour a Notion rich-text annotation can carry, other than "default".
ALL_COLORS = NOTION_COLORS + tuple(f"{color}_background" for color in NOTION_COLORS)

COLOR_MODES = ("drop", "class")
DISPATCH_CHOICES = ("command", "celery")

DEFAULTS: dict[str, Any] = {
    "NOTION_TARGET": "default",
    "DISPATCH": "command",
    "RUN_LEASE_SECONDS": 300,
    "PREVIEW_VALID_SECONDS": 3600,
    "MAX_PAGES_PER_RUN": 200,
    "LOG_MAX_BYTES": 200_000,
    "IMAGE_USER_AGENT": None,
    "IMAGE_MAX_BYTES": 20 * 1024 * 1024,
    "IMAGE_TIMEOUT_SECONDS": 30,
    "IMAGE_COLLECTION": None,
    "RICH_TEXT_COLORS": {},
}

COLOR_DEFAULTS: dict[str, Any] = {
    "MODE": "drop",
    "CLASS_PREFIX": "notion-",
    "COLORS": {},
}

POSITIVE_INTEGERS = (
    "RUN_LEASE_SECONDS",
    "PREVIEW_VALID_SECONDS",
    "MAX_PAGES_PER_RUN",
    "LOG_MAX_BYTES",
    "IMAGE_MAX_BYTES",
)
POSITIVE_NUMBERS = ("IMAGE_TIMEOUT_SECONDS",)

CSS_IDENTIFIER = re.compile(r"^-?[A-Za-z_][A-Za-z0-9_-]*$")
HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


@dataclass(frozen=True)
class RichTextColors:
    """How Notion text colours are imported (see "Text colours" in the README)."""

    mode: str = "drop"
    class_prefix: str = "notion-"
    colors: dict[str, str] = field(default_factory=dict)

    def class_name(self, color: str) -> str:
        """The CSS class for a Notion colour, e.g. ``notion-red-background``."""
        return self.class_prefix + color.replace("_", "-")

    def feature_name(self, color: str) -> str:
        """The rich-text feature name registered for a Notion colour."""
        return self.class_name(color)


@dataclass(frozen=True)
class Settings:
    notion_target: str
    dispatch: str
    run_lease_seconds: int
    preview_valid_seconds: int
    max_pages_per_run: int
    log_max_bytes: int
    image_user_agent: str
    image_max_bytes: int
    image_timeout_seconds: float
    image_collection: str | None
    rich_text_colors: RichTextColors


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _setting(key: str) -> str:
    return f"WAGTAIL_NOTION_SYNC[{key!r}]"


def _parse_colors(raw: object) -> RichTextColors:
    where = _setting("RICH_TEXT_COLORS")
    if not isinstance(raw, dict):
        raise ImproperlyConfigured(f"{where} must be a dict.")
    unknown = sorted(set(raw) - set(COLOR_DEFAULTS))
    if unknown:
        raise ImproperlyConfigured(f"{where} has unknown keys: {', '.join(unknown)}.")
    merged = {**COLOR_DEFAULTS, **raw}
    if merged["MODE"] not in COLOR_MODES:
        raise ImproperlyConfigured(
            f"{where}['MODE'] must be one of {', '.join(COLOR_MODES)}; "
            f"got {merged['MODE']!r}."
        )
    prefix = merged["CLASS_PREFIX"]
    if not isinstance(prefix, str) or not CSS_IDENTIFIER.match(prefix + "x"):
        raise ImproperlyConfigured(
            f"{where}['CLASS_PREFIX'] must start a valid CSS class name; "
            f"got {prefix!r}."
        )
    colors = merged["COLORS"]
    if not isinstance(colors, dict):
        raise ImproperlyConfigured(f"{where}['COLORS'] must be a dict.")
    for name, value in colors.items():
        if name not in ALL_COLORS:
            raise ImproperlyConfigured(
                f"{where}['COLORS'] has an unknown colour {name!r}. "
                f"Known colours: {', '.join(ALL_COLORS)}."
            )
        if not isinstance(value, str) or not HEX_COLOR.match(value):
            raise ImproperlyConfigured(
                f"{where}['COLORS'][{name!r}] must be a hex colour such as "
                f"'#d44c47'; got {value!r}."
            )
    return RichTextColors(mode=merged["MODE"], class_prefix=prefix, colors=dict(colors))


def get_settings() -> Settings:
    """Return the validated WAGTAIL_NOTION_SYNC setting with defaults filled in."""
    raw = getattr(django_settings, "WAGTAIL_NOTION_SYNC", {})
    if not isinstance(raw, dict):
        raise ImproperlyConfigured("WAGTAIL_NOTION_SYNC must be a dict.")
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise ImproperlyConfigured(
            f"WAGTAIL_NOTION_SYNC has unknown keys: {', '.join(unknown)}."
        )
    merged = {**DEFAULTS, **raw}

    target = merged["NOTION_TARGET"]
    if not isinstance(target, str) or not target:
        raise ImproperlyConfigured(
            f"{_setting('NOTION_TARGET')} must be a non-empty string."
        )
    if merged["DISPATCH"] not in DISPATCH_CHOICES:
        raise ImproperlyConfigured(
            f"{_setting('DISPATCH')} must be one of {', '.join(DISPATCH_CHOICES)}; "
            f"got {merged['DISPATCH']!r}."
        )
    for key in POSITIVE_INTEGERS:
        if not _is_int(merged[key]) or merged[key] < 1:
            raise ImproperlyConfigured(f"{_setting(key)} must be a positive integer.")
    for key in POSITIVE_NUMBERS:
        value = merged[key]
        if (
            not isinstance(value, int | float)
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ImproperlyConfigured(f"{_setting(key)} must be a positive number.")
    user_agent = merged["IMAGE_USER_AGENT"]
    if user_agent is None:
        user_agent = f"wagtail-notion-sync/{wagtail_notion_sync.__version__}"
    elif not isinstance(user_agent, str) or not user_agent.strip():
        raise ImproperlyConfigured(
            f"{_setting('IMAGE_USER_AGENT')} must be a non-empty string or None."
        )
    collection = merged["IMAGE_COLLECTION"]
    if collection is not None and (not isinstance(collection, str) or not collection):
        raise ImproperlyConfigured(
            f"{_setting('IMAGE_COLLECTION')} must be a collection name or None."
        )

    return Settings(
        notion_target=target,
        dispatch=merged["DISPATCH"],
        run_lease_seconds=merged["RUN_LEASE_SECONDS"],
        preview_valid_seconds=merged["PREVIEW_VALID_SECONDS"],
        max_pages_per_run=merged["MAX_PAGES_PER_RUN"],
        log_max_bytes=merged["LOG_MAX_BYTES"],
        image_user_agent=user_agent,
        image_max_bytes=merged["IMAGE_MAX_BYTES"],
        image_timeout_seconds=float(merged["IMAGE_TIMEOUT_SECONDS"]),
        image_collection=collection,
        rich_text_colors=_parse_colors(merged["RICH_TEXT_COLORS"]),
    )
