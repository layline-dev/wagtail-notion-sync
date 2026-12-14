"""System checks (see "System checks" in the README)."""

import importlib.util
from datetime import timedelta
from typing import Any

from django.apps import apps
from django.core.checks import CheckMessage, Error, Tags, Warning, register
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.utils import timezone

from wagtail_notion_sync._conf import ALL_COLORS, Settings, get_settings
from wagtail_notion_sync._importer import registered


def _settings(messages: list[CheckMessage]) -> Settings | None:
    try:
        return get_settings()
    except ImproperlyConfigured as error:
        messages.append(
            Error(str(error), id="wagtail_notion_sync.E001", obj="WAGTAIL_NOTION_SYNC")
        )
        return None


def _targets() -> dict[str, Any] | None:
    try:
        from notion_sync.conf import get_settings as ns_settings  # noqa: PLC0415

        return dict(ns_settings().targets)
    except ImproperlyConfigured:
        # django-notion-sync reports its own settings errors.
        return None


@register()
def check_settings(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    messages: list[CheckMessage] = []
    # E001 first, so a missing notion_sync (E006) does not hide it.
    settings = _settings(messages)
    if not apps.is_installed("notion_sync"):
        messages.append(
            Error(
                "wagtail_notion_sync needs 'notion_sync' in INSTALLED_APPS.",
                hint="Add 'notion_sync' (django-notion-sync) before it.",
                id="wagtail_notion_sync.E006",
            )
        )
        return messages
    if settings is None:
        return messages
    targets = _targets()
    if targets is not None and settings.notion_target not in targets:
        messages.append(
            Error(
                f"NOTION_TARGET {settings.notion_target!r} is not a "
                "NOTION_SYNC['TARGETS'] entry.",
                id="wagtail_notion_sync.E003",
            )
        )
    if settings.dispatch == "celery" and importlib.util.find_spec("celery") is None:
        messages.append(
            Error(
                'DISPATCH is "celery", but Celery is not installed.',
                hint='Install wagtail-notion-sync[celery], or use "command".',
                id="wagtail_notion_sync.E004",
            )
        )
    return messages


@register()
def check_importers(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    messages: list[CheckMessage] = []
    for importer in registered():
        for problem in importer.validate():
            messages.append(
                Error(
                    f"Importer {importer.key!r} ({type(importer).__qualname__}) "
                    f"{problem}.",
                    obj=type(importer),
                    id="wagtail_notion_sync.E002",
                )
            )
    messages.extend(_mapping_conflicts())
    messages.extend(_color_targets())
    return messages


def _mapping_conflicts() -> list[CheckMessage]:
    """A page model synced inbound by django-notion-sync writes the live row."""
    try:
        from notion_sync.mapping import registered as ns_registered  # noqa: PLC0415
        from wagtail.models import Page  # noqa: PLC0415
    except ImportError:  # pragma: no cover (E006 covers a missing package)
        return []
    out: list[CheckMessage] = []
    for mapping in ns_registered():
        model = mapping.model
        if isinstance(model, type) and issubclass(model, Page) and mapping.inbound:
            out.append(
                Error(
                    f"{model.__name__} is a Wagtail page with a django-notion-sync "
                    "mapping that writes Notion edits to it (In fields).",
                    hint="Inbound sync saves the live page row and bypasses "
                    "revisions. Import pages with wagtail-notion-sync instead.",
                    obj=model,
                    id="wagtail_notion_sync.E005",
                )
            )
    return out


def _color_targets() -> list[CheckMessage]:
    try:
        settings = get_settings()
    except ImproperlyConfigured:
        return []
    colors = settings.rich_text_colors
    if colors.mode != "class":
        return []
    names = {colors.feature_name(c) for c in ALL_COLORS}
    for importer in registered():
        for features in _rich_text_features(importer):
            if names & set(features or ()):
                return []
    return [
        Warning(
            'RICH_TEXT_COLORS["MODE"] is "class", but no imported rich-text '
            "field or block enables a colour feature, so every colour is dropped.",
            hint="Add wagtail_notion_sync.body.color_features() to the features "
            "of the fields that should keep colours.",
            id="wagtail_notion_sync.W003",
        )
    ]


def _rich_text_features(importer: Any) -> list[Any]:
    from wagtail import blocks  # noqa: PLC0415
    from wagtail.fields import RichTextField, StreamField  # noqa: PLC0415

    model = importer.page_model
    out: list[Any] = []

    def visit(block: Any) -> None:
        if isinstance(block, blocks.RichTextBlock):
            out.append(block.features)
        elif isinstance(block, blocks.ListBlock):
            visit(block.child_block)
        elif isinstance(block, blocks.StructBlock | blocks.StreamBlock):
            for child in block.child_blocks.values():
                visit(child)

    if model is None:
        return out
    for name in importer.owned_fields():
        try:
            field = model._meta.get_field(name)
        except Exception:  # noqa: BLE001, S112 (E002 reports it)
            continue
        if isinstance(field, RichTextField):
            out.append(field.features)
        elif isinstance(field, StreamField):
            visit(field.stream_block)
    return out


@register(Tags.database)
def check_configs(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    from wagtail_notion_sync.models import ImportConfig  # noqa: PLC0415

    keys = {importer.key for importer in registered()}
    targets = _targets()
    messages: list[CheckMessage] = []
    try:
        configs = list(ImportConfig.objects.all())
    except DatabaseError:
        return messages
    for config in configs:
        if config.importer_key not in keys:
            messages.append(
                Warning(
                    f"Notion import config {config.name!r} uses importer "
                    f"{config.importer_key!r}, which is not registered.",
                    obj=config,
                    id="wagtail_notion_sync.W001",
                )
            )
        if (
            targets is not None
            and config.notion_target
            and config.notion_target not in targets
        ):
            messages.append(
                Error(
                    f"Notion import config {config.name!r} uses target "
                    f"{config.notion_target!r}, which is not in "
                    "NOTION_SYNC['TARGETS'].",
                    obj=config,
                    id="wagtail_notion_sync.E003",
                )
            )
    return messages


@register(Tags.database, deploy=True)
def check_queue(app_configs: Any = None, **kwargs: Any) -> list[CheckMessage]:
    from wagtail_notion_sync.models import ImportRun  # noqa: PLC0415

    try:
        settings = get_settings()
        cutoff = timezone.now() - timedelta(seconds=settings.run_lease_seconds)
        stuck = ImportRun.objects.filter(
            status=ImportRun.Status.QUEUED, created_at__lt=cutoff
        ).count()
    except (ImproperlyConfigured, DatabaseError):
        return []
    if not stuck:
        return []
    return [
        Warning(
            f"{stuck} Notion import run(s) have been queued for longer than "
            "RUN_LEASE_SECONDS, and none was picked up.",
            hint="Is a worker running (wagtail_notion_sync_worker, or Celery)?",
            id="wagtail_notion_sync.W002",
        )
    ]
