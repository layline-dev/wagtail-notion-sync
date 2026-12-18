"""End-to-end planning and applying against the fake Notion and real Wagtail."""

from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from notion_sync.api import reader
from wagtail.models import Page

from tests import fake_notion as fn
from tests.conftest import FakeDownloader
from tests.testapp.models import BlogPost
from wagtail_notion_sync._apply import Applier
from wagtail_notion_sync._importer import Action, get_importer
from wagtail_notion_sync._plan import Plan, Planner, RunOptions
from wagtail_notion_sync.models import ImportedPage

pytestmark = pytest.mark.django_db


def post_props(
    name: str = "Hello world", status: str = "Ready", **extra: Any
) -> dict[str, Any]:
    props = {
        "Name": fn.title(name),
        "Slug": fn.rich(""),
        "Status": fn.select(status),
        "Excerpt": fn.rich("A short dek"),
        "Date": fn.date("2026-12-01"),
    }
    props.update(extra)
    return props


def body(*blocks: dict[str, Any]) -> list[dict[str, Any]]:
    return [fn.para("Notes before the body"), fn.divider(), *blocks]


def plan(key: str = "blog", **options: Any) -> Plan:
    importer = get_importer(key)
    with reader("default") as session:
        return Planner(importer, session, RunOptions(**options)).plan(fn.SOURCE)


def apply(
    key: str = "blog", downloader: Any = None, **options: Any
) -> tuple[Plan, list[Any]]:
    importer = get_importer(key)
    opts = RunOptions(**options)
    with reader("default") as session:
        result = Planner(importer, session, opts).plan(fn.SOURCE)
        applier = Applier(
            importer, session, opts, None, fetch=downloader or (lambda url: None)
        )
        outcomes = [applier.apply(item) for item in result.items]
    return result, outcomes


def test_create_makes_a_draft_with_mapped_fields(site, notion, downloader):
    notion.add_page(
        post_props(),
        body(fn.heading(1, "Intro"), fn.para("Hello ", fn.text("bold", bold=True))),
    )

    result, outcomes = apply(downloader=downloader)

    assert [i.action for i in result.items] == [Action.CREATE]
    post = BlogPost.objects.get()
    assert post.live is False
    assert post.title == "Hello world"
    assert post.slug == "hello-world"
    latest = post.get_latest_revision_as_object()
    assert latest.dek == "A short dek"
    assert str(latest.published_date) == "2026-12-01"
    types = [block.block_type for block in latest.body]
    assert types == ["heading", "paragraph"]
    assert "<b>bold</b>" in latest.body[1].value.source
    record = ImportedPage.objects.get()
    assert record.page_id == post.pk
    assert record.wagtail_hash and record.source_hash
    assert record.last_revision_id == post.latest_revision_id


def test_second_run_without_changes_is_a_no_op(site, notion, downloader):
    notion.add_page(post_props(), body(fn.para("Body")))
    apply(downloader=downloader)
    revisions = Page.objects.get(pk=BlogPost.objects.get().pk).revisions.count()

    result, _ = apply(downloader=downloader)

    assert [i.action for i in result.items] == [Action.NO_OP]
    assert BlogPost.objects.get().revisions.count() == revisions


def test_notion_change_updates_with_a_new_draft_revision_only(site, notion, downloader):
    page_id = notion.add_page(post_props(), body(fn.para("First")))
    apply(downloader=downloader)
    post = BlogPost.objects.get()
    post.get_latest_revision().publish()
    notion.edit(page_id, blocks=body(fn.para("Second")))

    result, _ = apply(downloader=downloader)

    assert [i.action for i in result.items] == [Action.UPDATE]
    live = BlogPost.objects.get()
    assert "First" in live.body[0].value.source
    assert live.has_unpublished_changes
    assert "Second" in live.get_latest_revision_as_object().body[0].value.source


def test_status_not_importable_is_skipped(site, notion):
    notion.add_page(post_props(status="Idea"), body(fn.para("x")))

    result = plan()

    assert result.items[0].action == Action.SKIP
    assert "Idea" in result.items[0].reason


def test_preview_writes_nothing_and_downloads_nothing(
    site, notion, downloader, monkeypatch
):
    page_id = notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/a.png?sig=1")),
        body(fn.image("https://files.example.com/b.png?sig=2")),
    )
    # An existing page too, so the update path is planned as well.
    apply(downloader=downloader)
    notion.edit(page_id, blocks=body(fn.image("https://files.example.com/c.png?s=3")))
    notion.add_page(
        post_props("Second", Slug=fn.rich("second")),
        body(fn.image("https://files.example.com/d.png?sig=4")),
    )
    fetched = FakeDownloader()
    monkeypatch.setattr("wagtail_notion_sync._images.download", fetched)

    with CaptureQueriesContext(connection) as queries:
        result = plan()

    assert [str(i.action) for i in result.items] == ["UPDATE", "CREATE"]
    writes = [
        q["sql"]
        for q in queries.captured_queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []
    assert fetched.calls == []


def test_images_import_once_across_signed_url_rotation(site, notion, downloader):
    page_id = notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/a.png?sig=1")),
        body(fn.image("https://files.example.com/b.png?sig=2")),
    )
    apply(downloader=downloader)
    assert len(downloader.calls) == 2
    notion.edit(
        page_id,
        properties={"Hero": fn.files("https://files.example.com/a.png?sig=NEW")},
        blocks=body(fn.image("https://files.example.com/b.png?sig=NEW")),
    )

    result, _ = apply(downloader=downloader)

    assert len(downloader.calls) == 2
    assert [i.action for i in result.items] == [Action.NO_OP]
