"""Races between workers and editors, leases, config versions and content edges."""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from notion_sync.api import reader
from wagtail.images import get_image_model
from wagtail.models import Site

from tests import fake_notion as fn
from tests.conftest import png
from tests.editing import edit_form_data, post_edit, post_revert
from tests.helpers import apply, body, plan, post_props
from tests.testapp.models import Article, BlogPost
from wagtail_notion_sync import _checks, _images, _runs
from wagtail_notion_sync._apply import Applier
from wagtail_notion_sync._conf import RichTextColors
from wagtail_notion_sync._importer import get_importer
from wagtail_notion_sync._ir import Code
from wagtail_notion_sync._plan import Planner, RunOptions
from wagtail_notion_sync._props import prop
from wagtail_notion_sync._rich_text import Renderer, Report, RichText
from wagtail_notion_sync.body import DefaultBodyMapper, MapContext, NotionBodyBlock
from wagtail_notion_sync.exceptions import ContentError
from wagtail_notion_sync.models import (
    ImportConfig,
    ImportedImage,
    ImportedPage,
    ImportRun,
    ImportRunItem,
)

pytestmark = pytest.mark.django_db


def latest(post):
    return BlogPost.objects.get(pk=post.pk).get_latest_revision_as_object()


# --- An editor saving between plan and apply ---


def test_an_update_stops_if_an_editor_saved_after_the_plan(
    site, notion, downloader, editors, client
):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    post = BlogPost.objects.get()
    client.force_login(editors["publisher"])
    notion.edit(page_id, properties={"Excerpt": fn.rich("From Notion")})
    importer = get_importer("blog")
    options = RunOptions()
    with reader("default") as session:
        planned = Planner(importer, session, options).plan(fn.SOURCE)
        assert str(planned.items[0].action) == "UPDATE"
        data = edit_form_data(latest(post))
        data["seo_title"] = "Editor draft"
        post_edit(client, post, data, publish=False)
        revisions = BlogPost.objects.get().revisions.count()
        with pytest.raises(
            ContentError, match="changed in Wagtail after it was planned"
        ):
            Applier(importer, session, options, None, fetch=downloader).apply(
                planned.items[0]
            )

    assert BlogPost.objects.get().revisions.count() == revisions
    assert latest(post).seo_title == "Editor draft"
    assert latest(post).dek == "A short dek"


# --- Leases ---


@pytest.fixture
def config(site):
    return ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id="a" * 32
    )


def test_audit_rows_need_the_lease(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    token = _runs.claim(run.pk)
    lease = _runs.Lease(ImportRun.objects.get(pk=run.pk), token)
    ImportRun.objects.filter(pk=run.pk).update(lease_token=None)

    from wagtail_notion_sync._plan import PlanItem  # noqa: PLC0415

    with pytest.raises(_runs.LeaseLost):
        _runs._record_item(lease, 0, PlanItem(notion_page_id="b" * 32))
    assert not ImportRunItem.objects.exists()


def test_a_lost_lease_frees_the_config(config, notion, downloader, editors):
    notion.add_page(post_props(), body(fn.para("x")), source="a" * 32)
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )
    token = _runs.claim(run.pk)
    ImportRun.objects.filter(pk=run.pk).update(lease_token=None)

    _runs.execute(ImportRun.objects.get(pk=run.pk), token, fetch=downloader)

    config.refresh_from_db()
    assert config.lease_token is None


def test_recovering_an_expired_run_frees_the_config(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )
    _runs.claim(run.pk)
    past = timezone.now() - timedelta(seconds=1)
    ImportRun.objects.filter(pk=run.pk).update(lease_expires=past)
    ImportConfig.objects.filter(pk=config.pk).update(
        lease_expires=timezone.now() + timedelta(hours=1)
    )

    assert _runs.recover_expired() == 1

    config.refresh_from_db()
    assert config.lease_token is None


# --- Config versions ---


def test_every_config_change_bumps_the_version(config):
    start = config.version
    config.options = {"import_images": False}
    config.save(update_fields=["options"])
    assert config.version == start + 1
    config.lease_expires = timezone.now()
    config.save(update_fields=["lease_expires"])
    assert config.version == start + 1


# --- Images ---


def test_losing_the_source_key_race_uses_the_winner_and_deletes_nothing(
    site, downloader, monkeypatch, caplog
):
    Image = get_image_model()
    first = _images.get_or_import(
        "other", "https://s/first.png", title="A", fetch=downloader
    )
    # Another run recorded "k" first, while this call was downloading.
    ImportedImage.objects.create(
        key_hash=_images.key_hash("k"),
        source_key="k",
        image_id=first,
        sha1="x",
    )
    monkeypatch.setattr(_images, "known", lambda keys: {})
    downloader.responses["https://s/k.png"] = png((1, 2, 3))

    result = _images.get_or_import("k", "https://s/k.png", title="B", fetch=downloader)

    assert result == first
    # The extra image may already be used by another source, so it stays.
    assert Image.objects.count() == 2
    assert "imported twice at once" in caplog.text


