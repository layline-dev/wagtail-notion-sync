"""Layer 2: Notion blocks to an intermediate representation (IR).

Body mappers work on these nodes, not on Notion JSON, so a mapper never needs
to know how Notion nests lists, synced blocks or tables.
"""

from dataclasses import dataclass, field
from typing import Any

from wagtail_notion_sync._notion import SourceBlock
from wagtail_notion_sync._rich_text import RichText


@dataclass
class Node:
    """Base class of every IR node."""

    block_id: str


@dataclass
class Paragraph(Node):
    text: RichText
    color: str = "default"


@dataclass
class Heading(Node):
    # Notion heading_1 is level 1, and so on. Mappers decide the HTML level.
    level: int
    text: RichText
    color: str = "default"
    # A toggleable heading keeps its hidden content here.
    children: list[Node] = field(default_factory=list)


@dataclass
class ListItem(Node):
    text: RichText
    children: list[Node] = field(default_factory=list)


@dataclass
class List(Node):
    """Consecutive list items of one kind, grouped as Notion displays them."""

    ordered: bool
    items: list[ListItem] = field(default_factory=list)


@dataclass
class Quote(Node):
    text: RichText
    color: str = "default"
    children: list[Node] = field(default_factory=list)


@dataclass
class Callout(Node):
    text: RichText
    icon: str = ""
    color: str = "default"
    children: list[Node] = field(default_factory=list)


@dataclass
class Code(Node):
    text: str
    language: str = ""
    caption: RichText = field(default_factory=lambda: RichText(()))


@dataclass
class Table(Node):
    rows: list[list[RichText]]
    header_row: bool = False
    header_column: bool = False


@dataclass
class Image(Node):
    # Notion-hosted files are keyed by path without the signed query string,
    # so a re-signed URL still finds the same image.
    source_key: str
    url: str
    hosted: bool
    caption: RichText = field(default_factory=lambda: RichText(()))
    block: SourceBlock | None = None


@dataclass
class Divider(Node):
    pass


@dataclass
class Toggle(Node):
    text: RichText
    children: list[Node] = field(default_factory=list)


@dataclass
class Unsupported(Node):
    type: str
    data: dict[str, Any] = field(default_factory=dict)


LIST_TYPES = {"bulleted_list_item": False, "numbered_list_item": True}
TEXT_TYPES = ("paragraph", "quote", "callout", "toggle")


def _text(block: SourceBlock) -> RichText:
    return RichText.of(block.data.get("rich_text"))


def _color(block: SourceBlock) -> str:
    color = block.data.get("color")
    return color if isinstance(color, str) else "default"


def image_source(data: dict[str, Any]) -> tuple[str, str, bool] | None:
    """(source key, URL, Notion-hosted) for a Notion file object, or None."""
    kind = data.get("type")
    if kind == "file":
        url = (data.get("file") or {}).get("url")
        hosted = True
    elif kind == "external":
        url = (data.get("external") or {}).get("url")
        hosted = False
    else:
        return None
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        return None
    # A signed URL changes every hour; its path does not.
    key = url.split("?", 1)[0] if hosted else url
    return key, url, hosted


def convert(blocks: list[SourceBlock]) -> list[Node]:
    """Convert a block tree to IR nodes, grouping list items into lists."""
    nodes: list[Node] = []
    for block in blocks:
        if block.type in LIST_TYPES:
            ordered = LIST_TYPES[block.type]
            item = ListItem(block.id, _text(block), convert(block.children))
            last = nodes[-1] if nodes else None
            if isinstance(last, List) and last.ordered == ordered:
                last.items.append(item)
            else:
                nodes.append(List(block.id, ordered, [item]))
            continue
        nodes.extend(_convert_one(block))
    return nodes


def _convert_one(block: SourceBlock) -> list[Node]:
    data = block.data
    kind = block.type
    if kind == "paragraph":
        # Indented content under a paragraph is shown after it.
        return [Paragraph(block.id, _text(block), _color(block))] + convert(
            block.children
        )
    if kind in ("heading_1", "heading_2", "heading_3", "heading_4"):
        children = convert(block.children) if data.get("is_toggleable") else []
        return [Heading(block.id, int(kind[-1]), _text(block), _color(block), children)]
    if kind == "quote":
        return [Quote(block.id, _text(block), _color(block), convert(block.children))]
    if kind == "callout":
        icon = data.get("icon") or {}
        emoji = icon.get("emoji") if icon.get("type") == "emoji" else ""
        return [
            Callout(
                block.id,
                _text(block),
                str(emoji or ""),
                _color(block),
                convert(block.children),
            )
        ]
    if kind == "code":
        return [
            Code(
                block.id,
                RichText.of(data.get("rich_text")).plain,
                str(data.get("language") or ""),
                RichText.of(data.get("caption")),
            )
        ]
    if kind == "table":
        rows = [
            [RichText.of(cell) for cell in (row.data.get("cells") or [])]
            for row in block.children
            if row.type == "table_row"
        ]
        return [
            Table(
                block.id,
                rows,
                bool(data.get("has_column_header")),
                bool(data.get("has_row_header")),
            )
        ]
    if kind == "image":
        source = image_source(data)
        if source is None:
            return [Unsupported(block.id, "image", data)]
        key, url, hosted = source
        return [
            Image(block.id, key, url, hosted, RichText.of(data.get("caption")), block)
        ]
    if kind == "divider":
        return [Divider(block.id)]
    if kind == "toggle":
        return [Toggle(block.id, _text(block), convert(block.children))]
    if kind in ("synced_block", "column_list", "column"):
        # Containers with no content of their own: their children, in order.
        return convert(block.children)
    return [Unsupported(block.id, kind, data)]
