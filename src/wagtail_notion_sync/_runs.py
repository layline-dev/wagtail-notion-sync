"""Layer 8: runs. Queue, leases, worker, preview and apply.

A run is claimed with a conditional UPDATE (status queued -> running with a
new lease token); exactly one worker can win it, on PostgreSQL and SQLite
alike. Every later write by the worker is conditional on its token, so a
revoked lease stops it before the next page.
"""

import logging
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from notion_sync.api import reader

from wagtail_notion_sync import _images
from wagtail_notion_sync._apply import Applier
from wagtail_notion_sync._conf import get_settings
from wagtail_notion_sync._importer import Action, get_importer
from wagtail_notion_sync._plan import Plan, PlanItem, Planner, RunOptions
from wagtail_notion_sync.exceptions import ConfigurationError, NotionImportError
from wagtail_notion_sync.models import ImportConfig, ImportRun, ImportRunItem

logger = logging.getLogger(__name__)

CHANGED = "Source or page changed since preview; preview again."


class LeaseLost(Exception):  # noqa: N818
    """Another worker or an operator took this run over."""


# --- Creating runs ------------------------------------------------------------


def has_force(user: Any) -> bool:
    return bool(
        user is not None
        and user.is_active
        and user.has_perm("wagtail_notion_sync.force_import")
    )


def create_run(
    *,
    importer_key: str,
    mode: str,
    actor: Any = None,
    config: ImportConfig | None = None,
    page_ids: list[str] | None = None,
    publish: bool = False,
    force: bool = False,
    allow_statuses: list[str] | None = None,
    overwrite_wagtail_edits: bool = False,
    rerender: bool = False,
    preview: ImportRun | None = None,
    retry_of: ImportRun | None = None,
    origin: str = "admin",
    queue: bool = True,
) -> ImportRun:
    """Record a queued run.

    With ``queue`` (the default) it is sent to Celery when the transaction
    commits, if DISPATCH is "celery"; a worker picks it up otherwise. The CLI
    passes ``queue=False`` and runs it in its own process.
    """
    get_importer(importer_key)
    settings = get_settings()
    run = ImportRun.objects.create(
        config=config,
        config_version=config.version if config else None,
        importer_key=importer_key,
        notion_target=(config.notion_target if config else "")
        or settings.notion_target,
        source_id=config.source_id if config else "",
        page_ids=list(page_ids or []),
        actor=actor,
        origin=origin,
        mode=mode,
        publish=publish,
        force=force,
        allow_statuses=list(allow_statuses or []),
        overwrite_wagtail_edits=overwrite_wagtail_edits,
        rerender=rerender,
        preview=preview,
        retry_of=retry_of,
        status=ImportRun.Status.QUEUED,
    )
    if queue:
        transaction.on_commit(lambda: dispatch(run.pk))
    return run


def dispatch(run_id: int) -> None:
    if get_settings().dispatch == "celery":
        from wagtail_notion_sync.tasks import run_import  # noqa: PLC0415

        run_import.delay(run_id)


def apply_preview(preview: ImportRun, actor: Any) -> ImportRun:
    """Queue an apply of a preview, after the checks that need no Notion call."""
    problem = preview_problem(preview, actor)
    if problem:
        raise ConfigurationError(problem)
    return create_run(
        importer_key=preview.importer_key,
        mode=ImportRun.Mode.APPLY,
        actor=actor,
        config=preview.config,
        page_ids=preview.page_ids,
        publish=preview.publish,
        force=preview.force,
        allow_statuses=preview.allow_statuses,
        overwrite_wagtail_edits=preview.overwrite_wagtail_edits,
        rerender=preview.rerender,
        preview=preview,
        origin=preview.origin,
    )