# --- Content edges ---


def test_a_code_caption_is_counted_as_dropped():
    ctx = MapContext(RichTextColors(), lambda _: None, True, NotionBodyBlock())
    node = Code("c", "x = 1", "python", RichText.of(fn.rt("cap")))

    out = DefaultBodyMapper().map([node], ctx)

    assert out == [{"type": "code", "value": {"language": "python", "code": "x = 1"}}]
    assert ctx.report.dropped == {"code caption": 1}


def test_an_empty_feature_list_means_no_features():
    block = NotionBodyBlock(rich_text_features=[])
    assert block.child_blocks["paragraph"].features == []


def test_an_unknown_colour_never_reaches_a_class_attribute():
    report = Report()
    renderer = Renderer(
        frozenset({'notion-x"onclick="y'}),
        RichTextColors(mode="class"),
        lambda _: None,
        report,
    )
    item = fn.text("hi")
    item["annotations"]["color"] = 'x"onclick="y'

    assert renderer.inline(RichText.of([item])) == "hi"
    assert report.dropped == {"color": 1}


@override_settings(TIME_ZONE="America/New_York")
def test_a_date_into_a_date_time_field_is_midnight_in_the_site_time_zone():
    from django.db import models  # noqa: PLC0415

    from wagtail_notion_sync._notion import SourcePage  # noqa: PLC0415

    page = SourcePage(
        id="p",
        last_edited_time=None,
        properties={"D": fn.date("2026-12-14")},
        blocks=[],
    )

    value = prop.date("D").read(page, None, models.DateTimeField())  # type: ignore[arg-type]

    assert value == "2026-12-14T05:00:00+00:00"


# --- Checks, admin, worker ---


@override_settings(WAGTAIL_NOTION_SYNC={"NOPE": 1})
def test_e001_is_reported_with_e006(monkeypatch):
    monkeypatch.setattr(_checks.apps, "is_installed", lambda name: False)
    ids = sorted(m.id for m in _checks.check_settings())
    assert ids == ["wagtail_notion_sync.E001", "wagtail_notion_sync.E006"]


def test_run_history_is_paginated(config, editors, client):
    for _ in range(_runs_per_page() + 1):
        ImportRun.objects.create(importer_key="blog", mode="preview", config=config)
    client.force_login(editors["writer"])
    url = reverse("wagtail_notion_sync_runs:index")

    first = client.get(url)
    second = client.get(url, {"p": 2})

    assert b"Older runs" in first.content
    assert b"Newer runs" in second.content
    assert len(first.context["runs"]) == _runs_per_page()
    assert len(second.context["runs"]) == 1


def _runs_per_page():
    from wagtail_notion_sync._admin import RUNS_PER_PAGE  # noqa: PLC0415

    return RUNS_PER_PAGE


@pytest.mark.parametrize("value", ["-1", "nan", "soon"])
def test_worker_refuses_a_bad_sleep(value):
    with pytest.raises(CommandError, match="--sleep"):
        call_command("wagtail_notion_sync_worker", "--once", "--sleep", value)


# --- Pagination of block children and property items ---


def test_long_pages_and_relations_are_read_across_pages(site, notion, downloader):
    notion.page_limit = 1
    topics = [
        notion.add_page({"Name": fn.title(t)}, source=fn.TOPICS_SOURCE)
        for t in ("Python", "Django")
    ]
    prop_value = fn.relation(*topics[:1], has_more=True)
    page_id = notion.add_page(
        post_props(Topics=prop_value),
        body(*[fn.para(f"para {n}") for n in range(5)]),
    )
    notion.property_items[(page_id, prop_value["id"])] = [
        {"object": "property_item", "type": "relation", "relation": {"id": t}}
        for t in topics
    ]

    item = plan().items[0]

    assert str(item.action) == "CREATE"
    assert sorted(item.payload["topics"]) == sorted(
        [site["python"].pk, site["django"].pk]
    )
    text = str(item.payload["body"])
    assert all(f"para {n}" in text for n in range(5))
    assert notion.count("GET", "/properties/") == 2
    assert notion.count("GET", f"/blocks/{page_id}/children") >= 7


# --- Colours through the real edit view ---


@override_settings(WAGTAIL_NOTION_SYNC={"RICH_TEXT_COLORS": {"MODE": "class"}})
def test_an_unchanged_editor_publish_keeps_colours_and_is_not_an_edit(
    site, notion, downloader, editors, client
):
    page_id = notion.add_page(
        {"Name": fn.title("Art"), "Summary": fn.rich("Sum")},
        [fn.para("plain ", fn.text("red", color="red"))],
    )
    apply("articles", downloader=downloader)
    article = Article.objects.get()
    client.force_login(editors["publisher"])
    post_edit(
        client,
        article,
        edit_form_data(article.get_latest_revision_as_object()),
        publish=True,
    )
    published = Article.objects.get()
    assert published.live
    assert '<span class="notion-red">red</span>' in published.body[0].value.source
    notion.edit(page_id, properties={"Summary": fn.rich("New summary")})

    item = plan("articles").items[0]

    assert str(item.action) == "UPDATE"
    assert item.wagtail_edited is False


