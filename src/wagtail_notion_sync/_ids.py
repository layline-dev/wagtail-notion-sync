"""Notion ID spellings.

Notion sends IDs dashed (8-4-4-4-12) in API responses and undashed in URLs.
Everything this package stores uses one canonical spelling: 32 lowercase hex
characters.
"""

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

_HEX = re.compile(r"[^0-9a-fA-F]")
_ID_IN_TEXT = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)
_NOTION_HOSTS = ("notion.so", "notion.site")
_ID_AT_END = re.compile(
    r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{32}|" + _ID_IN_TEXT.pattern + r")$"
)


def canonical_id(value: str | None) -> str | None:
    """The canonical spelling of a full Notion ID, or None if it is not one."""
    if not value:
        return None
    text = value.strip()
    if not _ID_IN_TEXT.fullmatch(text):
        return None
    return _HEX.sub("", text).lower()


def dashed_id(canonical: str) -> str:
    """The 8-4-4-4-12 spelling of a canonical ID, as the Notion API expects."""
    c = canonical
    return f"{c[:8]}-{c[8:12]}-{c[12:16]}-{c[16:20]}-{c[20:]}"


def extract_id(value: str | None) -> str | None:
    """A canonical ID from a bare ID, a dashed ID or a Notion URL.

    The first ID in a URL wins: share links put the page ID in the path and a
    view ID in the ``v=`` query parameter.
    """
    if not value:
        return None
    match = _ID_IN_TEXT.search(value.strip())
    if not match:
        return None
    return _HEX.sub("", match.group(0)).lower()


def is_notion_url(href: str) -> bool:
    host = (urlparse(href).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _NOTION_HOSTS)


def linked_page_id(item: dict[str, Any]) -> str | None:
    """The Notion page a rich-text item points at, if any.

    A page mention names it directly. A link points at a page when it is a
    Notion URL, either with the ID in the path or in a ``p`` parameter (the
    form Notion uses for pages opened as a peek).
    """
    if item.get("type") == "mention":
        mention = item.get("mention") or {}
        if mention.get("type") == "page":
            return canonical_id((mention.get("page") or {}).get("id"))
        return None
    href = item.get("href") or ((item.get("text") or {}).get("link") or {}).get("url")
    if not isinstance(href, str) or not is_notion_url(href):
        return None
    parsed = urlparse(href)
    for key in ("p", "pageId", "page_id"):
        for value in parse_qs(parsed.query).get(key, []):
            found = canonical_id(value)
            if found:
                return found
    # Page URLs end with the ID: /Some-Title-<32 hex>, or /<32 hex>.
    segment = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    match = _ID_AT_END.search(segment)
    return _HEX.sub("", match.group(0)).lower() if match else None
