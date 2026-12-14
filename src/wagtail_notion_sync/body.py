"""Layer 3 (public): body mappers turn IR nodes into StreamField data.

A mapper returns StreamField data in its stored (JSON) form: a list of
``{"type": name, "value": value}`` dicts, rich text as HTML strings. Images
are `ImageRef` placeholders; they are downloaded and replaced by image IDs
only when a run applies, so a preview never downloads anything.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from wagtail import blocks
from wagtail.images.blocks import ImageChooserBlock
from wagtail.rich_text import features as feature_registry

from wagtail_notion_sync._conf import ALL_COLORS, RichTextColors, get_settings
from wagtail_notion_sync._ir import (
    Callout,
    Code,
    Divider,
    Heading,
    Image,
    List,
    ListItem,
    Node,
    Paragraph,
    Quote,
    Table,
    Toggle,
    Unsupported,
)
from wagtail_notion_sync._rich_text import PageResolver, Renderer, Report, RichText

__all__ = [
    "BodyMapper",
    "Callout",
    "Code",
    "DefaultBodyMapper",
    "Divider",
    "Heading",
    "Image",
    "ImageRef",
    "List",
    "ListItem",
    "MapContext",
    "Node",
    "NotionBodyBlock",
    "Paragraph",
    "Quote",
    "RichText",
    "Table",
    "Toggle",
    "Unsupported",
    "color_features",
]


def color_features() -> list[str]:
    """Rich-text feature names for every Notion colour.

    Add them to a field's or block's ``features`` to keep Notion colours as
    classed spans there, with ``RICH_TEXT_COLORS["MODE"] = "class"``.
    """
    colors = get_settings().rich_text_colors
    return [colors.feature_name(color) for color in ALL_COLORS]


def features_of(features: Sequence[str] | None) -> frozenset[str]:
    """A field's effective feature names (None means Wagtail's defaults)."""
    if features is None:
        return frozenset(feature_registry.get_default_features())
    return frozenset(features)


@dataclass(frozen=True)
class ImageRef:
    """An image from Notion, not yet downloaded.

    Return it as an ``ImageChooserBlock`` value; it becomes a Wagtail image
    when the run is applied. ``source_key`` and ``url`` are informational.
    """

    source_key: str
    url: str
    hosted: bool
    # The IR node, kept so an expired signed URL can be refreshed. Private.
    _node: Image | None = field(default=None, compare=False, hash=False, repr=False)

    def to_json(self) -> dict[str, str]:
        return {"notion_image": self.source_key}


@dataclass
class MapContext:
    """What a mapper may use: rendering, images and reporting."""

    colors: RichTextColors
    resolve_page: PageResolver
    import_images: bool
    # The body field's StreamBlock. Private: read it through `features()`.
    _stream_block: Any = field(default=None, repr=False)
    report: Report = field(default_factory=Report)

    def features(self, *path: str) -> Sequence[str] | None:
        """The features of a rich-text block inside the body field.

        ``path`` names child blocks from the body's StreamBlock down, for
        example ``ctx.features("text")`` or ``ctx.features("quote", "text")``;
        list blocks are stepped through. ``None`` means Wagtail's default
        features (also when the body field is not a StreamField). An unknown
        name raises ``KeyError``.
        """
        block: Any = self._stream_block
        if block is None:
            return None
        for name in path:
            while isinstance(block, blocks.ListBlock):
                block = block.child_block
            block = block.child_blocks[name]
        while isinstance(block, blocks.ListBlock):
            block = block.child_block
        features: Sequence[str] | None = getattr(block, "features", None)
        return features

    def renderer(self, features: Sequence[str] | None) -> Renderer:
        return Renderer(
            features_of(features), self.colors, self.resolve_page, self.report
        )

    def inline(self, text: RichText, features: Sequence[str] | None) -> str:
        """Inline HTML for one rich-text array (for a single-line field)."""
        return self.renderer(features).inline(text)

    def flow(self, nodes: Iterable[Node], features: Sequence[str] | None) -> str:
        """Rich-text HTML for paragraphs, headings and lists."""
        render = self.renderer(features)
        parts: list[str] = []
        for node in nodes:
            parts.append(self._flow_one(node, render))
        return "".join(part for part in parts if part)

    def _flow_one(self, node: Node, render: Renderer) -> str:
        if isinstance(node, Paragraph):
            return render.block("p", node.text) if node.text else ""
        if isinstance(node, Heading):
            tag = f"h{min(node.level + 1, 4)}"
            body = render.block(tag, node.text) if tag in render.features else ""
            if not body:
                self.report.drop("heading")
                body = render.block("p", node.text)
            return body + "".join(self._flow_one(c, render) for c in node.children)
        if isinstance(node, List):
            return self._list(node, render)
        if isinstance(node, Quote | Callout | Toggle):
            head = render.block("p", node.text) if node.text else ""
            return head + "".join(self._flow_one(c, render) for c in node.children)
        self.drop_node(node)
        return ""

    def _list(self, node: List, render: Renderer) -> str:
        tag = "ol" if node.ordered else "ul"
        if tag not in render.features:
            self.report.drop("list")
            return "".join(
                render.block("p", item.text)
                + "".join(self._flow_one(c, render) for c in item.children)
                for item in node.items
            )
        items = []
        for item in node.items:
            nested = "".join(
                self._list(c, render) if isinstance(c, List) else ""
                for c in item.children
            )
            for child in item.children:
                if not isinstance(child, List):
                    self.drop_node(child)
            items.append(f"<li>{render.inline(item.text)}{nested}</li>")
        return f"<{tag}>{''.join(items)}</{tag}>"

    def image(self, node: Image) -> ImageRef | None:
        """An image placeholder, or None when this importer skips images."""
        if not self.import_images:
            self.report.drop("image")
            return None
        return ImageRef(node.source_key, node.url, node.hosted, node)

    def drop_node(self, node: Node) -> None:
        name = node.type if isinstance(node, Unsupported) else type(node).__name__
        self.report.drop(name.lower())

    def drop(self, what: str, count: int = 1) -> None:
        self.report.drop(what, count)

    def warn(self, message: str) -> None:
        self.report.warn(message)


class BodyMapper:
    """Turns IR nodes into StreamField data for one body field.

    Subclass it and implement `map`. ``ctx`` renders rich text for a block's
    features, turns images into placeholders and records what was dropped.
    """

    def map(self, nodes: list[Node], ctx: MapContext) -> list[dict[str, Any]]:
        raise NotImplementedError


INLINE_FEATURES = ["bold", "italic", "code", "strikethrough", "link"]
TEXT_FEATURES = [*INLINE_FEATURES, "h2", "h3", "h4", "ol", "ul"]


class NotionBodyBlock(blocks.StreamBlock):
    """A StreamField body that holds everything `DefaultBodyMapper` writes.

    Pass ``rich_text_features`` to change the paragraph features, for example
    to add `color_features()`.
    """

    def __init__(
        self,
        local_blocks: Any = None,
        rich_text_features: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> None:
        text_features = list(
            TEXT_FEATURES if rich_text_features is None else rich_text_features
        )
        inline = [f for f in text_features if f not in ("h2", "h3", "h4", "ol", "ul")]
        children = [
            (
                "heading",
                blocks.StructBlock(
                    [
                        ("text", blocks.CharBlock()),
                        (
                            "level",
                            blocks.ChoiceBlock(
                                choices=[("h2", "H2"), ("h3", "H3"), ("h4", "H4")],
                                default="h2",
                            ),
                        ),
                    ]
                ),
            ),
            ("paragraph", blocks.RichTextBlock(features=text_features)),
            (
                "quote",
                blocks.StructBlock(
                    [
                        ("text", blocks.RichTextBlock(features=inline)),
                        ("attribution", blocks.CharBlock(required=False)),
                    ]
                ),
            ),
            (
                "callout",
                blocks.StructBlock(
                    [
                        ("icon", blocks.CharBlock(required=False)),
                        ("text", blocks.RichTextBlock(features=text_features)),
                    ]
                ),
            ),
            (
                "code",
                blocks.StructBlock(
                    [
                        ("language", blocks.CharBlock(required=False)),
                        ("code", blocks.TextBlock()),
                    ]
                ),
            ),
            (
                "image",
                blocks.StructBlock(
                    [
                        ("image", ImageChooserBlock()),
                        ("caption", blocks.CharBlock(required=False)),
                    ]
                ),
            ),
            (
                "table",
                blocks.StructBlock(
                    [
                        ("header_row", blocks.BooleanBlock(required=False)),
                        ("header_column", blocks.BooleanBlock(required=False)),
                        (
                            "rows",
                            blocks.ListBlock(
                                blocks.ListBlock(
                                    blocks.RichTextBlock(
                                        features=inline, required=False
                                    )
                                )
                            ),
                        ),
                    ]
                ),
            ),
            ("divider", blocks.StaticBlock()),
        ]
        super().__init__(list(local_blocks or []) + children, **kwargs)


class DefaultBodyMapper(BodyMapper):
    """Maps every IR node to a `NotionBodyBlock` child.

    Consecutive paragraphs and lists become one ``paragraph`` block. Toggles
    are shown expanded. Embeds, files, bookmarks and child pages are dropped
    and counted. Rich text is rendered for the features of the body field's
    own child blocks, so a `NotionBodyBlock` with colour features keeps
    colours.
    """

    def map(self, nodes: list[Node], ctx: MapContext) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        text_run: list[Node] = []

        def flush() -> None:
            if text_run:
                html = ctx.flow(text_run, ctx.features("paragraph"))
                if html:
                    out.append({"type": "paragraph", "value": html})
                text_run.clear()

        for node in nodes:
            if isinstance(node, Paragraph | List):
                text_run.append(node)
                continue
            flush()
            out.extend(self.map_block(node, ctx))
        flush()
        return out

    def map_block(self, node: Node, ctx: MapContext) -> list[dict[str, Any]]:
        value: dict[str, Any]
        if isinstance(node, Heading):
            level = f"h{min(node.level + 1, 4)}"
            value = {"text": node.text.plain.strip(), "level": level}
            return [{"type": "heading", "value": value}, *self.map(node.children, ctx)]
        if isinstance(node, Quote):
            render = ctx.renderer(ctx.features("quote", "text"))
            value = {
                "text": render.block("p", node.text),
                "attribution": "",
            }
            return [{"type": "quote", "value": value}, *self.map(node.children, ctx)]
        if isinstance(node, Callout):
            body = ctx.flow(
                [Paragraph(node.block_id, node.text), *node.children],
                ctx.features("callout", "text"),
            )
            return [{"type": "callout", "value": {"icon": node.icon, "text": body}}]
        if isinstance(node, Toggle):
            return self.map([Paragraph(node.block_id, node.text), *node.children], ctx)
        if isinstance(node, Code):
            if node.caption:
                ctx.drop("code caption")
            value = {"language": node.language, "code": node.text}
            return [{"type": "code", "value": value}]
        if isinstance(node, Image):
            ref = ctx.image(node)
            if ref is None:
                return []
            value = {
                "image": ref,
                "caption": node.caption.plain.strip(),
            }
            return [{"type": "image", "value": value}]
        if isinstance(node, Table):
            render = ctx.renderer(ctx.features("table", "rows"))
            rows = [
                [render.block("p", cell) if cell else "" for cell in row]
                for row in node.rows
            ]
            value = {
                "header_row": node.header_row,
                "header_column": node.header_column,
                "rows": rows,
            }
            return [{"type": "table", "value": value}]
        if isinstance(node, Divider):
            return [{"type": "divider", "value": None}]
        ctx.drop_node(node)
        return []