def preview_problem(preview: ImportRun, actor: Any) -> str | None:
    """Why a preview may not be applied by ``actor``, or None."""
    if preview.mode != ImportRun.Mode.PREVIEW:
        return "That run is not a preview."
    if preview.status != ImportRun.Status.SUCCEEDED:
        return "Only a finished, successful preview can be applied."
    if actor is None or preview.actor_id != actor.pk:
        return "A preview can only be applied by the user who ran it."
    finished = preview.finished_at or preview.created_at
    age = (timezone.now() - finished).total_seconds()
    if age > get_settings().preview_valid_seconds:
        return "The preview is too old; preview again."
    if preview.config is None or preview.config_version != preview.config.version:
        return "The config changed after the preview; preview again."
    return None


def retry_as_new_run(run: ImportRun, actor: Any) -> ImportRun:
    if run.status != ImportRun.Status.INTERRUPTED:
        raise ConfigurationError("Only interrupted runs can be retried.")
    return create_run(
        importer_key=run.importer_key,
        mode=ImportRun.Mode.PREVIEW,
        actor=actor,
        config=run.config,
        page_ids=run.page_ids,
        publish=run.publish,
        force=run.force,
        allow_statuses=run.allow_statuses,
        overwrite_wagtail_edits=run.overwrite_wagtail_edits,
        rerender=run.rerender,
        retry_of=run,
        origin=run.origin,
    )


# --- Leases -------------------------------------------------------------------


def _expiry() -> Any:
    return timezone.now() + timedelta(seconds=get_settings().run_lease_seconds)


def claim(run_id: int) -> uuid.UUID | None:
    """Take a queued run. Returns the lease token, or None if someone else did."""
    token = uuid.uuid4()
    run = ImportRun.objects.filter(pk=run_id).values("config_id").first()
    if run is None:
        return None
    if run["config_id"] is not None and not _claim_config(run["config_id"], token):
        return None
    won = ImportRun.objects.filter(pk=run_id, status=ImportRun.Status.QUEUED).update(
        status=ImportRun.Status.RUNNING,
        lease_token=token,
        lease_expires=_expiry(),
        started_at=timezone.now(),
    )
    if not won:
        if run["config_id"] is not None:
            _release_config(run["config_id"], token)
        return None
    return token


def _claim_config(config_id: int, token: uuid.UUID) -> bool:
    now = timezone.now()
    return bool(
        ImportConfig.objects.filter(pk=config_id)
        .filter(Q(lease_token__isnull=True) | Q(lease_expires__lt=now))
        .update(lease_token=token, lease_expires=_expiry())
    )


def _release_config(config_id: int, token: uuid.UUID) -> None:
    ImportConfig.objects.filter(pk=config_id, lease_token=token).update(
        lease_token=None, lease_expires=None
    )


class Lease:
    """The worker's hold on a run; renewed by heartbeat, checked before writes."""

    def __init__(self, run: ImportRun, token: uuid.UUID) -> None:
        self.run = run
        self.token = token
        self.length = get_settings().run_lease_seconds
        self.renewed = timezone.now()

    def _mine(self) -> Any:
        return ImportRun.objects.filter(
            pk=self.run.pk, lease_token=self.token, status=ImportRun.Status.RUNNING
        )

    def claim_write(self) -> bool:
        """Lock the run row by a no-op write that matches only our lease."""
        return bool(self._mine().update(lease_expires=F("lease_expires")))

    def check(self) -> None:
        """Renew if a third of the lease has passed; raise if it was lost."""
        now = timezone.now()
        if (now - self.renewed).total_seconds() >= self.length / 3:
            if not self._mine().update(lease_expires=_expiry()):
                raise LeaseLost(f"Run {self.run.pk} is no longer held by this worker.")
            if self.run.config_id:
                ImportConfig.objects.filter(
                    pk=self.run.config_id, lease_token=self.token
                ).update(lease_expires=_expiry())
            self.renewed = now
        elif not self._mine().exists():
            raise LeaseLost(f"Run {self.run.pk} is no longer held by this worker.")

    def finish(self, status: str, **fields: Any) -> bool:
        done = self._mine().update(
            status=status,
            lease_token=None,
            lease_expires=None,
            finished_at=timezone.now(),
            **fields,
        )
        if self.run.config_id:
            _release_config(self.run.config_id, self.token)
        return bool(done)


