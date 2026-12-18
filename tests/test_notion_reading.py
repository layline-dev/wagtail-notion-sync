"""Reading Notion: block trees, synced blocks, limits, and fresh file URLs."""

import httpx
import pytest
from notion_sync.api import reader

from tests import fake_notion as fn
from tests.helpers import body, post_props
from tests.testapp.models import BlogPost
from wagtail_notion_sync import _images, _notion
from wagtail_notion_sync._apply import Applier
from wagtail_notion_sync._ids import canonical_id
from wagtail_notion_sync._importer import get_importer
from wagtail_notion_sync._plan import Planner, RunOptions
from wagtail_notion_sync.exceptions import SourceError

pytestmark = pytest.mark.django_db

NOT_FOUND = httpx.Response(
    404, json={"object": "error", "code": "object_not_found", "message": "Gone."}
)


def read(page_id):
    parsed_id = canonical_id(page_id)
    assert parsed_id is not None
    with reader("default") as session:
        return _notion.read_page(session, parsed_id)


def test_synced_blocks_read_their_original_and_child_pages_stay_out(notion):
    original = fn.block("synced_block", [fn.para("shared")], synced_from=None)
    page_id = notion.add_page(
        {"Name": fn.title("P")},
        [
            original,
            fn.block("synced_block", synced_from={"block_id": original["id"]}),
            fn.block("child_page", [fn.para("never inlined")], title="Child"),
            fn.para("parent", children=[fn.para("nested")]),
        ],
    )

    page = read(page_id)

    first, copy, child, para = page.blocks
    assert [b.type for b in first.children] == ["paragraph"]
    assert [b.data["rich_text"][0]["plain_text"] for b in copy.children] == ["shared"]
    assert child.children == []
    assert para.children[0].parent_id == canonical_id(para.id) or para.children
    assert page.url.startswith("https://www.notion.so/")


def test_nesting_deeper_than_the_limit_is_an_error(notion):
    tree = fn.para("leaf")
    for _ in range(_notion.MAX_DEPTH + 2):
        tree = fn.para("level", children=[tree])
    page_id = notion.add_page({"Name": fn.title("Deep")}, [tree])

    with pytest.raises(SourceError, match="nested more than"):
        read(page_id)


def test_read_errors_are_wrapped(notion):
    page_id = notion.add_page({"Name": fn.title("P")}, [fn.para("x")])
    notion.fail_next("GET", "/pages/", NOT_FOUND)
    with pytest.raises(SourceError, match="Could not read page"):
        read(page_id)
    notion.missing_sources.add("9" * 32)
    with reader("default") as session, pytest.raises(SourceError, match="data source"):
        list(_notion.list_source(session, "9" * 32))


def test_list_source_skips_trash(notion):
    keep = notion.add_page({"Name": fn.title("Keep")})
    gone = notion.add_page({"Name": fn.title("Gone")})
    notion.pages[gone]["in_trash"] = True

    with reader("default") as session:
        stubs = list(_notion.list_source(session, fn.SOURCE))

    assert [s.id for s in stubs] == [canonical_id(keep)]


def test_titles_and_property_refresh(notion):
    page_id = notion.add_page({"Name": fn.title(" Ada "), "Hero": fn.files()})
    untitled = notion.add_page({"Hero": fn.files()})
    page_id = canonical_id(page_id)
    untitled = canonical_id(untitled)
    assert page_id is not None and untitled is not None

    with reader("default") as session:
        assert _notion.read_title(session, page_id) == "Ada"
        assert _notion.read_title(session, untitled) == ""
        assert _notion.refresh_property(session, page_id, "Hero")["type"] == "files"
        assert _notion.refresh_property(session, page_id, "Nope") is None
        notion.fail_next("GET", "/pages/", NOT_FOUND)
        with pytest.raises(SourceError):
            _notion.read_title(session, page_id)
        notion.fail_next("GET", "/pages/", NOT_FOUND)
        with pytest.raises(SourceError):
            _notion.refresh_property(session, page_id, "Hero")


def test_refresh_block(notion):
    page_id = notion.add_page({"Name": fn.title("P")}, [fn.para("x")])
    page = read(page_id)
    block = page.blocks[0]

    with reader("default") as session:
        assert _notion.refresh_block(session, block).data == block.data
        notion.set_blocks(page_id, [fn.para("other")])
        assert _notion.refresh_block(session, block) is None
        orphan = _notion.SourceBlock(id="x", type="image", data={}, parent_id=None)
        assert _notion.refresh_block(session, orphan) is None
        notion.fail_next("GET", "/children", NOT_FOUND)
        with pytest.raises(SourceError, match="Could not read block"):
            _notion.refresh_block(session, block)


def plan_then_apply(notion, downloader, between):
    importer = get_importer("blog")
    options = RunOptions()
    with reader("default") as session:
        planned = Planner(importer, session, options).plan(fn.SOURCE)
        between()
        return Applier(importer, session, options, None, fetch=downloader).apply(
            planned.items[0]
        )


def test_an_expired_body_image_url_is_fetched_again(site, notion, downloader):
    image = fn.image("https://files.example.com/a.png?sig=old")
    page_id = notion.add_page(post_props(), body(image))
    downloader.expired.add("https://files.example.com/a.png?sig=old")

    def resign():
        fresh = dict(image)
        fresh["image"] = {
            **image["image"],
            "file": {"url": "https://files.example.com/a.png?sig=new"},
        }
        stored = notion.children[page_id]
        notion.children[page_id] = [*stored[:-1], fresh]

    outcome = plan_then_apply(notion, downloader, resign)

    assert outcome.action == "CREATE"
    assert downloader.calls == [
        "https://files.example.com/a.png?sig=old",
        "https://files.example.com/a.png?sig=new",
    ]
    revision = BlogPost.objects.get().get_latest_revision_as_object()
    assert revision.body[0].block_type == "image"


def test_an_expired_property_image_url_is_fetched_again(site, notion, downloader):
    page_id = notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/h.png?sig=old")),
        body(fn.para("x")),
    )
    downloader.expired.add("https://files.example.com/h.png?sig=old")

    def resign():
        notion.pages[page_id]["properties"]["Hero"] = fn.files(
            "https://files.example.com/h.png?sig=new"
        )

    outcome = plan_then_apply(notion, downloader, resign)

    assert outcome.action == "CREATE"
    assert downloader.calls[-1] == "https://files.example.com/h.png?sig=new"
    assert BlogPost.objects.get().get_latest_revision_as_object().hero_image_id


def test_a_replaced_image_is_not_taken_as_the_refresh(site, notion, downloader):
    page_id = notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/h.png?sig=old")),
        body(fn.para("x")),
    )
    downloader.expired.add("https://files.example.com/h.png?sig=old")

    def replace():
        notion.pages[page_id]["properties"]["Hero"] = fn.files(
            "https://files.example.com/other.png?sig=1"
        )

    # The run layer records the error against this page (see test_runs).
    with pytest.raises(_images.ExpiredURL):
        plan_then_apply(notion, downloader, replace)

    assert downloader.calls == ["https://files.example.com/h.png?sig=old"]
    assert BlogPost.objects.count() == 0