# --- A second site ---


@override_settings(ALLOWED_HOSTS=["localhost", "second.test"])
def test_page_links_follow_each_site(site, notion, downloader):
    Site.objects.create(hostname="second.test", root_page=site["home"], port=80)
    first = notion.add_page(
        post_props("First", Slug=fn.rich("first")), body(fn.para("x"))
    )
    apply(downloader=downloader)
    notion.add_page(
        post_props("Second", Slug=fn.rich("second")),
        body(fn.para("See ", fn.mention(first, "First"))),
    )
    apply(downloader=downloader)
    second = BlogPost.objects.get(slug="second")
    second.get_latest_revision().publish()
    BlogPost.objects.get(slug="first").get_latest_revision().publish()
    source = BlogPost.objects.get(slug="second").body[0].value.source

    assert 'linktype="page"' in source and "second.test" not in source
    for host in ("localhost", "second.test"):
        response = (
            __import__("django.test", fromlist=["Client"])
            .Client()
            .get(BlogPost.objects.get(slug="second").url, HTTP_HOST=host)
        )
        assert response.status_code == 200
        # Wagtail resolves the link at render time; the stored HTML has no host.
        assert b'/blog/first/">First</a>' in response.content


# --- Unbaselined pages in real Wagtail states ---


@pytest.fixture
def migrated(site, notion, downloader, editors, client):
    """An imported page whose baseline is then removed, as after a migration."""
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    client.force_login(editors["publisher"])
    return page_id


def unbaseline():
    ImportedPage.objects.update(wagtail_hash=None, last_revision=None, source_hash="")


@pytest.mark.parametrize("publish", [False, True])
def test_unbaselined_page_with_an_editor_change_is_skipped(migrated, client, publish):
    post = BlogPost.objects.get()
    data = edit_form_data(latest(post))
    data["dek"] = "Editor dek"
    post_edit(client, post, data, publish=publish)
    unbaseline()

    item = plan().items[0]

    assert str(item.action) == "SKIP"
    assert "No import baseline" in item.reason


def test_unbaselined_page_with_a_restored_older_revision_is_skipped(
    migrated, notion, downloader, client
):
    post = BlogPost.objects.get()
    first_revision = post.latest_revision_id
    notion.edit(migrated, properties={"Excerpt": fn.rich("Second dek")})
    apply(downloader=downloader)
    old = BlogPost.objects.get(pk=post.pk).revisions.get(pk=first_revision).as_object()
    post_revert(client, post, first_revision, edit_form_data(old), publish=False)
    unbaseline()

    item = plan().items[0]

    assert str(item.action) == "SKIP"


def test_unbaselined_page_published_unchanged_by_an_editor_is_adopted(migrated, client):
    post = BlogPost.objects.get()
    post_edit(client, post, edit_form_data(latest(post)), publish=True)
    unbaseline()
    revisions = BlogPost.objects.get().revisions.count()

    result, _ = apply(downloader=None)

    assert str(result.items[0].action) == "NO-OP"
    assert result.items[0].adopt
    assert BlogPost.objects.get().revisions.count() == revisions


# --- CLI authority ---


@pytest.mark.parametrize("flags", [["--force"], ["--allow-status", "Idea"]])
def test_cli_force_flags_need_force_import_even_with_a_user(config, editors, flags):
    with pytest.raises(CommandError, match="force_import"):
        call_command(
            "wagtail_notion_sync_import",
            "blog",
            "--all",
            "--config",
            "Blog",
            "--user",
            "writer",
            *flags,
            stdout=StringIO(),
        )


# --- Run page wording ---


def test_a_run_with_errors_says_so_and_a_queued_run_reloads(config, editors, client):
    client.force_login(editors["writer"])
    done = ImportRun.objects.create(
        importer_key="blog",
        mode="apply",
        config=config,
        status=ImportRun.Status.SUCCEEDED,
        counts={"CREATE": 1, "ERROR": 2},
    )
    ImportRunItem.objects.create(
        run=done, position=0, notion_page_id="c" * 32, action="SKIP", title=""
    )
    queued = ImportRun.objects.create(
        importer_key="blog", mode="preview", config=config
    )

    page = client.get(reverse("wagtail_notion_sync_runs:detail", args=[done.pk]))
    waiting = client.get(reverse("wagtail_notion_sync_runs:detail", args=[queued.pk]))

    assert b"2 pages could not be imported" in page.content
    assert b"(untitled)" in page.content
    assert b'http-equiv="refresh"' not in page.content
    assert b'http-equiv="refresh"' in waiting.content
