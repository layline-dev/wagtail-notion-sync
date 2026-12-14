"""Importers: what a site declares, and the registry of them."""

import enum
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol, runtime_checkable

from django.core.exceptions import FieldDoesNotExist
from django.utils.module_loading import autodiscover_modules
from wagtail.fields import RichTextField, StreamField
from wagtail.models import Page

from wagtail_notion_sync._props import Prop
from wagtail_notion_sync.body import BodyMapper, DefaultBodyMapper
from wagtail_notion_sync.exceptions import ConfigurationError


class Action(enum.StrEnum):
    """What a plan decides for one source page."""

    CREATE = "CREATE"
    UPDATE = "UPDATE"
    PUBLISH = "PUBLISH"
    NO_OP = "NO-OP"
    SKIP = "SKIP"
    ERROR = "ERROR"
    ORPHANED = "ORPHANED"
    # Reserved for later importer kinds; never emitted by 0.1.0.
    MOVE = "MOVE"
    REORDER = "REORDER"


@dataclass(frozen=True)
class StatusPolicy:
    """Which Notion statuses import, and which of those may publish.

    ``property`` is a select or status property. A page whose status is not
    in ``importable`` is skipped. ``publishable`` must be a subset of
    ``importable``; leave it empty for drafts only.
    """

    property: str
    importable: frozenset[str] = frozenset()
    publishable: frozenset[str] = frozenset()

    def __init__(
        self,
        property: str,
        importable: Iterable[str],
        publishable: Iterable[str] = (),
    ) -> None:
        object.__setattr__(self, "property", property)
        object.__setattr__(self, "importable", frozenset(importable))
        object.__setattr__(self, "publishable", frozenset(publishable))

    def problems(self) -> list[str]:
        out = []
        if not self.importable:
            out.append("status.importable is empty, so nothing would import")
        extra = self.publishable - self.importable
        if extra:
            out.append(
                "status.publishable has statuses that are not importable: "
                + ", ".join(sorted(extra))
            )
        return out


ParentResolver = Callable[[], Page]


@runtime_checkable
class Importer(Protocol):
    """What the runner needs from any importer kind."""

    key: str
    label: str
    kind: ClassVar[str]
    source_kind: ClassVar[str]
    actions: ClassVar[frozenset[Action]]

    def validate(self) -> list[str]: ...


class PageImporter:
    """Imports each page of a Notion data source as one Wagtail page.

    Subclass it, set the attributes below and decorate with `register`.
    """

    kind: ClassVar[str] = "page"
    source_kind: ClassVar[str] = "data_source"
    actions: ClassVar[frozenset[Action]] = frozenset(
        {
            Action.CREATE,
            Action.UPDATE,
            Action.PUBLISH,
            Action.NO_OP,
            Action.SKIP,
            Action.ERROR,
            Action.ORPHANED,
        }
    )

    key: ClassVar[str] = ""
    label: ClassVar[str] = ""
    page_model: ClassVar[type[Page] | None] = None
    # A callable returning the parent page, e.g. single_parent(IndexPage).
    parent: ClassVar[Any] = None
    status: ClassVar[StatusPolicy | None] = None
    import_images: ClassVar[bool] = True
    # None: the whole page is the body. "divider": the body starts after the
    # first divider. Any other text: the body starts after the first heading
    # with that text. A page without its boundary is skipped.
    body_start: ClassVar[str | None] = None
    # Headings whose sections (up to the next heading of the same or a higher
    # level) are left out of the body.
    skip_sections: ClassVar[tuple[str, ...]] = ()
    # Pages with these titles are skipped (templates, examples).
    skip_titles: ClassVar[tuple[str, ...]] = ()
    body_field: ClassVar[str | None] = None
    body_mapper: ClassVar[type[BodyMapper] | BodyMapper] = DefaultBodyMapper
    fields: ClassVar[dict[str, Prop]] = {}
    allow_slug_change: ClassVar[bool] = False

    @staticmethod
    def single_parent(model: type[Page]) -> ParentResolver:
        """Use the only page of ``model`` as the parent."""

        def resolve() -> Page:
            pages = list(model.objects.all()[:2])
            if len(pages) != 1:
                found = "none" if not pages else "more than one"
                raise ConfigurationError(
                    f"Expected exactly one {model.__name__} as the parent; "
                    f"found {found}."
                )
            return pages[0]

        return resolve

    def get_parent(self) -> Page:
        if self.parent is None:
            raise ConfigurationError(f"Importer {self.key!r} has no parent.")
        # Read from the class: a plain function stored on a class would
        # otherwise be bound as a method.
        resolver: ParentResolver = type(self).parent
        return resolver()

    def get_body_mapper(self) -> BodyMapper:
        mapper = self.body_mapper
        return mapper() if isinstance(mapper, type) else mapper

    def owned_fields(self) -> list[str]:
        """The page fields this importer writes, in a fixed order."""
        names = list(self.fields)
        if self.body_field:
            names.append(self.body_field)
        return names

    def validate(self) -> list[str]:
        """Problems with this importer's declaration (system check E002)."""
        problems: list[str] = []
        if not self.key or not isinstance(self.key, str):
            problems.append("has no key")
        model = self.page_model
        if not (isinstance(model, type) and issubclass(model, Page)):
            problems.append("page_model must be a Wagtail Page model")
            return problems
        if self.parent is None:
            problems.append("has no parent")
        if "title" not in self.fields:
            problems.append('fields must map "title"')
        for name, reader in self.fields.items():
            if not isinstance(reader, Prop):
                problems.append(f'field "{name}" is not a prop.* reader')
                continue
            try:
                model_field = model._meta.get_field(name)
            except FieldDoesNotExist:
                problems.append(f'field "{name}" does not exist on {model.__name__}')
                continue
            problem = reader.check(model_field)
            if problem:
                problems.append(f'field "{name}" {problem}')
        if self.body_field:
            try:
                body = model._meta.get_field(self.body_field)
            except FieldDoesNotExist:
                problems.append(
                    f'body_field "{self.body_field}" does not exist on {model.__name__}'
                )
            else:
                if not isinstance(body, StreamField | RichTextField):
                    problems.append(
                        f'body_field "{self.body_field}" must be a StreamField '
                        "or a RichTextField"
                    )
        mapper = self.body_mapper
        if not (
            isinstance(mapper, BodyMapper)
            or (isinstance(mapper, type) and issubclass(mapper, BodyMapper))
        ):
            problems.append("body_mapper must be a BodyMapper")
        if self.status is not None:
            problems.extend(self.status.problems())
        return problems


_registry: dict[str, PageImporter] = {}


def register[T: type[PageImporter]](importer_class: T) -> T:
    """Class decorator: register an importer under its ``key``."""
    instance = importer_class()
    key = instance.key
    if key in _registry and type(_registry[key]) is not importer_class:
        existing = type(_registry[key]).__qualname__
        raise ConfigurationError(
            f"Importer key {key!r} is already registered by {existing}."
        )
    _registry[key] = instance
    return importer_class


def unregister(key: str) -> None:
    _registry.pop(key, None)


def get_importer(key: str) -> PageImporter:
    try:
        return _registry[key]
    except KeyError:
        raise ConfigurationError(f"No importer is registered as {key!r}.") from None


def registered() -> list[PageImporter]:
    return list(_registry.values())


def autodiscover() -> None:
    """Import every installed app's ``notion_importers`` module."""
    autodiscover_modules("notion_importers")
