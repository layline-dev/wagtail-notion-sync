"""Check import configs against Notion and the page tree."""

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from notion_sync.api import reader
from notion_sync.exceptions import NotionSyncError

from wagtail_notion_sync._conf import get_settings
from wagtail_notion_sync._importer import PageImporter, get_importer
from wagtail_notion_sync.exceptions import NotionImportError
from wagtail_notion_sync.models import ImportConfig, ImportedPage


class Command(BaseCommand):
    help = (
        "Check each enabled import config: the Notion source can be read, the "
        "mapped properties exist with usable types, and no unmanaged copies of "
        "imported pages sit beside them. Calls the Notion API; writes nothing."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--config", help="Check one config, by name.")

    def handle(self, *args: Any, **options: Any) -> None:
        configs = ImportConfig.objects.filter(enabled=True)
        if options["config"]:
            configs = ImportConfig.objects.filter(name=options["config"])
            if not configs.exists():
                raise CommandError(f"No import config named {options['config']!r}.")
        problems = 0
        for config in configs:
            problems += self.check_config(config)
        if problems:
            raise CommandError(f"{problems} problem(s) found.")
        self.stdout.write("No problems found.")

    def say(self, config: ImportConfig, message: str) -> None:
        self.stdout.write(f"{config.name}: {message}")

    def check_config(self, config: ImportConfig) -> int:
        try:
            importer = get_importer(config.importer_key)
        except NotionImportError as error:
            self.say(config, str(error))
            return 1
        target = config.notion_target or get_settings().notion_target
        try:
            with reader(target) as session:
                first = next(
                    iter(session.query_pages(data_source_id=config.source_id)), None
                )
        except NotionSyncError as error:
            self.say(config, f"the Notion source cannot be read: {error}")
            return 1
        problems = 0
        if first is None:
            self.say(config, "the source has no pages; properties not checked.")
        else:
            problems += self.check_properties(config, importer, first.raw_properties)
        self.report_copies(config, importer)
        return problems

    def check_properties(
        self, config: ImportConfig, importer: PageImporter, properties: dict[str, Any]
    ) -> int:
        problems = 0
        readers = [
            (name, reader.property, reader.notion_types)
            for name, reader in importer.fields.items()
        ]
        if importer.status is not None:
            readers.append(("status", importer.status.property, ("select", "status")))
        for name, prop, types in readers:
            found = properties.get(prop)
            if found is None:
                self.say(config, f'property "{prop}" (for {name}) is not in Notion.')
                problems += 1
            elif found.get("type") not in types:
                self.say(
                    config,
                    f'property "{prop}" (for {name}) is a {found.get("type")} '
                    f"property; expected one of: {', '.join(types)}.",
                )
                problems += 1
        return problems

    def report_copies(self, config: ImportConfig, importer: PageImporter) -> None:
        """Information: pages titled like a managed page but not managed."""
        model = importer.page_model
        if model is None:
            return
        managed = ImportedPage.objects.filter(config=config).select_related("page")
        managed_ids = set(ImportedPage.objects.values_list("page_id", flat=True))
        for row in managed:
            parent = row.page.get_parent()
            if parent is None:
                continue
            twins = (
                parent.get_children()
                .filter(title=row.page.title)
                .exclude(pk__in=managed_ids)
            )
            for twin in twins:
                self.say(
                    config,
                    f'page {twin.pk} "{twin.title}" looks like an unmanaged copy of '
                    f"page {row.page_id}; it is never updated.",
                )
