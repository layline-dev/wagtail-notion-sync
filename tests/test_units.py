"""Unit tests: settings, IDs, rich text, IR and body mapping, property readers."""

from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from tests import fake_notion as fn
from wagtail_notion_sync import _conf
from wagtail_notion_sync._conf import RichTextColors
from wagtail_notion_sync._ids import (
    canonical_id,
    dashed_id,
    extract_id,
    is_notion_url,
    linked_page_id,
)
from wagtail_notion_sync._ir import (
    Callout,
    Code,
    Divider,
    Heading,
    Image,
    List,
    ListItem,
    Paragraph,
    Quote,
    Table,
    Toggle,
    Unsupported,
    convert,
    image_source,
)
from wagtail_notion_sync._notion import SourceBlock
from wagtail_notion_sync._rich_text import Renderer, Report, RichText, plain_text
from wagtail_notion_sync.body import (
    DefaultBodyMapper,
    MapContext,
    NotionBodyBlock,
    features_of,
)

# --- Settings ---


def test_defaults():
    settings = _conf.get_settings()
    assert settings.notion_target == "default"
    assert settings.max_pages_per_run == 200
    assert settings.rich_text_colors.mode == "drop"
    assert settings.image_user_agent.startswith("wagtail-notion-sync/")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([], "must be a dict"),
        ({"NOPE": 1}, "unknown keys: NOPE"),
        ({"NOTION_TARGET": ""}, "NOTION_TARGET"),
        ({"DISPATCH": "rq"}, "DISPATCH"),
        ({"RUN_LEASE_SECONDS": 0}, "RUN_LEASE_SECONDS"),
        ({"MAX_PAGES_PER_RUN": True}, "MAX_PAGES_PER_RUN"),
        ({"IMAGE_TIMEOUT_SECONDS": float("inf")}, "IMAGE_TIMEOUT_SECONDS"),
        ({"IMAGE_TIMEOUT_SECONDS": 0}, "IMAGE_TIMEOUT_SECONDS"),
        ({"IMAGE_USER_AGENT": " "}, "IMAGE_USER_AGENT"),
        ({"IMAGE_COLLECTION": ""}, "IMAGE_COLLECTION"),
        ({"RICH_TEXT_COLORS": []}, "RICH_TEXT_COLORS"),
        ({"RICH_TEXT_COLORS": {"X": 1}}, "unknown keys: X"),
        ({"RICH_TEXT_COLORS": {"MODE": "hex"}}, "MODE"),
        ({"RICH_TEXT_COLORS": {"CLASS_PREFIX": "1bad"}}, "CLASS_PREFIX"),
        ({"RICH_TEXT_COLORS": {"COLORS": []}}, "COLORS"),
        ({"RICH_TEXT_COLORS": {"COLORS": {"teal": "#fff"}}}, "unknown colour"),
        ({"RICH_TEXT_COLORS": {"COLORS": {"red": "red"}}}, "hex colour"),
    ],
)
def test_invalid_settings_are_refused(value, message):
    with override_settings(WAGTAIL_NOTION_SYNC=value):
        with pytest.raises(ImproperlyConfigured, match=message):
            _conf.get_settings()


def test_custom_settings():
    with override_settings(
        WAGTAIL_NOTION_SYNC={
            "IMAGE_USER_AGENT": "site-bot/1",
            "IMAGE_COLLECTION": "Notion",
            "IMAGE_TIMEOUT_SECONDS": 2.5,
            "RICH_TEXT_COLORS": {
                "MODE": "class",
                "CLASS_PREFIX": "n-",
                "COLORS": {"red": "#abc"},
            },
        }
    ):
        settings = _conf.get_settings()
    assert settings.image_user_agent == "site-bot/1"
    assert settings.image_collection == "Notion"
    assert settings.rich_text_colors.class_name("red_background") == "n-red-background"


# --- IDs ---

ID = "1a2b3c4d5e6f40718293a4b5c6d7e8f9"


def test_ids():
    assert canonical_id(dashed_id(ID)) == ID
    assert canonical_id(ID.upper()) == ID
    assert canonical_id("nope") is None and canonical_id(None) is None
    assert extract_id(f"https://www.notion.so/x/Title-{ID}?v={'f' * 32}") == ID
    assert extract_id("") is None and extract_id("no id here") is None
    assert is_notion_url("https://team.notion.site/p") and not is_notion_url(
        "https://e.com"
    )


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (
            {
                "type": "mention",
                "mention": {"type": "page", "page": {"id": dashed_id(ID)}},
            },
            ID,
        ),
        ({"type": "mention", "mention": {"type": "user"}}, None),
        ({"type": "text", "href": f"https://www.notion.so/Title-{ID}"}, ID),
        ({"type": "text", "href": f"https://www.notion.so/x?p={ID}&pm=s"}, ID),
        ({"type": "text", "href": "https://www.notion.so/no-id-here"}, None),
        ({"type": "text", "href": f"https://example.com/{ID}"}, None),
        ({"type": "text", "text": {"link": None}}, None),
    ],
)
def test_linked_page_id(item, expected):
    assert linked_page_id(item) == expected


