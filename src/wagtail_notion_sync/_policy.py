"""Layer 4: import rules that do not touch the database or Notion.

Status gate, body boundary, skipped sections, and the owned-content snapshot
used for both change detection and the Wagtail-edit rule.
"""

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Any

from django.db import models
from modelcluster.fields import ParentalManyToManyField
from taggit.managers import TaggableManager
from wagtail import blocks
from wagtail.admin.rich_text.converters.contentstate import ContentstateConverter
from wagtail.fields import RichTextField, StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.images.models import AbstractImage
from wagtail.models import Page
from wagtail.rich_text import RichText as WagtailRichText

from wagtail_notion_sync._importer import PageImporter, StatusPolicy
from wagtail_notion_sync._ir import Divider, Heading, Node, Paragraph
from wagtail_notion_sync._props import Skip, as_text
from wagtail_notion_sync.body import ImageRef, features_of

# --- Status -----------------------------------------------------------------


def read_status(policy: StatusPolicy, properties: dict[str, Any]) -> str:
    prop = properties.get(policy.property)
    return as_text(prop).strip() if prop else ""


def status_gate(
    policy: StatusPolicy | None,
    properties: dict[str, Any],
    *,
    force: bool = False,
    allow: Sequence[str] = (),
) -> tuple[str, bool]:
    """(status, publishable). Raises Skip when the status may not import.

    ``force`` and ``allow`` admit other statuses as drafts only: they never
    make a page publishable.
    """
    if policy is None:
        return "", True
    status = read_status(policy, properties)
    if status in policy.importable:
        return status, status in policy.publishable
    if force or status in allow:
        return status, False
    shown = status or "(empty)"
    raise Skip(f'Status "{shown}" is not importable.')


# --- Body boundary and sections --------------------------------------------


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def body_nodes(importer: PageImporter, nodes: list[Node]) -> list[Node]:
    """The part of the page that is the body, without skipped sections."""
    start = importer.body_start
    if start:
        for index, node in enumerate(nodes):
            if start == "divider" and isinstance(node, Divider):
                nodes = nodes[index + 1 :]
                break
            if (
                start != "divider"
                and isinstance(node, Heading)
                and _norm(node.text.plain) == _norm(start)
            ):
                nodes = nodes[index + 1 :]
                break
        else:
            raise Skip(f'No body boundary ("{start}") on the page.')
    skip = {_norm(title) for title in importer.skip_sections}
    if not skip:
        return nodes
    out: list[Node] = []
    skipping_level: int | None = None
    for node in nodes:
        if isinstance(node, Heading):
            if skipping_level is not None and node.level <= skipping_level:
                skipping_level = None
            if skipping_level is None and _norm(node.text.plain) in skip:
                skipping_level = node.level
                continue
        if skipping_level is None:
            out.append(node)
    return out


_TABLE_LINE = re.compile(r"^\s*\|.*\|\s*$")


def markdown_table_warnings(nodes: list[Node]) -> list[str]:
    """Warn about paragraphs that look like Markdown tables pasted as text."""
    out = []
    for node in nodes:
        if isinstance(node, Paragraph):
            lines = [line for line in node.text.plain.splitlines() if line.strip()]
            if len(lines) >= 2 and all(_TABLE_LINE.match(line) for line in lines):
                out.append(
                    "A paragraph looks like a Markdown table; use a Notion table."
                )
    return out


# --- Owned-content snapshot -------------------------------------------------

ImageKey = Callable[[Any], Any]


@lru_cache(maxsize=64)
def _converter(features: tuple[str, ...]) -> ContentstateConverter:
    return ContentstateConverter(list(features))


def canonical_rich_text(html: str, features: Sequence[str] | None) -> str:
    """The HTML the Wagtail editor would save for ``html``.

    The Draftail widget loads HTML to contentstate and saves it back. Running
    the same round trip here means an unchanged editor save hashes the same.
    """
    if not html:
        return ""
    names = tuple(sorted(features_of(features)))
    converter = _converter(names)
    result: str = converter.to_database_format(converter.from_database_format(html))
    # Wagtail gives each text block a random key on first save and keeps it
    # afterwards. Like StreamField block IDs, keys are structure, not content.
    return _BLOCK_KEY.sub("", result)


_BLOCK_KEY = re.compile(r' data-block-key="[^"]*"')


