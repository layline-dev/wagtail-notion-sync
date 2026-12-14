"""Property readers: how a Notion property becomes a page field value.

Used through the public ``prop`` namespace, for example
``prop.title("Name", required=True)``. A reader returns `MISSING` for a blank
value, which leaves the page field as it is.
"""

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from django.db import models
from django.utils import timezone
from django.utils.text import slugify
from modelcluster.fields import ParentalManyToManyField
from taggit.managers import TaggableManager

from wagtail_notion_sync._ir import image_source
from wagtail_notion_sync._rich_text import RichText, plain_text

if TYPE_CHECKING:
    from wagtail.models import Page

    from wagtail_notion_sync._notion import SourcePage


TEXT_TYPES = (
    "title",
    "rich_text",
    "select",
    "status",
    "multi_select",
    "url",
    "email",
    "phone_number",
    "number",
    "formula",
    "unique_id",
)


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING: Any = _Missing()


class Skip(Exception):  # noqa: N818 (a control-flow signal, not an error)
    """The page cannot be imported for a reason the operator should see."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PropContext(Protocol):
    """Services a reader may use. Provided by the planner."""

    def render(self, text: RichText, features: Sequence[str] | None) -> str: ...

    def warn(self, message: str) -> None: ...

    def find_pages(
        self,
        model: type["Page"],
        values: list[str],
        notion_ids: list[str],
        match: str,
        parent: "Page | None",
    ) -> list[int]: ...

    def image(self, source_key: str, url: str, hosted: bool) -> Any: ...


@dataclass(frozen=True)
class Prop:
    """Base class of the property readers."""

    property: str
    required: bool = False

    # Which model field kinds a reader can fill, for system check E002.
    field_kinds: ClassVar[tuple[type[Any], ...]] = ()
    # Which Notion property types it reads (wagtail_notion_sync_check).
    notion_types: ClassVar[tuple[str, ...]] = TEXT_TYPES

    def raw(self, source: "SourcePage") -> dict[str, Any] | None:
        return source.properties.get(self.property)

    def read(self, source: "SourcePage", ctx: PropContext, field: Any) -> Any:
        prop = self.raw(source)
        if prop is None:
            if self.required:
                raise Skip(f'Required property "{self.property}" is missing.')
            ctx.warn(f'Property "{self.property}" is not in Notion.')
            return MISSING
        value = self.parse(prop, ctx, field)
        if value is MISSING and self.required:
            raise Skip(f'Required property "{self.property}" is empty.')
        return value

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        raise NotImplementedError

    def check(self, field: Any) -> str | None:
        """A problem with the target field, or None."""
        if self.field_kinds and not isinstance(field, self.field_kinds):
            kinds = ", ".join(k.__name__ for k in self.field_kinds)
            return f"needs a field of type {kinds}; got {type(field).__name__}"
        return None


def as_text(prop: dict[str, Any]) -> str:
    """The plain text of any text-like property."""
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if kind in ("title", "rich_text"):
        return plain_text(value)
    if kind in ("select", "status"):
        return str((value or {}).get("name") or "")
    if kind == "multi_select":
        return ", ".join(str(v.get("name") or "") for v in value or ())
    if kind in ("url", "email", "phone_number"):
        return str(value or "")
    if kind == "number":
        return "" if value is None else str(value)
    if kind == "formula":
        inner = value or {}
        result = inner.get(inner.get("type"))
        return "" if result is None else str(result)
    if kind == "unique_id":
        inner = value or {}
        number = inner.get("number")
        prefix = inner.get("prefix")
        if number is None:
            return ""
        return f"{prefix}-{number}" if prefix else str(number)
    return ""


@dataclass(frozen=True)
class Text(Prop):
    """Plain text from any text-like property, stripped."""

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        text = as_text(prop).strip()
        if not text:
            return MISSING
        max_length = getattr(field, "max_length", None)
        if max_length and len(text) > max_length:
            raise Skip(
                f'"{self.property}" is {len(text)} characters; the field allows '
                f"{max_length}."
            )
        return text


@dataclass(frozen=True)
class Title(Text):
    """The page title (Notion's title property)."""

    notion_types = ("title", "rich_text")


@dataclass(frozen=True)
class RichTextProp(Prop):
    """Formatted text from a title or text property, for a RichTextField."""

    notion_types = ("title", "rich_text")

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        kind = prop.get("type")
        if kind not in ("title", "rich_text"):
            return Text(self.property).parse(prop, ctx, field)
        text = RichText.of(prop.get(kind))
        if not text:
            return MISSING
        return f"<p>{ctx.render(text, getattr(field, 'features', None))}</p>"


@dataclass(frozen=True)
class Slug(Prop):
    """A URL slug: the property, or `source` (another property) slugified."""

    source: str | None = None

    def read(self, source: "SourcePage", ctx: PropContext, field: Any) -> Any:
        prop = self.raw(source)
        text = as_text(prop).strip() if prop else ""
        if not text and self.source:
            fallback = source.properties.get(self.source)
            text = as_text(fallback).strip() if fallback else ""
        if not text:
            if self.required:
                raise Skip(f'Slug property "{self.property}" is empty.')
            return MISSING
        slug = slugify(text, allow_unicode=True)
        if not slug:
            raise Skip(f'"{text}" does not make a valid slug.')
        max_length = getattr(field, "max_length", None) or 255
        return slug[:max_length].strip("-")


@dataclass(frozen=True)
class Date(Prop):
    """The start of a date property (or a date formula)."""

    field_kinds = (models.DateField,)

    notion_types = ("date", "formula", "created_time", "last_edited_time")

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        kind = prop.get("type")
        value = prop.get(kind) if isinstance(kind, str) else None
        if kind == "formula":
            value = (value or {}).get("date")
        elif kind in ("created_time", "last_edited_time"):
            value = {"start": value}
        start = (value or {}).get("start") if isinstance(value, dict) else None
        if not start:
            return MISSING
        try:
            parsed = dt.datetime.fromisoformat(start)
        except ValueError as error:
            raise Skip(
                f'"{self.property}" has an unreadable date {start!r}.'
            ) from error
        if isinstance(field, models.DateTimeField):
            # Stored and read back in UTC; the same form on both sides keeps
            # the Wagtail-edit comparison stable for any Notion offset. A
            # date without a time is midnight in the site's time zone.
            if parsed.tzinfo is None:
                parsed = timezone.make_aware(parsed, timezone.get_default_timezone())
            return parsed.astimezone(dt.UTC).isoformat()
        return parsed.date().isoformat()


@dataclass(frozen=True)
class Checkbox(Prop):
    field_kinds = (models.BooleanField,)

    notion_types = ("checkbox",)

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        return bool(prop.get("checkbox"))


@dataclass(frozen=True)
class Number(Prop):
    field_kinds = (
        models.IntegerField,
        models.FloatField,
        models.DecimalField,
    )

    notion_types = ("number",)

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        value = prop.get("number")
        if value is None:
            return MISSING
        if isinstance(field, models.IntegerField):
            if float(value) != int(value):
                raise Skip(
                    f'"{self.property}" is {value}; the field needs a whole number.'
                )
            return int(value)
        return value


@dataclass(frozen=True)
class MultiSelect(Prop):
    """Option names, for tags (a ClusterTaggableManager) or a JSON list."""

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        kind = prop.get("type")
        value = prop.get(kind) if isinstance(kind, str) else None
        if kind == "multi_select":
            names = [str(v.get("name") or "").strip() for v in value or ()]
        else:
            names = [n.strip() for n in as_text(prop).split(",")]
        names = sorted({n for n in names if n})
        return names if names else MISSING

    def check(self, field: Any) -> str | None:
        if _is_tag_manager(field) or isinstance(field, models.JSONField):
            return None
        return f"needs tags or a JSONField; got {type(field).__name__}"


def _is_tag_manager(field: Any) -> bool:
    return isinstance(field, TaggableManager)


@dataclass(frozen=True)
class PageRef(Prop):
    """A page found by title or slug: a relation, select or text property.

    For a relation, a related Notion page already imported is used directly;
    otherwise its title is matched. Zero or several matches is a skip.
    """

    model: Any = None
    match: str = "title"
    parent: Any = None
    many: bool = False

    notion_types = ("relation", *TEXT_TYPES)

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        kind = prop.get("type")
        notion_ids: list[str] = []
        values: list[str] = []
        if kind == "relation":
            notion_ids = [str(r.get("id")) for r in prop.get("relation") or () if r]
        elif kind == "multi_select" or (kind == "select" and self.many):
            values = [
                str(v.get("name") or "").strip()
                for v in (
                    prop.get(kind) if kind == "multi_select" else [prop.get(kind) or {}]
                )
                or ()
            ]
        else:
            text = as_text(prop).strip()
            values = [v.strip() for v in text.split(",")] if self.many else [text]
        values = [v for v in values if v]
        if not values and not notion_ids:
            return MISSING
        if not self.many and len(values) + len(notion_ids) > 1:
            raise Skip(f'"{self.property}" names more than one page.')
        parent = self.parent() if callable(self.parent) else self.parent
        found = ctx.find_pages(self.model, values, notion_ids, self.match, parent)
        return found if self.many else found[0]

    def check(self, field: Any) -> str | None:
        if self.many:
            if not isinstance(field, ParentalManyToManyField):
                found = type(field).__name__
                return f"prop.pages needs a ParentalManyToManyField; got {found}"
        elif not isinstance(field, models.ForeignKey):
            return f"prop.page needs a ForeignKey; got {type(field).__name__}"
        if self.match not in ("title", "slug"):
            return f'match must be "title" or "slug"; got {self.match!r}'
        return None


@dataclass(frozen=True)
class ImageProp(Prop):
    """The first image in a files property. Present but empty clears it."""

    field_kinds = (models.ForeignKey,)

    notion_types = ("files",)

    def parse(self, prop: dict[str, Any], ctx: PropContext, field: Any) -> Any:
        files = prop.get("files") if prop.get("type") == "files" else None
        if not files:
            return None
        source = image_source(files[0])
        if source is None:
            ctx.warn(f'"{self.property}" has a file Notion did not give a URL for.')
            return MISSING
        return ctx.image(*source)


class _Namespace:
    """The ``prop`` namespace: one function per property reader."""

    @staticmethod
    def title(property: str, *, required: bool = True) -> Title:
        return Title(property, required)

    @staticmethod
    def text(property: str, *, required: bool = False) -> Text:
        return Text(property, required)

    @staticmethod
    def rich_text(property: str, *, required: bool = False) -> RichTextProp:
        return RichTextProp(property, required)

    @staticmethod
    def slug(
        property: str, *, source: str | None = None, required: bool = False
    ) -> Slug:
        return Slug(property, required, source=source)

    @staticmethod
    def date(property: str, *, required: bool = False) -> Date:
        return Date(property, required)

    @staticmethod
    def checkbox(property: str) -> Checkbox:
        return Checkbox(property)

    @staticmethod
    def number(property: str, *, required: bool = False) -> Number:
        return Number(property, required)

    @staticmethod
    def multi_select(property: str, *, required: bool = False) -> MultiSelect:
        return MultiSelect(property, required)

    @staticmethod
    def page(
        property: str,
        *,
        model: Any,
        match: str = "title",
        parent: Any = None,
        required: bool = False,
    ) -> PageRef:
        return PageRef(property, required, model=model, match=match, parent=parent)

    @staticmethod
    def pages(
        property: str,
        *,
        model: Any,
        match: str = "title",
        parent: Any = None,
        required: bool = False,
    ) -> PageRef:
        return PageRef(
            property, required, model=model, match=match, parent=parent, many=True
        )

    @staticmethod
    def image(property: str, *, required: bool = False) -> ImageProp:
        return ImageProp(property, required)


prop = _Namespace()
