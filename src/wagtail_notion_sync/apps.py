from django.apps import AppConfig


class WagtailNotionSyncConfig(AppConfig):
    name = "wagtail_notion_sync"
    verbose_name = "Notion imports"
    default_auto_field = "django.db.models.BigAutoField"