# --- Rich text ---


def render(
    items: list[dict[str, Any]],
    features=("bold", "italic", "code", "strikethrough", "link"),
    colors=None,
    resolve=None,
):
    report = Report()
    renderer = Renderer(
        frozenset(features),
        colors or RichTextColors(),
        resolve or (lambda _: None),
        report,
    )
    return renderer.inline(RichText.of(items)), report


def test_annotations_follow_the_field_features():
    html, report = render(
        [
            fn.text(
                "a<b",
                bold=True,
                italic=True,
                code=True,
                strikethrough=True,
                underline=True,
            )
        ]
    )
    assert html == "<b><i><s><code>a&lt;b</code></s></i></b>"
    assert report.dropped == {"underline": 1}
    html, report = render([fn.text("x", bold=True)], features=())
    assert html == "x" and report.dropped == {"bold": 1}


def test_links():
    html, _ = render([fn.text("site", href="https://e.com/?a=1&b=2")])
    assert html == '<a href="https://e.com/?a=1&amp;b=2">site</a>'
    html, report = render([fn.text("js", href="javascript:alert(1)")])
    assert html == "js" and report.dropped == {"unsafe link": 1}
    html, report = render([fn.text("nolink", href="https://e.com")], features=())
    assert html == "nolink" and report.dropped == {"link": 1}
    html, report = render([fn.text("db", href="https://www.notion.so/no-id")])
    assert html == "db" and "not a page" in report.warnings[0]
    html, _ = render([fn.mention(dashed_id(ID), "Page")], resolve=lambda _: 7)
    assert html == '<a id="7" linktype="page">Page</a>'
    html, _ = render([fn.text(" ", href="https://e.com")])
    assert html == " "
    preview = {
        "type": "mention",
        "mention": {
            "type": "link_mention",
            "link_mention": {"href": "https://e.com/x"},
        },
        "plain_text": "x",
        "annotations": {},
    }
    assert render([preview])[0] == '<a href="https://e.com/x">x</a>'
    user = {
        "type": "mention",
        "mention": {"type": "user"},
        "plain_text": "@Ada",
        "annotations": {},
    }
    assert render([user])[0] == "@Ada"


def test_equation_newlines_and_colours():
    eq = {"type": "equation", "plain_text": "x^2", "equation": {"expression": "x^2"}}
    html, report = render([eq, fn.text("a\nb")])
    assert html == "x^2a<br/>b" and report.dropped == {"equation": 1}
    colors = RichTextColors(mode="class")
    html, report = render(
        [fn.text("r", color="red")], features=("notion-red",), colors=colors
    )
    assert html == '<span class="notion-red">r</span>'
    html, report = render(
        [fn.text("r", color="blue")], features=("notion-red",), colors=colors
    )
    assert html == "r" and report.dropped == {"color": 1}
    assert plain_text([fn.text("a"), fn.text("b")]) == "ab"
    assert not RichText.of([fn.text("  ")])


def test_report_merge():
    a, b = Report(), Report()
    a.drop("x")
    b.drop("x", 2)
    b.warn("w")
    b.warn("w")
    a.merge(b)
    assert a.dropped == {"x": 3} and a.warnings == ["w"]


# --- IR and the default body mapper ---


def blk(kind: str, children=None, **data) -> SourceBlock:
    return SourceBlock(id=kind, type=kind, data=data, children=children or [])


def test_convert_every_block_kind():
    tree = [
        blk(
            "paragraph",
            [blk("paragraph", rich_text=fn.rt("child"))],
            rich_text=fn.rt("p"),
        ),
        blk(
            "heading_1",
            [blk("paragraph", rich_text=fn.rt("hidden"))],
            rich_text=fn.rt("H"),
            is_toggleable=True,
        ),
        blk("bulleted_list_item", rich_text=fn.rt("a")),
        blk("bulleted_list_item", rich_text=fn.rt("b")),
        blk("numbered_list_item", rich_text=fn.rt("1")),
        blk("quote", rich_text=fn.rt("q")),
        blk("callout", rich_text=fn.rt("c"), icon={"type": "emoji", "emoji": "!"}),
        blk("code", rich_text=fn.rt("x = 1"), language="python"),
        blk(
            "table",
            [blk("table_row", cells=[fn.rt("h1"), fn.rt("h2")]), blk("divider")],
            has_column_header=True,
        ),
        blk("image", type="external", external={"url": "https://e.com/i.png"}),
        blk("image", type="file_upload"),
        blk("divider"),
        blk("toggle", [blk("paragraph", rich_text=fn.rt("in"))], rich_text=fn.rt("t")),
        blk("column_list", [blk("column", [blk("paragraph", rich_text=fn.rt("col"))])]),
        blk("embed", url="https://e.com"),
    ]
    nodes = convert(tree)
    kinds = [type(n).__name__ for n in nodes]
    assert kinds == [
        "Paragraph",
        "Paragraph",
        "Heading",
        "List",
        "List",
        "Quote",
        "Callout",
        "Code",
        "Table",
        "Image",
        "Unsupported",
        "Divider",
        "Toggle",
        "Paragraph",
        "Unsupported",
    ]
    assert len(nodes[3].items) == 2 and nodes[4].ordered
    assert nodes[2].children and nodes[6].icon == "!"
    assert nodes[8].rows == [[RichText.of(fn.rt("h1")), RichText.of(fn.rt("h2"))]]
    assert image_source({"type": "external", "external": {"url": "ftp://x"}}) is None
    assert image_source({"type": "file", "file": {"url": "https://s/a.png?sig=1"}}) == (
        "https://s/a.png",
        "https://s/a.png?sig=1",
        True,
    )


