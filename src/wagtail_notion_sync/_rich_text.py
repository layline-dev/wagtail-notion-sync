"""Layer 2: Notion rich text to Wagtail rich-text HTML.

Only HTML this module builds reaches a rich-text field: every text run is
escaped, and an annotation becomes markup only when the target field has the
matching Wagtail feature enabled. Anything else is dropped and counted.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from html import escape
from typing import Any
from urllib.parse import urlparse

from wagtail_notion_sync._conf import ALL_COLORS, RichTextColors
from wagtail_notion_sync._ids import is_notion_url, linked_page_id

# Notion annotation -> (Wagtail feature, tag in Wagtail's database format).
# Applied innermost first, so code sits inside bold, as Wagtail writes it.
ANNOTATIONS = (
    ("code", "code", "code"),
    ("strikethrough", "strikethrough", "s"),
    ("italic", "italic", "i"),
    ("bold", "bold", "b"),
)
SAFE_SCHEMES = ("http", "https", "mailto", "tel")

# Resolves a canonical Notion page ID to a Wagtail page ID, or None.
PageResolver = Callable[[str], int | None]


@dataclass
class Report:
    """What a conversion dropped or could not resolve, for the plan line."""

    dropped: Counter[str] = field(default_factory=Counter)
    warnings: list[str] = field(default_factory=list)

    def drop(self, what: str, count: int = 1) -> None:
        self.dropped[what] += count

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def merge(self, other: "Report") -> None:
        self.dropped.update(other.dropped)
        for message in other.warnings:
            self.warn(message)


@dataclass(frozen=True)
class RichText:
    """A Notion rich-text array, kept raw until a mapper renders it."""

    items: tuple[dict[str, Any], ...]

    @classmethod
    def of(cls, items: Iterable[dict[str, Any]] | None) -> "RichText":
        return cls(tuple(items or ()))

    @property
    def plain(self) -> str:
        return "".join(str(item.get("plain_text") or "") for item in self.items)

    def __bool__(self) -> bool:
        return bool(self.plain.strip())


@dataclass
class Renderer:
    """Renders rich text for one target field's feature list."""

    features: frozenset[str]
    colors: RichTextColors
    resolve_page: PageResolver
    report: Report

    def inline(self, text: RichText) -> str:
        """Inline HTML (no block wrapper) for a rich-text array."""
        return "".join(self._item(item) for item in text.items)

    def block(self, tag: str, text: RichText) -> str:
        return f"<{tag}>{self.inline(text)}</{tag}>"

    def _item(self, item: dict[str, Any]) -> str:
        kind = item.get("type")
        plain = str(item.get("plain_text") or "")
        if kind == "equation":
            self.report.drop("equation")
            return self._newlines(escape(plain, quote=False))
        html = self._newlines(escape(plain, quote=False))
        annotations = item.get("annotations") or {}
        if annotations.get("underline"):
            self.report.drop("underline")
        for name, feature, tag in ANNOTATIONS:
            if not annotations.get(name):
                continue
            if feature in self.features:
                html = f"<{tag}>{html}</{tag}>"
            else:
                self.report.drop(name)
        html = self._color(html, annotations.get("color"))
        return self._link(html, item, plain)

    @staticmethod
    def _newlines(html: str) -> str:
        return html.replace("\n", "<br/>")

    def _color(self, html: str, color: object) -> str:
        if not isinstance(color, str) or color == "default":
            return html
        # Only Notion's own colour names ever reach a class attribute.
        if color not in ALL_COLORS:
            self.report.drop("color")
            return html
        feature = self.colors.feature_name(color)
        if self.colors.mode == "class" and feature in self.features:
            return f'<span class="{self.colors.class_name(color)}">{html}</span>'
        self.report.drop("color")
        return html

    def _link(self, html: str, item: dict[str, Any], plain: str) -> str:
        page_id = linked_page_id(item)
        href = item.get("href") or (
            ((item.get("text") or {}).get("link") or {}).get("url")
        )
        if item.get("type") == "mention" and page_id is None:
            mention = item.get("mention") or {}
            if mention.get("type") == "link_mention":
                href = (mention.get("link_mention") or {}).get("href")
            else:
                href = None
        if page_id is None and not href:
            return html
        if not plain.strip():
            return html
        if "link" not in self.features:
            self.report.drop("link")
            return html
        if page_id is not None:
            wagtail_id = self.resolve_page(page_id)
            if wagtail_id is None:
                self.report.warn(
                    f"Link to Notion page {page_id} not imported; kept as text."
                )
                return html
            return f'<a id="{wagtail_id}" linktype="page">{html}</a>'
        assert isinstance(href, str)  # noqa: S101 (narrowed above)
        if is_notion_url(href):
            self.report.warn(f"Notion link {href!r} is not a page; kept as text.")
            return html
        if urlparse(href).scheme.lower() not in SAFE_SCHEMES:
            self.report.drop("unsafe link")
            return html
        return f'<a href="{escape(href, quote=True)}">{html}</a>'


def plain_text(items: Sequence[dict[str, Any]] | None) -> str:
    return "".join(str(item.get("plain_text") or "") for item in items or ())
