"""The Wagtail admin: configs, previews, applies and run history (B11).

Views stay thin: they read form fields, call `_runs`, and show the result.
The admin never builds command strings; runs are created from fields.
"""

from typing import Any

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.admin.menu import MenuItem
from wagtail.admin.viewsets.base import ViewSet
from wagtail.admin.viewsets.model import ModelViewSet

from wagtail_notion_sync import _runs
from wagtail_notion_sync._ids import extract_id
from wagtail_notion_sync._importer import registered
from wagtail_notion_sync.exceptions import NotionImportError
from wagtail_notion_sync.models import ImportConfig, ImportRun

RUN_PERMISSION = "wagtail_notion_sync.run_import"
RUNS_PER_PAGE = 50


class ImportConfigForm(WagtailAdminModelForm):
    importer_key = forms.ChoiceField(label=_("Importer"))
    import_images = forms.TypedChoiceField(
        label=_("Import images"),
        choices=[
            ("", _("Use the importer's default")),
            ("1", _("Yes")),
            ("0", _("No")),
        ],
        required=False,
        coerce=lambda value: value == "1",
        empty_value=None,
    )

    class Meta:
        model = ImportConfig
        fields = [
            "name",
            "importer_key",
            "notion_target",
            "source_id",
            "publish_by_default",
            "enabled",
        ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Accepts a URL; clean_source_id stores the 32-character ID.
        self.fields["source_id"] = forms.CharField(
            label=_("Notion data source"),
            help_text=_("The data source ID, or its URL."),
            max_length=500,
        )
        self.fields["importer_key"].choices = [
            (importer.key, f"{importer.label or importer.key} ({importer.key})")
            for importer in registered()
        ]
        options = self.instance.options or {}
        if "import_images" in options:
            self.initial["import_images"] = "1" if options["import_images"] else "0"

    def clean_source_id(self) -> str:
        value = self.cleaned_data["source_id"]
        found = extract_id(value)
        if found is None:
            raise forms.ValidationError(_("This is not a Notion ID or URL."))
        return found

    def save(self, commit: bool = True) -> ImportConfig:
        options = dict(self.instance.options or {})
        choice = self.cleaned_data.get("import_images")
        if choice is None:
            options.pop("import_images", None)
        else:
            options["import_images"] = bool(choice)
        self.instance.options = options
        config: ImportConfig = super().save(commit=commit)
        return config


class ImportConfigViewSet(ModelViewSet):
    model = ImportConfig
    icon = "download"
    menu_label = _("Notion imports")
    add_to_settings_menu = True
    url_prefix = "notion-imports/configs"
    name = "notion_import_configs"
    list_display = ["name", "importer_key", "enabled", "updated_at"]

    def get_form_class(self, for_update: bool = False) -> type[ImportConfigForm]:
        return ImportConfigForm


def _require(request: HttpRequest, perm: str = RUN_PERMISSION) -> None:
    if not request.user.has_perm(perm):
        raise PermissionDenied


def run_index(request: HttpRequest) -> HttpResponse:
    _require(request)
    paginator = Paginator(
        ImportRun.objects.select_related("config", "actor").order_by(
            "-created_at", "-id"
        ),
        RUNS_PER_PAGE,
    )
    runs = paginator.get_page(request.GET.get("p"))
    configs = ImportConfig.objects.filter(enabled=True)
    return TemplateResponse(
        request,
        "wagtail_notion_sync/runs/index.html",
        {
            "page_title": _("Notion import runs"),
            "header_icon": "history",
            "runs": runs,
            "configs": configs,
            "can_force": _runs.has_force(request.user),
        },
    )


def run_detail(request: HttpRequest, pk: int) -> HttpResponse:
    _require(request)
    run = get_object_or_404(ImportRun.objects.select_related("config", "actor"), pk=pk)
    problem = (
        _runs.preview_problem(run, request.user)
        if run.mode == ImportRun.Mode.PREVIEW
        else "not a preview"
    )
    return TemplateResponse(
        request,
        "wagtail_notion_sync/runs/detail.html",
        {
            "page_title": str(run),
            "header_icon": "history",
            "run": run,
            "items": run.items.select_related("page"),
            "can_apply": problem is None,
            "apply_problem": problem,
            "can_retry": run.status == ImportRun.Status.INTERRUPTED,
        },
    )


@require_POST
def start_preview(request: HttpRequest, config_pk: int) -> HttpResponse:
    _require(request)
    config = get_object_or_404(ImportConfig, pk=config_pk, enabled=True)
    force = request.POST.get("force") == "on"
    overwrite = request.POST.get("overwrite_wagtail_edits") == "on"
    if (force or overwrite) and not _runs.has_force(request.user):
        raise PermissionDenied
    try:
        run = _runs.create_run(
            importer_key=config.importer_key,
            mode=ImportRun.Mode.PREVIEW,
            actor=request.user,
            config=config,
            publish=request.POST.get("publish") == "on",
            force=force,
            overwrite_wagtail_edits=overwrite,
            origin="admin",
        )
    except NotionImportError as error:
        messages.error(request, str(error))
        return redirect("wagtail_notion_sync_runs:index")
    messages.success(request, _("Preview queued."))
    return redirect("wagtail_notion_sync_runs:detail", run.pk)


@require_POST
def apply_preview(request: HttpRequest, pk: int) -> HttpResponse:
    _require(request)
    preview = get_object_or_404(ImportRun, pk=pk)
    try:
        run = _runs.apply_preview(preview, request.user)
    except NotionImportError as error:
        messages.error(request, str(error))
        return redirect("wagtail_notion_sync_runs:detail", preview.pk)
    messages.success(request, _("Apply queued."))
    return redirect("wagtail_notion_sync_runs:detail", run.pk)


@require_POST
def retry_run(request: HttpRequest, pk: int) -> HttpResponse:
    _require(request)
    run = get_object_or_404(ImportRun, pk=pk)
    try:
        new = _runs.retry_as_new_run(run, request.user)
    except NotionImportError as error:
        messages.error(request, str(error))
        return redirect("wagtail_notion_sync_runs:detail", run.pk)
    return redirect("wagtail_notion_sync_runs:detail", new.pk)


class RunViewSet(ViewSet):
    name = "wagtail_notion_sync_runs"
    url_prefix = "notion-imports/runs"
    icon = "history"
    menu_label = _("Notion import runs")
    add_to_settings_menu = True

    def get_urlpatterns(self) -> list[Any]:
        return [
            path("", run_index, name="index"),
            path("<int:pk>/", run_detail, name="detail"),
            path("<int:pk>/apply/", apply_preview, name="apply"),
            path("<int:pk>/retry/", retry_run, name="retry"),
            path("preview/<int:config_pk>/", start_preview, name="preview"),
        ]

    @property
    def menu_item_class(self) -> type[MenuItem]:
        return RunsMenuItem


class RunsMenuItem(MenuItem):
    def is_shown(self, request: HttpRequest) -> bool:
        return bool(request.user.has_perm(RUN_PERMISSION))