def recover_expired() -> int:
    """Mark runs whose lease expired as interrupted, revoking the lease."""
    now = timezone.now()
    count = 0
    for run in ImportRun.objects.filter(
        status=ImportRun.Status.RUNNING, lease_expires__lt=now
    ):
        updated = ImportRun.objects.filter(
            pk=run.pk, status=ImportRun.Status.RUNNING, lease_token=run.lease_token
        ).update(
            status=ImportRun.Status.INTERRUPTED,
            lease_token=None,
            lease_expires=None,
            finished_at=now,
            error="The worker stopped renewing its lease.",
        )
        if updated and run.config_id and run.lease_token:
            _release_config(run.config_id, run.lease_token)
        count += updated
    return count


# --- Executing ----------------------------------------------------------------


def options_for(run: ImportRun) -> tuple[RunOptions, list[str]]:
    """The run's options, with authority re-checked against the database now."""
    notes: list[str] = []
    actor = None
    if run.actor_id is not None:
        actor = get_user_model()._default_manager.filter(pk=run.actor_id).first()
    forceful = run.force or run.allow_statuses or run.overwrite_wagtail_edits
    allowed = has_force(actor)
    if forceful and not allowed:
        notes.append(
            "The requesting user no longer has force_import; forced statuses and "
            "overwrites were not used."
        )
    import_images = None
    if run.config is not None and "import_images" in (run.config.options or {}):
        import_images = bool(run.config.options["import_images"])
    options = RunOptions(
        page_ids=list(run.page_ids or []),
        publish=run.publish,
        force=run.force and allowed,
        allow_statuses=list(run.allow_statuses) if allowed else [],
        overwrite_wagtail_edits=run.overwrite_wagtail_edits and allowed,
        rerender=run.rerender,
        actor=actor,
        config=run.config,
        import_images=import_images,
    )
    return options, notes


class Log:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.size = 0
        self.limit = get_settings().log_max_bytes
        self.truncated = False

    def __call__(self, line: str) -> None:
        if self.truncated:
            return
        if self.size + len(line) + 1 > self.limit:
            self.lines.append("[log truncated]")
            self.truncated = True
            return
        self.lines.append(line)
        self.size += len(line) + 1

    def text(self) -> str:
        return "\n".join(self.lines)


def _record_item(lease: "Lease", position: int, item: PlanItem, **extra: Any) -> None:
    """Write one audit row, only while this worker still holds the run.

    The ownership check is a token-conditioned UPDATE, so it takes a write
    lock on every database (SQLite ignores SELECT ... FOR UPDATE) and the
    insert commits with it or not at all.
    """
    with transaction.atomic():
        if not lease.claim_write():
            raise LeaseLost(f"Run {lease.run.pk} is no longer held by this worker.")
        _create_item(lease.run, position, item, **extra)


def _create_item(run: ImportRun, position: int, item: PlanItem, **extra: Any) -> None:
    ImportRunItem.objects.create(
        run=run,
        position=position,
        notion_page_id=item.notion_page_id,
        title=item.title[:255],
        action=str(extra.pop("action", item.action)),
        reason=extra.pop("reason", item.reason),
        publish=extra.pop("publish", item.publish),
        publish_reason=extra.pop("publish_reason", item.publish_reason),
        wagtail_edited=item.wagtail_edited,
        fingerprint=item.fingerprint,
        page_id=extra.pop("page_id", item.page_id),
        revision=extra.pop("revision", None),
        dropped=item.dropped,
        warnings=item.warnings,
        replaced_fields=item.replaced_fields,
    )


