"""The package's tables. Page models need no fields of their own."""

import uuid
from typing import Any

from django.conf import settings
from django.db import models
from django.db.models.functions import Now
from django.utils.translation import gettext_lazy as _
from wagtail.images import get_image_model_string

__all__ = [
    "ImportConfig",
    "ImportRun",
    "ImportRunItem",
    "ImportedImage",
    "ImportedPage",
]

CANONICAL_ID = r"^[0-9a-f]{32}$"


class ImportConfig(models.Model):
    """A saved source: which importer reads which Notion data source."""

    name = models.CharField(_("name"), max_length=100, unique=True)
    importer_key = models.CharField(_("importer"), max_length=100)
    notion_target = models.CharField(
        _("Notion target"),
        max_length=100,
        blank=True,
        help_text=_("A NOTION_SYNC target. Blank uses NOTION_TARGET."),
    )
    source_id = models.CharField(
        _("Notion data source ID"),
        max_length=32,
        help_text=_("The data source's ID or URL."),
    )
    options = models.JSONField(_("options"), default=dict, blank=True)
    publish_by_default = models.BooleanField(_("publish by default"), default=False)
    enabled = models.BooleanField(_("enabled"), default=True)
    # Bumped on every save, so a preview of an older version cannot apply.
    version = models.PositiveIntegerField(default=1, editable=False)
    lease_token = models.UUIDField(null=True, blank=True, editable=False)
    lease_expires = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Notion import config")
        ordering = ["name"]
        permissions = [
            ("run_import", "Can preview and apply Notion imports"),
            (
                "force_import",
                "Can force statuses and overwrite Wagtail edits in Notion imports",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(source_id__regex=CANONICAL_ID),
                name="wns_config_source_id_canonical",
            )
        ]

    def __str__(self) -> str:
        return self.name

    # Lease bookkeeping is not a config change, so it does not bump the version.
    LEASE_FIELDS = frozenset({"lease_token", "lease_expires"})

    def save(self, *args: Any, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        if self.pk is not None and not (
            update_fields is not None and set(update_fields) <= self.LEASE_FIELDS
        ):
            self.version = models.F("version") + 1
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "version", "updated_at"}
        super().save(*args, **kwargs)
        if self.pk is not None:
            self.refresh_from_db(fields=["version"])


class ImportRun(models.Model):
    """One preview or apply, queued, running or finished."""

    class Mode(models.TextChoices):
        PREVIEW = "preview", _("Preview")
        APPLY = "apply", _("Apply")

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        RUNNING = "running", _("Running")
        SUCCEEDED = "succeeded", _("Succeeded")
        FAILED = "failed", _("Failed")
        INTERRUPTED = "interrupted", _("Interrupted")
        CANCELLED = "cancelled", _("Cancelled")

    config = models.ForeignKey(
        ImportConfig,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="runs",
    )
    config_version = models.PositiveIntegerField(null=True, blank=True)
    importer_key = models.CharField(max_length=100)
    notion_target = models.CharField(max_length=100)
    source_id = models.CharField(max_length=32, blank=True)
    # Empty: every page in the source.
    page_ids = models.JSONField(default=list, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    origin = models.CharField(max_length=20, default="admin")
    mode = models.CharField(max_length=10, choices=Mode.choices)
    publish = models.BooleanField(default=False)
    force = models.BooleanField(default=False)
    allow_statuses = models.JSONField(default=list, blank=True)
    overwrite_wagtail_edits = models.BooleanField(default=False)
    rerender = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.QUEUED
    )
    preview = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="applies",
    )
    retry_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="retries",
    )
    lease_token = models.UUIDField(null=True, blank=True)
    lease_expires = models.DateTimeField(null=True, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    log = models.TextField(blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(db_default=Now())
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Notion import run")
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self) -> str:
        return f"{self.get_mode_display()} #{self.pk} ({self.importer_key})"


class ImportRunItem(models.Model):
    """One source page's line in a run."""

    run = models.ForeignKey(ImportRun, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField()
    notion_page_id = models.CharField(max_length=32)
    title = models.CharField(max_length=255, blank=True)
    action = models.CharField(max_length=10)
    reason = models.TextField(blank=True)
    publish = models.BooleanField(default=False)
    publish_reason = models.TextField(blank=True)
    wagtail_edited = models.BooleanField(default=False)
    fingerprint = models.CharField(max_length=64, blank=True)
    page = models.ForeignKey(
        "wagtailcore.Page",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    revision = models.ForeignKey(
        "wagtailcore.Revision",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    dropped = models.JSONField(default=dict, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    replaced_fields = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["run", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["run", "position"], name="wns_item_run_position"
            )
        ]

    def __str__(self) -> str:
        return f"{self.action} {self.title or self.notion_page_id}"


class ImportedPage(models.Model):
    """Which Wagtail page a Notion page imports into, and what was written."""

    page = models.OneToOneField(
        "wagtailcore.Page", on_delete=models.CASCADE, related_name="notion_import"
    )
    notion_page_id = models.CharField(max_length=32, unique=True)
    importer_key = models.CharField(max_length=100)
    config = models.ForeignKey(
        ImportConfig,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="pages",
    )
    source_last_edited = models.DateTimeField(null=True, blank=True)
    source_hash = models.CharField(max_length=64, blank=True)
    # Null: no proof of what the package last wrote (an unbaselined page).
    wagtail_hash = models.CharField(  # noqa: DJ001 (null and "" mean different things)
        max_length=64, null=True, blank=True
    )
    last_revision = models.ForeignKey(
        "wagtailcore.Revision",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    last_run = models.ForeignKey(
        ImportRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("imported page")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(notion_page_id__regex=CANONICAL_ID),
                name="wns_page_id_canonical",
            )
        ]

    def __str__(self) -> str:
        return f"{self.notion_page_id} -> page {self.page_id}"


class ImportedImage(models.Model):
    """A Wagtail image that came from Notion, by stable source key."""

    # sha256 of source_key: a fixed-length unique key on every database.
    key_hash = models.CharField(max_length=64, unique=True)
    source_key = models.TextField()
    image = models.ForeignKey(
        get_image_model_string(), on_delete=models.CASCADE, related_name="+"
    )
    sha1 = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("imported image")

    def __str__(self) -> str:
        return self.source_key


def new_token() -> uuid.UUID:
    return uuid.uuid4()
