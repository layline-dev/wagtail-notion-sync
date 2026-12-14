"""Preview or apply a Notion import from the command line."""

from typing import Any

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError, CommandParser

from wagtail_notion_sync import _runs
from wagtail_notion_sync._importer import get_importer
from wagtail_notion_sync.exceptions import NotionImportError
from wagtail_notion_sync.models import ImportConfig, ImportRun


class Command(BaseCommand):
    help = (
        "Import Notion pages with a registered importer. Saves drafts unless "
        "--publish is given with a --user who may publish."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("importer", help="The importer key.")
        which = parser.add_mutually_exclusive_group(required=True)
        which.add_argument(
            "--page-id",
            action="append",
            dest="page_ids",
            metavar="ID",
            help="A Notion page ID or URL. Repeat for several.",
        )
        which.add_argument(
            "--all", action="store_true", help="Every page in the config's source."
        )
        parser.add_argument("--config", help="The import config, by name.")
        parser.add_argument(
            "--dry-run", action="store_true", help="Preview only; write nothing."
        )
        parser.add_argument("--publish", action="store_true")
        parser.add_argument("--user", help="Username to act as.")
        parser.add_argument(
            "--allow-status",
            action="append",
            default=[],
            metavar="STATUS",
            help="Also import this status, as a draft. Needs force_import.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Import any status, as drafts. Needs force_import.",
        )
        parser.add_argument(
            "--rerender",
            action="store_true",
            help="Write a new revision even if Notion is unchanged.",
        )
        parser.add_argument(
            "--overwrite-wagtail-edits",
            action="store_true",
            help="Replace content edited in Wagtail. Needs force_import.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            importer = get_importer(options["importer"])
        except NotionImportError as error:
            raise CommandError(str(error)) from error
        user = self._user(options["user"])
        forceful = (
            options["force"]
            or options["allow_status"]
            or options["overwrite_wagtail_edits"]
        )
        if forceful and not _runs.has_force(user):
            raise CommandError(
                "--force, --allow-status and --overwrite-wagtail-edits need --user "
                "naming an active user with the force_import permission."
            )
        if options["publish"]:
            if user is None:
                raise CommandError("--publish needs --user.")
            parent = importer.get_parent()
            if not parent.permissions_for_user(user).can_publish_subpage():
                raise CommandError(f"{user.get_username()} cannot publish these pages.")
        config = self._config(importer.key, options["config"], options["all"])
        run = _runs.create_run(
            importer_key=importer.key,
            mode=ImportRun.Mode.PREVIEW if options["dry_run"] else ImportRun.Mode.APPLY,
            actor=user,
            config=config,
            page_ids=options["page_ids"] or [],
            publish=options["publish"],
            force=options["force"],
            allow_statuses=options["allow_status"],
            overwrite_wagtail_edits=options["overwrite_wagtail_edits"],
            rerender=options["rerender"],
            origin="cli",
            queue=False,
        )
        try:
            run = _runs.run_now(run)
        except NotionImportError as error:
            raise CommandError(str(error)) from error
        self._report(run)
        if run.status != ImportRun.Status.SUCCEEDED:
            raise CommandError(run.error or f"Run {run.pk} {run.status}.")

    def _user(self, username: str | None) -> Any:
        if not username:
            return None
        User = get_user_model()
        user = User._default_manager.filter(**{User.USERNAME_FIELD: username}).first()
        if user is None or not user.is_active:
            raise CommandError(f"No active user {username!r}.")
        return user

    def _config(self, key: str, name: str | None, everything: bool) -> Any:
        if name:
            config = ImportConfig.objects.filter(name=name).first()
            if config is None:
                raise CommandError(f"No import config named {name!r}.")
            if config.importer_key != key:
                raise CommandError(
                    f"Config {name!r} is for importer {config.importer_key!r}."
                )
            return config
        if not everything:
            return None
        configs = list(ImportConfig.objects.filter(importer_key=key)[:2])
        if len(configs) != 1:
            raise CommandError(
                "--all needs --config when the importer has no single config."
            )
        return configs[0]

    def _report(self, run: ImportRun) -> None:
        verb = "Preview" if run.mode == ImportRun.Mode.PREVIEW else "Import"
        self.stdout.write(f"{verb} run {run.pk}: {run.status}")
        for item in run.items.all():
            line = f"  {item.action:<8} {item.title or item.notion_page_id}"
            if item.reason:
                line += f" - {item.reason}"
            if item.publish:
                line += " [publish]"
            self.stdout.write(line)
            for warning in item.warnings:
                self.stdout.write(f"           warning: {warning}")
            if item.dropped:
                dropped = ", ".join(f"{k} {v}" for k, v in sorted(item.dropped.items()))
                self.stdout.write(f"           dropped: {dropped}")
        counts = ", ".join(f"{k} {v}" for k, v in sorted(run.counts.items()))
        self.stdout.write(f"Total: {counts or 'nothing'}")