def _compare(preview: ImportRun, plan: Plan) -> bool:
    before = {
        (i.notion_page_id, i.fingerprint)
        for i in preview.items.exclude(action=Action.ORPHANED)
    }
    after = {
        (i.notion_page_id, i.fingerprint)
        for i in plan.items
        if i.action != Action.ORPHANED
    }
    return before == after


def execute(
    run: ImportRun,
    token: uuid.UUID,
    *,
    fetch: _images.Downloader = _images.download,
    session_factory: Callable[[str], Any] = reader,
) -> ImportRun:
    """Run a claimed run to completion and record the result."""
    lease = Lease(run, token)
    log = Log()
    try:
        importer = get_importer(run.importer_key)
        options, notes = options_for(run)
        for note in notes:
            log(note)
        if run.mode == ImportRun.Mode.APPLY and run.preview is not None:
            problem = preview_problem(run.preview, options.actor)
            if problem:
                raise ConfigurationError(problem)
        with session_factory(run.notion_target) as session:
            planner = Planner(importer, session, options)
            plan = planner.plan(run.source_id or None)
            lease.check()
            if run.mode == ImportRun.Mode.APPLY and run.preview is not None:
                if not _compare(run.preview, plan):
                    raise ConfigurationError(CHANGED)
            if run.mode == ImportRun.Mode.PREVIEW:
                for position, item in enumerate(plan.items):
                    _record_item(lease, position, item)
                counts = plan.counts
            else:
                applier = Applier(
                    importer, session, options, run, fetch=fetch, guard=lease.check
                )
                counts = {}
                for position, item in enumerate(plan.items):
                    try:
                        outcome = applier.apply(item)
                    except LeaseLost:
                        raise
                    except NotionImportError as error:
                        _record_item(
                            lease,
                            position,
                            item,
                            action=Action.ERROR,
                            reason=str(error),
                        )
                        counts[str(Action.ERROR)] = counts.get(str(Action.ERROR), 0) + 1
                        log(f"{item.notion_page_id}: {error}")
                        continue
                    _record_item(
                        lease,
                        position,
                        item,
                        action=outcome.action,
                        reason=outcome.reason or item.reason,
                        publish=outcome.published,
                        publish_reason=outcome.publish_reason,
                        page_id=outcome.page.pk if outcome.page else item.page_id,
                        revision=outcome.revision,
                    )
                    key = str(outcome.action)
                    counts[key] = counts.get(key, 0) + 1
        lease.finish(ImportRun.Status.SUCCEEDED, counts=counts, log=log.text())
    except LeaseLost as error:
        log(str(error))
        ImportRun.objects.filter(pk=run.pk).update(log=log.text())
        if run.config_id:
            # Free the config now rather than at expiry; the token match keeps
            # a lease another worker has since taken.
            _release_config(run.config_id, token)
    except NotionImportError as error:
        log(str(error))
        lease.finish(ImportRun.Status.FAILED, error=str(error), log=log.text())
    except Exception as error:
        logger.exception("Notion import run %s failed.", run.pk)
        lease.finish(
            ImportRun.Status.FAILED,
            error=f"Unexpected error: {type(error).__name__}",
            log=log.text(),
        )
    run.refresh_from_db()
    return run


def run_now(run: ImportRun, **kwargs: Any) -> ImportRun:
    """Claim and execute a queued run in this process."""
    token = claim(run.pk)
    if token is None:
        raise ConfigurationError(f"Run {run.pk} is not queued, or its config is busy.")
    run.refresh_from_db()
    return execute(run, token, **kwargs)


def work_once(**kwargs: Any) -> ImportRun | None:
    """Recover expired leases, then run the oldest queued run, if any."""
    recover_expired()
    for run_id in (
        ImportRun.objects.filter(status=ImportRun.Status.QUEUED)
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)[:20]
    ):
        token = claim(run_id)
        if token is None:
            continue
        run = ImportRun.objects.get(pk=run_id)
        return execute(run, token, **kwargs)
    return None