def walk(block: Any, value: Any, image: ImageKey) -> Any:
    """Normalise StreamField data in stored (JSON) form.

    Structural IDs (on stream children and list items) are dropped; keys named
    ``id`` inside a block's own value are content and kept. Missing struct
    children get their defaults, as `to_python` would. Rich text is
    canonicalised for its block's features, and images go through ``image``.
    """
    if isinstance(block, blocks.StreamBlock):
        out = []
        for child in value or ():
            if not isinstance(child, dict):
                continue
            name = child.get("type")
            child_block = block.child_blocks.get(name)
            if child_block is None:
                out.append({"type": name, "value": child.get("value")})
                continue
            out.append(
                {"type": name, "value": walk(child_block, child.get("value"), image)}
            )
        return out
    if isinstance(block, blocks.StructBlock):
        source = value if isinstance(value, dict) else {}
        result = {}
        for name, child_block in block.child_blocks.items():
            if name in source:
                result[name] = walk(child_block, source[name], image)
            else:
                default = child_block.get_prep_value(child_block.get_default())
                result[name] = walk(child_block, default, image)
        return result
    if isinstance(block, blocks.ListBlock):
        items = []
        for item in value or ():
            if (
                isinstance(item, dict)
                and item.get("type") == "item"
                and "value" in item
            ):
                item = item["value"]
            items.append(walk(block.child_block, item, image))
        return items
    if isinstance(block, blocks.RichTextBlock):
        if isinstance(value, WagtailRichText):
            value = value.source
        return canonical_rich_text(str(value or ""), block.features)
    if isinstance(block, ImageChooserBlock):
        return image(value)
    return _jsonable(value)


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, models.Model):
        return value.pk
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


def _image_pk(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, AbstractImage):
        return int(value.pk)
    return int(value)


def source_image_keys() -> ImageKey:
    """Images as Notion source keys: for detecting changes on the Notion side.

    Independent of what has been downloaded, so the hash of an unchanged
    Notion page stays the same before and after its images are imported.
    """

    def key(value: Any) -> Any:
        if isinstance(value, ImageRef):
            return value.source_key
        pk = _image_pk(value)
        return None if pk is None else f"image:{pk}"

    return key


def wagtail_image_keys(lookup: Callable[[str], int | None]) -> ImageKey:
    """Images as Wagtail image IDs: for comparing with a page's content.

    A Notion image already imported compares as the Wagtail image it became
    (``lookup`` maps a source key to an image ID). Two Notion files with the
    same bytes share one Wagtail image, so source keys would not compare.
    """

    def key(value: Any) -> Any:
        if isinstance(value, ImageRef):
            pk = lookup(value.source_key)
            return (
                f"image:{pk}" if pk is not None else f"notion-image:{value.source_key}"
            )
        pk = _image_pk(value)
        return None if pk is None else f"image:{pk}"

    return key


def _is_image_fk(field: models.Field[Any, Any]) -> bool:
    model = getattr(field, "related_model", None)
    return isinstance(model, type) and issubclass(model, AbstractImage)


def field_value(page: Page, name: str, image: ImageKey) -> Any:
    """One owned field of a page object, normalised for hashing."""
    field = page._meta.get_field(name)
    if isinstance(field, StreamField):
        stream = getattr(page, name)
        raw = field.stream_block.get_prep_value(stream)
        return walk(field.stream_block, raw, image)
    if isinstance(field, RichTextField):
        return canonical_rich_text(getattr(page, name) or "", field.features)
    if isinstance(field, TaggableManager):
        return sorted(tag.name for tag in getattr(page, name).all())
    if isinstance(field, ParentalManyToManyField):
        return sorted(obj.pk for obj in getattr(page, name).all())
    if isinstance(field, models.ForeignKey):
        pk = getattr(page, field.attname)
        if _is_image_fk(field):
            return image(pk)
        return pk
    return _jsonable(field.value_from_object(page))


def owned_snapshot(
    importer: PageImporter,
    page: Page,
    image: ImageKey,
    names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The importer-owned content of a page object (a page or a revision)."""
    return {
        name: field_value(page, name, image)
        for name in (names if names is not None else importer.owned_fields())
    }


def payload_snapshot(
    importer: PageImporter, payload: dict[str, Any], image: ImageKey
) -> dict[str, Any]:
    """A mapped Notion payload in the same form as `owned_snapshot`."""
    model = importer.page_model
    assert model is not None  # noqa: S101
    out: dict[str, Any] = {}
    for name, value in payload.items():
        field = model._meta.get_field(name)
        if isinstance(field, StreamField):
            out[name] = walk(field.stream_block, value, image)
        elif isinstance(field, RichTextField):
            out[name] = canonical_rich_text(value or "", field.features)
        elif isinstance(field, models.ForeignKey) and _is_image_fk(field):
            out[name] = image(value)
        elif isinstance(field, TaggableManager | ParentalManyToManyField):
            out[name] = sorted(value)
        else:
            out[name] = _jsonable(value)
    return out


def digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()
