"""Layer 7: apply a plan under the draft-safety contract.

Existing pages are only ever changed through ``save_revision``: the importer
builds on the latest revision as an object, assigns the fields it owns, and
saves a new revision. The live page row changes only on publish.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.db import models, transaction
from modelcluster.fields import ParentalManyToManyField
from notion_sync.api import Reader
from taggit.managers import TaggableManager
from wagtail.fields import StreamField
from wagtail.models import Page, Revision

from wagtail_notion_sync import _images, _notion, _policy
from wagtail_notion_sync._importer import Action, PageImporter
from wagtail_notion_sync._ir import image_source
from wagtail_notion_sync._plan import PlanItem, RunOptions, image_keys
from wagtail_notion_sync.body import ImageRef
from wagtail_notion_sync.exceptions import ContentError
from wagtail_notion_sync.models import ImportedPage, ImportRun
from wagtail_notion_sync.signals import page_imported


@dataclass
class Outcome:
    """What applying one item did."""

    action: Action
    page: Page | None = None
    revision: Revision | None = None
    published: bool = False
    publish_reason: str = ""
    reason: str = ""


class Applier:
    def __init__(
        self,
        importer: PageImporter,
        session: Reader,
        options: RunOptions,
        run: ImportRun | None,
        *,
        fetch: _images.Downloader = _images.download,
        guard: Callable[[], None] = lambda: None,
    ) -> None:
        self.importer = importer
        self.session = session
        self.options = options
        self.run = run
        self.fetch = fetch
        self.guard = guard

    # --- Images -------------------------------------------------------------

    def resolve_images(self, item: PlanItem) -> dict[str, Any]:
        """The payload with every ImageRef downloaded and replaced by an ID."""
        title = item.title or item.notion_page_id

        def resolve(value: Any, prop: str | None = None) -> Any:
            if isinstance(value, ImageRef):
                return _images.get_or_import(
                    value.source_key,
                    value.url,
                    title=title,
                    fetch=self.fetch,
                    refresh=self._refresher(item, value, prop),
                )
            if isinstance(value, list):
                return [resolve(v) for v in value]
            if isinstance(value, dict):
                return {k: resolve(v) for k, v in value.items()}
            return value

        return {name: resolve(value, name) for name, value in item.payload.items()}

    def _refresher(
        self, item: PlanItem, ref: ImageRef, prop: str | None
    ) -> Callable[[], str | None]:
        def refresh() -> str | None:
            if ref._node is not None and ref._node.block is not None:
                fresh = _notion.refresh_block(self.session, ref._node.block)
                data = fresh.data if fresh else None
            elif prop is not None:
                reader = self.importer.fields.get(prop)
                raw = (
                    _notion.refresh_property(
                        self.session, item.notion_page_id, reader.property
                    )
                    if reader
                    else None
                )
                files = (raw or {}).get("files") or []
                data = files[0] if files else None
            else:
                data = None
            source = image_source(data) if data else None
            if source is None or source[0] != ref.source_key:
                return None
            return source[1]

        return refresh

    # --- Pages --------------------------------------------------------------

    def assign(self, page: Page, values: dict[str, Any]) -> None:
        """Set owned fields on a page object (never saves it)."""
        for name, value in values.items():
            field = page._meta.get_field(name)
            if isinstance(field, TaggableManager):
                getattr(page, name).set(value)
            elif isinstance(field, ParentalManyToManyField):
                related = field.related_model._default_manager.filter(pk__in=value)
                getattr(page, name).set(list(related))
            elif isinstance(field, StreamField):
                setattr(page, name, value)
            elif isinstance(field, models.ForeignKey):
                setattr(page, field.attname, value)
            else:
                setattr(page, name, field.to_python(value))

    def can_publish(self, page: Page, *, created: bool = False) -> tuple[bool, str]:
        """The publish decision, re-checked against the database now.

        For a page this run created, the right is to publish under its parent
        (as the planner checked), not rights on the new page itself.
        """
        if self.options.actor is None:
            return False, "no user to publish as"
        # A fresh instance: permission caches on the run's copy may be stale.
        actor = (
            type(self.options.actor)
            ._default_manager.filter(pk=self.options.actor.pk)
            .first()
        )
        if actor is None:
            return False, "the publishing user no longer exists"
        if not actor.is_active:
            return False, f"{actor.get_username()} is not active"
        if created:
            parent = page.get_parent()
            allowed = parent is not None and bool(
                parent.permissions_for_user(actor).can_publish_subpage()
            )
        else:
            allowed = bool(page.permissions_for_user(actor).can_publish())
        if not allowed:
            return False, f"{actor.get_username()} cannot publish this page"
        return True, "status is publishable"

    def apply(self, item: PlanItem) -> Outcome:
        """Apply one planned item. Images are fetched before the transaction."""
        self.guard()
        if item.action in (Action.SKIP, Action.ERROR, Action.ORPHANED):
            return Outcome(item.action, reason=item.reason)
        values = (
            self.resolve_images(item)
            if item.action in (Action.CREATE, Action.UPDATE)
            else {}
        )
        with transaction.atomic():
            self.guard()
            outcome = self._apply(item, values)
            if outcome.page is not None and outcome.action in (
                Action.CREATE,
                Action.UPDATE,
                Action.PUBLISH,
            ):
                page, revision, action = outcome.page, outcome.revision, outcome.action
                transaction.on_commit(
                    lambda: page_imported.send(
                        sender=type(page),
                        page=page,
                        revision=revision,
                        action=action,
                        run=self.run,
                    )
                )
        return outcome

    def _actor(self) -> AbstractBaseUser | None:
        return self.options.actor

    def _apply(self, item: PlanItem, values: dict[str, Any]) -> Outcome:
        importer = self.importer
        model = importer.page_model
        assert model is not None  # noqa: S101
        if item.action == Action.CREATE:
            parent = Page.objects.get(pk=item.parent_id).specific
            plain = {}
            later = {}
            for name, value in values.items():
                field = model._meta.get_field(name)
                if isinstance(field, TaggableManager | ParentalManyToManyField):
                    later[name] = value
                else:
                    plain[name] = value
            page = model(live=False)
            self.assign(page, plain)
            self.assign(page, later)
            parent.add_child(instance=page)
            revision = page.save_revision(user=self._actor(), log_action=True)
            return self._finish(item, page, revision, created=True)

        existing = ImportedPage.objects.select_for_update().get(
            notion_page_id=item.notion_page_id
        )
        # Lock the page row: an editor's save updates it, so it waits for us,
        # and nothing can slip in between the check below and our revision.
        Page.objects.select_for_update().filter(pk=existing.page_id).exists()
        page = existing.page.specific
        if item.action in (Action.UPDATE, Action.PUBLISH) or item.adopt:
            current = page.get_latest_revision()
            current_id = current.pk if current is not None else None
            if current_id != item.base_revision_id:
                raise ContentError(
                    "The page changed in Wagtail after it was planned; preview again."
                )
        if item.action == Action.UPDATE:
            obj = page.get_latest_revision_as_object()
            self.assign(obj, values)
            revision = obj.save_revision(user=self._actor(), log_action=True)
            return self._finish(item, obj, revision, existing=existing)
        if item.action == Action.PUBLISH:
            revision = page.get_latest_revision()
            if revision is None or revision.pk != existing.last_revision_id:
                raise ContentError(
                    "The latest revision is no longer the importer's own."
                )
            ok, why = self.can_publish(page)
            if not ok:
                self._record(existing, item, revision=None)
                return Outcome(Action.NO_OP, page, None, False, why)
            revision.publish(user=self._actor())
            self._record(existing, item, revision=None)
            return Outcome(Action.PUBLISH, page, None, True, why)
        # NO-OP: nothing is written to the page.
        if item.adopt:
            latest_obj = page.get_latest_revision_as_object()
            existing.wagtail_hash = _policy.digest(
                _policy.owned_snapshot(importer, latest_obj, image_keys())
            )
            existing.source_hash = item.source_hash
        self._record(existing, item, revision=None)
        return Outcome(Action.NO_OP, page, reason=item.reason)

    def _finish(
        self,
        item: PlanItem,
        page: Page,
        revision: Revision,
        *,
        created: bool = False,
        existing: ImportedPage | None = None,
    ) -> Outcome:
        published, why = False, item.publish_reason
        if item.publish:
            published, why = self.can_publish(page, created=created)
            if published:
                revision.publish(user=self._actor())
        saved = revision.as_object()
        wagtail_hash = _policy.digest(
            _policy.owned_snapshot(self.importer, saved, image_keys())
        )
        if existing is None:
            existing = ImportedPage(
                page=page,
                notion_page_id=item.notion_page_id,
                importer_key=self.importer.key,
            )
        existing.source_hash = item.source_hash
        existing.wagtail_hash = wagtail_hash
        existing.last_revision = revision
        self._record(existing, item, revision=revision)
        action = Action.CREATE if created else Action.UPDATE
        return Outcome(action, page, revision, published, why)

    def _record(
        self, existing: ImportedPage, item: PlanItem, revision: Revision | None
    ) -> None:
        existing.source_last_edited = item.source_last_edited
        if self.options.config is not None:
            existing.config = self.options.config
        if self.run is not None and self.run.pk:
            existing.last_run = self.run
        existing.save()