def ctx(import_images=True, block=None) -> MapContext:
    return MapContext(
        RichTextColors(), lambda _: None, import_images, block or NotionBodyBlock()
    )


def test_default_mapper_maps_each_node():
    nodes = [
        Paragraph("1", RichText.of(fn.rt("p"))),
        List("2", False, []),
        Heading(
            "3",
            1,
            RichText.of(fn.rt("H")),
            children=[Paragraph("3a", RichText.of(fn.rt("under")))],
        ),
        Quote(
            "4",
            RichText.of(fn.rt("q")),
            children=[Paragraph("4a", RichText.of(fn.rt("after")))],
        ),
        Callout(
            "5",
            RichText.of(fn.rt("c")),
            "!",
            children=[Paragraph("5a", RichText.of(fn.rt("more")))],
        ),
        Toggle(
            "6", RichText.of(fn.rt("t")), [Paragraph("6a", RichText.of(fn.rt("in")))]
        ),
        Code("7", "x = 1", "python"),
        Image("8", "k", "https://e.com/i.png", False, RichText.of(fn.rt("cap"))),
        Table("9", [[RichText.of(fn.rt("a")), RichText(())]], True, False),
        Divider("10"),
        Unsupported("11", "embed"),
    ]
    context = ctx()
    out = DefaultBodyMapper().map(nodes, context)
    types = [b["type"] for b in out]
    assert types == [
        "paragraph",
        "heading",
        "paragraph",
        "quote",
        "paragraph",
        "callout",
        "paragraph",
        "code",
        "image",
        "table",
        "divider",
    ]
    assert out[1]["value"] == {"text": "H", "level": "h2"}
    assert out[5]["value"]["text"] == "<p>c</p><p>more</p>"
    assert out[9]["value"]["rows"] == [["<p>a</p>", ""]]
    assert context.report.dropped == {"embed": 1}
    off = ctx(import_images=False)
    assert DefaultBodyMapper().map([nodes[7]], off) == []
    assert off.report.dropped == {"image": 1}


def test_flow_renders_lists_and_falls_back_without_features():
    items = List(
        "l",
        False,
        [
            ListItem(
                "i",
                RichText.of(fn.rt("a")),
                [
                    List(
                        "n",
                        True,
                        [
                            __import__(
                                "wagtail_notion_sync._ir", fromlist=["ListItem"]
                            ).ListItem("j", RichText.of(fn.rt("b")))
                        ],
                    ),
                    Paragraph("x", RichText.of(fn.rt("dropped"))),
                ],
            )
        ],
    )
    context = ctx()
    assert (
        context.flow([items], ["ul", "ol"]) == "<ul><li>a<ol><li>b</li></ol></li></ul>"
    )
    assert context.report.dropped == {"paragraph": 1}
    plain = ctx()
    html = plain.flow([items, Heading("h", 2, RichText.of(fn.rt("T")))], ["bold"])
    assert html.startswith("<p>a</p><p>b</p>") and html.endswith("<p>T</p>")
    assert plain.report.dropped["list"] == 2 and plain.report.dropped["heading"] == 1
    assert features_of(None)


def test_notion_body_block_takes_custom_features():
    block = NotionBodyBlock(rich_text_features=["bold", "h2", "notion-red"])
    assert block.child_blocks["paragraph"].features == ["bold", "h2", "notion-red"]
    assert block.child_blocks["quote"].child_blocks["text"].features == [
        "bold",
        "notion-red",
    ]


def test_context_features_follow_the_body_blocks():
    block = NotionBodyBlock(rich_text_features=["bold"])
    context = ctx(block=block)

    assert context.features("paragraph") == ["bold"]
    assert context.features("callout", "text") == ["bold"]
    assert (
        context.features("table", "rows")
        == block.child_blocks["table"]
        .child_blocks["rows"]
        .child_block.child_block.features
    )
    with pytest.raises(KeyError):
        context.features("nope")


def test_context_features_without_a_stream_field_are_the_defaults():
    context = MapContext(RichTextColors(), lambda _: None, True)
    assert context.features("text") is None
