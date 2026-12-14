from django.apps import AppConfig


class WagtailNotionSyncConfig(AppConfig):
    name = "wagtail_notion_sync"
    verbose_name = "Notion imports"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # Registers the system checks, then loads each app's importers.
        from wagtail_notion_sync import _checks, _importer  # noqa: PLC0415, F401

        _importer.autodiscover()
