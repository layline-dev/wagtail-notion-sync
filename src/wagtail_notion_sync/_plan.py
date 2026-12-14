"""Layer 6: build a plan. Reads Notion and the database; writes nothing.

Every source page gets exactly one action, with its reasons, warnings,
dropped-content counts and a fingerprint that apply compares against.
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser
from django.db.models import Q
from notion_sync.api import Reader
from wagtail.fields import RichTextField, StreamField
from wagtail.models import Page, Revision

from wagtail_notion_sync import _images, _notion, _policy
from wagtail_notion_sync._conf import get_settings
from wagtail_notion_sync._ids import canonical_id, extract_id
from wagtail_notion_sync._importer import Action, PageImporter
from wagtail_notion_sync._ir import convert
from wagtail_notion_sync._props import MISSING, Skip, Title, as_text
from wagtail_notion_sync._rich_text import Renderer, Report, RichText
from wagtail_notion_sync.body import ImageRef, MapContext, features_of
from wagtail_notion_sync.exceptions import (
    ConfigurationError,
    ContentError,
    SourceError,
)
from wagtail_notion_sync.models import ImportConfig, ImportedPage


@dataclass
class RunOptions:
    """What a run was asked to do. Stored on the run; read back by apply."""

    page_ids: list[str] = field(default_factory=list)
    publish: bool = False
    force: bool = False
    allow_statuses: list[str] = field(default_factory=list)
    overwrite_wagtail_edits: bool = False
    rerender: bool = False
    actor: AbstractBaseUser | None = None
    config: ImportConfig | None = None
    import_images: bool | None = None


@dataclass
class PlanItem:
    notion_page_id: str
    title: str = ""
    action: Action = Action.SKIP
    reason: str = ""
    status: str = ""
    publish: bool = False
    publish_reason: str = ""
    wagtail_edited: bool = False
    adopt: bool = False
    warnings: list[str] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)
    replaced_fields: list[str] = field(default_factory=list)
    fingerprint: str = ""
    page_id: int | None = None
    parent_id: int | None = None
    base_revision_id: int | None = None
    owned_hash: str | None = None
    source_hash: str = ""
    source_last_edited: datetime | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class Plan:
    importer_key: str
    discovered: int
    items: list[PlanItem]

    @property
    def counts(self) -> dict[str, int]:
        found = Counter(str(item.action) for item in self.items)
        return {
            str(action): found.get(str(action), 0)
            for action in Action
            if found.get(str(action))
        }

    def check_totals(self) -> None:
        """Every discovered page has exactly one line."""
        seen = sum(1 for item in self.items if item.action != Action.ORPHANED)
        if seen != self.discovered:
            raise AssertionError(
                f"Plan has {seen} lines for {self.discovered} discovered pages."
            )


def wagtail_edit_reason(revision: Revision | None) -> str:
    if revision is None:
        return "edited in Wagtail since the last import"
    who = revision.user.get_username() if revision.user else "someone"
    when = revision.created_at.isoformat(timespec="minutes")
    return (
        f"edited in Wagtail since the last import (latest revision by {who} at {when})"
    )


class Planner:
    """Plans one run for one importer through one Notion read session."""

    def __init__(
        self, importer: PageImporter, session: Reader, options: RunOptions
    ) -> None:
        self.importer = importer
        self.session = session
        self.options = options
        settings = get_settings()
        self.colors = settings.rich_text_colors
        self.max_pages = settings.max_pages_per_run
        self.import_images = (
            options.import_images
            if options.import_images is not None
            else importer.import_images
        )
        self._page_links: dict[str, int | None] = {}
        self._titles: dict[str, str] = {}
        self._parent: Page | None = None

    # --- Discovery -----------------------------------------------------------

    def discover(self, source_id: str | None) -> list[str]:
        if self.options.page_ids:
            ids = []
            for raw in self.options.page_ids:
                page_id = extract_id(raw)
                if page_id is None:
                    raise ConfigurationError(f"{raw!r} is not a Notion page ID.")
                if page_id not in ids:
                    ids.append(page_id)
        else:
            if not source_id:
                raise ConfigurationError("The run has no source and no page IDs.")
            ids = [stub.id for stub in _notion.list_source(self.session, source_id)]
        if len(ids) > self.max_pages:
            raise ConfigurationError(
                f"The source has {len(ids)} pages; MAX_PAGES_PER_RUN is "
                f"{self.max_pages}. Import fewer pages at a time."
            )
        return ids

    def plan(self, source_id: str | None) -> Plan:
        ids = self.discover(source_id)
        items = [self.plan_page(page_id) for page_id in ids]
        if not self.options.page_ids and self.options.config is not None:
            items.extend(self.orphans(set(ids)))
        plan = Plan(self.importer.key, len(ids), items)
        plan.check_totals()
        return plan

    def orphans(self, seen: set[str]) -> Iterable[PlanItem]:
        rows = ImportedPage.objects.filter(config=self.options.config).exclude(
            notion_page_id__in=seen
        )
        for row in rows.select_related("page"):
            yield PlanItem(
                notion_page_id=row.notion_page_id,
                title=row.page.title,
                action=Action.ORPHANED,
                reason="Not in the Notion source any more. Nothing is changed.",
                page_id=row.page_id,
            )

    # --- One page ------------------------------------------------------------

    def plan_page(self, page_id: str) -> PlanItem:
        item = PlanItem(notion_page_id=page_id)
        report = Report()
        try:
            source = _notion.read_page(self.session, page_id)
            item.source_last_edited = source.last_edited_time
            self._plan_source(item, source, report)
        except Skip as skip:
            item.action = Action.SKIP
            item.reason = skip.reason
        except (SourceError, ContentError) as error:
            item.action = Action.ERROR
            item.reason = str(error)
        item.warnings = list(dict.fromkeys([*report.warnings, *item.warnings]))
        item.dropped = dict(sorted(report.dropped.items()))
        if item.action != Action.ERROR:
            item.fingerprint = self.fingerprint(item)
        return item

    def _plan_source(
        self, item: PlanItem, source: _notion.SourcePage, report: Report
    ) -> None:
        importer = self.importer
        title_reader = importer.fields.get("title")
        if isinstance(title_reader, Title):
            prop = source.properties.get(title_reader.property)
            item.title = as_text(prop).strip() if prop else ""
        if source.in_trash:
            raise Skip("The page is in the Notion trash.")
        if item.title and item.title.strip() in importer.skip_titles:
            raise Skip("Title is in skip_titles.")
        item.status, publishable = _policy.status_gate(
            importer.status,
            source.properties,
            force=self.options.force,
            allow=self.options.allow_statuses,
        )
        payload = self.map_fields(source, report)
        item.payload = payload
        existing = (
            ImportedPage.objects.filter(notion_page_id=source.id)
            .select_related("page")
            .first()
        )
        item.source_hash = _policy.digest(
            _policy.payload_snapshot(importer, payload, _policy.source_image_keys())
        )
        snapshot = _policy.payload_snapshot(importer, payload, image_keys())
        if existing is None:
            self._plan_create(item, payload, publishable)
        else:
            self._plan_existing(item, existing, payload, snapshot, publishable)

    def map_fields(self, source: _notion.SourcePage, report: Report) -> dict[str, Any]:
        model = self.importer.page_model
        assert model is not None  # noqa: S101
        ctx = _PropContext(self, report)
        payload: dict[str, Any] = {}
        for name, reader in self.importer.fields.items():
            value = reader.read(source, ctx, model._meta.get_field(name))
            if value is not MISSING:
                payload[name] = value
        body_field = self.importer.body_field
        if body_field:
            nodes = _policy.body_nodes(self.importer, convert(source.blocks))
            for warning in _policy.markdown_table_warnings(nodes):
                report.warn(warning)
            field_def = model._meta.get_field(body_field)
            mctx = MapContext(
                colors=self.colors,
                resolve_page=self.resolve_link,
                import_images=self.import_images,
                _stream_block=getattr(field_def, "stream_block", None),
                report=report,
            )
            if isinstance(field_def, StreamField):
                payload[body_field] = self.importer.get_body_mapper().map(nodes, mctx)
            elif isinstance(field_def, RichTextField):
                payload[body_field] = mctx.flow(nodes, field_def.features)
        return payload

    def parent(self) -> Page:
        if self._parent is None:
            self._parent = self.importer.get_parent()
        return self._parent

    def _plan_create(
        self, item: PlanItem, payload: dict[str, Any], publishable: bool
    ) -> None:
        parent = self.parent()
        item.parent_id = parent.pk
        slug = payload.get("slug")
        if slug and parent.get_children().filter(slug=slug).exists():
            raise Skip(f'A page under the parent already has the slug "{slug}".')
        item.action = Action.CREATE
        item.publish, item.publish_reason = self.publish_decision(
            publishable, parent=parent
        )

    def _plan_existing(
        self,
        item: PlanItem,
        existing: ImportedPage,
        payload: dict[str, Any],
        snapshot: dict[str, Any],
        publishable: bool,
    ) -> None:
        importer = self.importer
        page = existing.page.specific
        item.page_id = page.pk
        if page.alias_of_id is not None:
            item.action = Action.ERROR
            item.reason = (
                "The target page has become an alias; aliases are not updated."
            )
            return
        if not isinstance(page, importer.page_model):  # type: ignore[arg-type]
            item.action = Action.ERROR
            item.reason = (
                f"The target page is a {type(page).__name__}, not a "
                f"{importer.page_model.__name__}."  # type: ignore[union-attr]
            )
            return
        slug = payload.get("slug")
        if slug and slug != page.slug and not importer.allow_slug_change:
            raise Skip(
                f'Slug would change from "{page.slug}" to "{slug}"; that needs a '
                "Wagtail move and redirect."
            )
        latest = page.get_latest_revision()
        latest_obj = page.get_latest_revision_as_object()
        owned = _policy.owned_snapshot(importer, latest_obj, image_keys())
        owned_hash = _policy.digest(owned)
        item.base_revision_id = latest.pk if latest else None
        item.owned_hash = owned_hash
        notion_changed = (
            self.options.rerender or item.source_hash != existing.source_hash
        )

        if existing.wagtail_hash is None:
            # Unbaselined: no proof of what was last written by this package.
            keys = list(snapshot)
            current = {k: owned[k] for k in keys}
            if current == snapshot:
                item.action = Action.NO_OP
                item.adopt = True
                item.reason = "Adopted: the page already matches Notion."
                return
            if not self.options.overwrite_wagtail_edits:
                raise Skip("No import baseline; Wagtail content differs from Notion.")
            item.wagtail_edited = True
            item.replaced_fields = sorted(k for k in keys if current[k] != snapshot[k])
            self._plan_update(item, existing, page, latest, publishable)
            return

        wagtail_changed = owned_hash != existing.wagtail_hash
        item.wagtail_edited = wagtail_changed
        if not notion_changed:
            if wagtail_changed:
                item.action = Action.NO_OP
                item.reason = "Edited in Wagtail; no Notion change."
                return
            item.publish, item.publish_reason = self.publish_decision(
                publishable, page=page
            )
            own_revision = latest is not None and latest.pk == existing.last_revision_id
            not_live = latest is not None and page.live_revision_id != latest.pk
            if item.publish and own_revision and not_live:
                item.action = Action.PUBLISH
                return
            item.action = Action.NO_OP
            item.publish = False
            return
        if wagtail_changed:
            if not self.options.overwrite_wagtail_edits:
                raise Skip(wagtail_edit_reason(latest))
            item.replaced_fields = sorted(
                k for k in snapshot if owned.get(k) != snapshot[k]
            )
        self._plan_update(item, existing, page, latest, publishable)

    def _plan_update(
        self,
        item: PlanItem,
        existing: ImportedPage,
        page: Page,
        latest: Revision | None,
        publishable: bool,
    ) -> None:
        item.action = Action.UPDATE
        item.publish, item.publish_reason = self.publish_decision(
            publishable, page=page
        )
        if item.publish and latest is not None:
            builds_on_own = latest.pk in (
                page.live_revision_id,
                existing.last_revision_id,
            )
            if not builds_on_own:
                item.publish = False
                item.publish_reason = (
                    "unpublished Wagtail changes in fields the importer does not own"
                )

    def publish_decision(
        self,
        publishable: bool,
        *,
        page: Page | None = None,
        parent: Page | None = None,
    ) -> tuple[bool, str]:
        if not self.options.publish:
            return False, "publish not requested"
        if self.options.force or not publishable:
            return (
                False,
                "status is not publishable"
                if not publishable
                else "forced runs never publish",
            )
        actor = self.options.actor
        if actor is None or not actor.is_active:
            return False, "no user to publish as"
        if page is not None:
            allowed = page.permissions_for_user(actor).can_publish()
        else:
            assert parent is not None  # noqa: S101
            allowed = parent.permissions_for_user(actor).can_publish_subpage()
        if not allowed:
            return False, f"{actor.get_username()} cannot publish this page"
        return True, "status is publishable"

    def fingerprint(self, item: PlanItem) -> str:
        config = self.options.config
        return _policy.digest(
            [
                item.source_hash,
                item.source_last_edited.isoformat()
                if item.source_last_edited
                else None,
                str(item.action),
                item.page_id,
                item.base_revision_id,
                item.owned_hash,
                item.status,
                item.publish,
                self.importer.key,
                config.version if config else None,
            ]
        )

    # --- Lookups used while mapping -----------------------------------------

    def resolve_link(self, notion_id: str) -> int | None:
        if notion_id not in self._page_links:
            row = ImportedPage.objects.filter(notion_page_id=notion_id).first()
            self._page_links[notion_id] = row.page_id if row else None
        return self._page_links[notion_id]

    def notion_title(self, notion_id: str) -> str:
        """The title of a related Notion page (one read, cached)."""
        page_id = canonical_id(notion_id)
        if page_id is None:
            return ""
        if page_id not in self._titles:
            source = _notion.read_title(self.session, page_id)
            self._titles[page_id] = source
        return self._titles[page_id]

    def find_pages(
        self,
        model: type[Page],
        values: list[str],
        notion_ids: list[str],
        match: str,
        parent: Page | None,
    ) -> list[int]:
        found: list[int] = []
        for raw_id in notion_ids:
            canonical = canonical_id(raw_id)
            row = (
                ImportedPage.objects.filter(notion_page_id=canonical).first()
                if canonical
                else None
            )
            if row is not None and isinstance(row.page.specific, model):
                found.append(row.page_id)
                continue
            title = self.notion_title(raw_id)
            if not title:
                raise Skip(f"A related Notion page ({raw_id}) has no title.")
            values = [*values, title]
        for value in values:
            pages = model.objects.all()
            if parent is not None:
                pages = pages.child_of(parent)
            if match == "slug":
                pages = pages.filter(slug=value)
            else:
                pages = pages.filter(Q(title=value) | Q(draft_title=value))
            ids = list(pages.values_list("pk", flat=True).distinct()[:5])
            if not ids:
                raise Skip(f'No {model.__name__} matches "{value}".')
            if len(ids) > 1:
                listed = ", ".join(str(i) for i in ids)
                raise Skip(
                    f'"{value}" matches more than one {model.__name__} '
                    f"(page IDs {listed})."
                )
            found.append(ids[0])
        return found


def image_keys() -> _policy.ImageKey:
    """Image keys for comparing Notion content with Wagtail content."""
    return _policy.wagtail_image_keys(lambda key: _images.known([key]).get(key))


@dataclass
class _PropContext:
    planner: Planner
    report: Report

    def render(self, text: RichText, features: Sequence[str] | None) -> str:
        return Renderer(
            features_of(features),
            self.planner.colors,
            self.planner.resolve_link,
            self.report,
        ).inline(text)

    def warn(self, message: str) -> None:
        self.report.warn(message)

    def find_pages(
        self,
        model: type[Page],
        values: list[str],
        notion_ids: list[str],
        match: str,
        parent: Page | None,
    ) -> list[int]:
        return self.planner.find_pages(model, values, notion_ids, match, parent)

    def image(self, source_key: str, url: str, hosted: bool) -> Any:
        if not self.planner.import_images:
            self.report.drop("image")
            return MISSING
        return ImageRef(source_key, url, hosted)
