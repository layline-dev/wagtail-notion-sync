"""Layer 1: the only module that talks to Notion, through django-notion-sync.

A run opens one `Reader` and reads each source page completely: its
properties (completing values Notion truncated in the page response) and its
block tree (children, synced-block sources and table rows).
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from notion_sync.api import Reader
from notion_sync.exceptions import NotionSyncError

from wagtail_notion_sync._ids import canonical_id, dashed_id
from wagtail_notion_sync.exceptions import SourceError

# Notion returns at most this many references for these property types in a
# page response. A value of exactly this length may have been cut short.
TRUNCATED_AT = 25
PAGINATED_TYPES = ("title", "rich_text", "relation", "people")

# A synced block that copies another reads its children from the original.
# Depth stops runaway nesting; Notion's own limit is lower in practice.
MAX_DEPTH = 12


@dataclass
class SourceBlock:
    """One Notion block with its children already read."""

    id: str
    type: str
    data: dict[str, Any]
    children: list["SourceBlock"] = field(default_factory=list)
    # The block whose children list this block appears in (for URL refresh).
    parent_id: str | None = None


@dataclass
class SourcePage:
    """A Notion page as the importer sees it."""

    id: str
    last_edited_time: datetime | None
    properties: dict[str, dict[str, Any]]
    blocks: list[SourceBlock]
    in_trash: bool = False
    url: str | None = None


@dataclass(frozen=True)
class SourceStub:
    """A page found by listing a data source, before it is read in full."""

    id: str
    last_edited_time: datetime | None


def _wrap(error: NotionSyncError, what: str) -> SourceError:
    return SourceError(f"Could not read {what} from Notion: {error}")


def list_source(session: Reader, data_source_id: str) -> Iterator[SourceStub]:
    """Every page in a data source, in Notion's order."""
    try:
        for page in session.query_pages(data_source_id=data_source_id):
            page_id = canonical_id(page.id)
            if page_id is None or page.in_trash:
                continue
            yield SourceStub(id=page_id, last_edited_time=page.last_edited_time)
    except NotionSyncError as error:
        raise _wrap(error, f"data source {data_source_id}") from error


def _complete(
    session: Reader, page_id: str, name: str, prop: dict[str, Any]
) -> dict[str, Any]:
    kind = prop.get("type")
    if kind not in PAGINATED_TYPES:
        return prop
    value = prop.get(kind)
    truncated = bool(prop.get("has_more")) or (
        isinstance(value, list) and len(value) >= TRUNCATED_AT
    )
    if not truncated or not prop.get("id"):
        return prop
    items = list(session.iter_property_items(dashed_id(page_id), prop["id"]))
    return {**prop, kind: [item.get(kind) for item in items], "has_more": False}


def _read_children(session: Reader, block_id: str, depth: int) -> list[SourceBlock]:
    if depth > MAX_DEPTH:
        raise SourceError(f"Block {block_id} is nested more than {MAX_DEPTH} deep.")
    blocks: list[SourceBlock] = []
    for block in session.iter_block_children(block_id):
        node = SourceBlock(
            id=canonical_id(block.id) or block.id,
            type=block.type,
            data=dict(block.raw.get(block.type) or {}),
            parent_id=block_id,
        )
        if block.type == "synced_block":
            synced_from = (node.data.get("synced_from") or {}).get("block_id")
            source = synced_from or (block.id if block.has_children else None)
            if source:
                node.children = _read_children(session, source, depth + 1)
        elif block.has_children and block.type != "child_page":
            # A child page is its own page; its content is never inlined.
            node.children = _read_children(session, block.id, depth + 1)
        blocks.append(node)
    return blocks


def read_page(session: Reader, page_id: str) -> SourcePage:
    """Read one page: completed properties and the whole block tree."""
    try:
        page = session.get_page(dashed_id(page_id))
        properties = {
            name: _complete(session, page_id, name, prop)
            for name, prop in page.raw_properties.items()
        }
        blocks = _read_children(session, dashed_id(page_id), 0)
    except NotionSyncError as error:
        raise _wrap(error, f"page {page_id}") from error
    return SourcePage(
        id=page_id,
        last_edited_time=page.last_edited_time,
        properties=properties,
        blocks=blocks,
        in_trash=page.in_trash,
        url=page.url,
    )


def refresh_block(session: Reader, block: SourceBlock) -> SourceBlock | None:
    """Re-read a block through its parent's children, for a fresh file URL.

    Notion-hosted file URLs are signed and expire after about an hour.
    """
    if block.parent_id is None:
        return None
    try:
        for fresh in session.iter_block_children(block.parent_id):
            if canonical_id(fresh.id) == block.id:
                return SourceBlock(
                    id=block.id,
                    type=fresh.type,
                    data=dict(fresh.raw.get(fresh.type) or {}),
                    children=block.children,
                    parent_id=block.parent_id,
                )
    except NotionSyncError as error:
        raise _wrap(error, f"block {block.id}") from error
    return None


def refresh_property(session: Reader, page_id: str, name: str) -> dict[str, Any] | None:
    """Re-read one property of a page, for fresh file URLs."""
    try:
        page = session.get_page(dashed_id(page_id))
    except NotionSyncError as error:
        raise _wrap(error, f"page {page_id}") from error
    return page.raw_properties.get(name)


def read_title(session: Reader, page_id: str) -> str:
    """The plain-text title of a Notion page (for page references)."""
    try:
        page = session.get_page(dashed_id(page_id))
    except NotionSyncError as error:
        raise _wrap(error, f"page {page_id}") from error
    for prop in page.raw_properties.values():
        if prop.get("type") == "title":
            return "".join(
                str(item.get("plain_text") or "") for item in prop.get("title") or ()
            ).strip()
    return ""
