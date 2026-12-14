"""Edges of the policy layer, importer declarations and the run machinery."""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.test import override_settings
from django.utils import timezone
from wagtail import blocks
from wagtail.images import get_image_model
from wagtail.images.blocks import ImageChooserBlock

from tests import fake_notion as fn
from tests.helpers import apply, body, plan, post_props
from tests.testapp.models import BlogIndexPage, BlogPost, HomePage
from wagtail_notion_sync import PageImporter, StatusPolicy, _images, _policy, _runs
from wagtail_notion_sync._importer import get_importer
from wagtail_notion_sync.exceptions import ConfigurationError
from wagtail_notion_sync.models import ImportConfig, ImportRun
from wagtail_notion_sync.signals import page_imported
from wagtail_notion_sync.tasks import run_import

# --- Body boundary, sections, warnings ---


@pytest.mark.django_db
def test_a_heading_can_mark_the_body_start(site, notion, monkeypatch):
    importer = get_importer("blog")
    monkeypatch.setattr(type(importer), "body_start", "Article")
    notion.add_page(
        post_props(),
        [fn.para("notes"), fn.heading(2, " article "), fn.para("Body text")],
    )

    item = plan().items[0]

    assert item.action == "CREATE"
    assert "notes" not in str(item.payload["body"])
    assert "Body text" in str(item.payload["body"])


@pytest.mark.django_db
def test_pasted_markdown_tables_are_flagged(site, notion):
    notion.add_page(post_props(), body(fn.para("| a | b |\n|---|---|\n| 1 | 2 |")))

    item = plan().items[0]

    assert any("Markdown table" in w for w in item.warnings)


# --- Owned-content normalisation -------------------------------------------------


def test_walk_normalises_stream_data():
    stream = blocks.StreamBlock(
        [
            (
                "card",
                blocks.StructBlock(
                    [
                        ("title", blocks.CharBlock()),
                        ("size", blocks.IntegerBlock(default=3)),
                        ("items", blocks.ListBlock(blocks.CharBlock())),
                        ("photo", ImageChooserBlock(required=False)),
                    ]
                ),
            ),
        ]
    )
    value = [
        "not a child",
        {"type": "gone", "value": {"x": 1}, "id": "a"},
        {
            "type": "card",
            "id": "b",
            "value": {
                "title": "T",
                "items": [{"type": "item", "value": "one", "id": "c"}, "two"],
                "photo": 5,
            },
        },
    ]

    out = _policy.walk(stream, value, lambda v: f"img:{v}")

    assert out == [
        {"type": "gone", "value": {"x": 1}},
        {
            "type": "card",
            "value": {
                "title": "T",
                "size": 3,
                "items": ["one", "two"],
                "photo": "img:5",
            },
        },
    ]


def test_jsonable():
    when = datetime(2026, 12, 1, 10, 0)
    assert _policy._jsonable(
        {"d": date(2026, 12, 1), "t": when, "n": Decimal("1.5"), "l": (1, [2])}
    ) == {"d": "2026-12-01", "t": when.isoformat(), "n": "1.5", "l": [1, [2]]}


def test_canonical_rich_text_of_nothing():
    assert _policy.canonical_rich_text("", None) == ""


@pytest.mark.django_db
def test_image_keys_accept_image_objects(downloader):
    pk = _images.get_or_import("k", "https://s/i.png", title="i", fetch=downloader)
    image = get_image_model().objects.get(pk=pk)
    assert _policy.source_image_keys()(image) == f"image:{image.pk}"
    assert _policy.source_image_keys()("") is None
    assert (
        _policy.wagtail_image_keys(lambda key: None)(str(image.pk))
        == f"image:{image.pk}"
    )


# --- Importer declarations ---


def test_status_policy_problems():
    assert StatusPolicy("S", importable=set()).problems() == [
        "status.importable is empty, so nothing would import"
    ]
    assert StatusPolicy("S", importable={"A"}, publishable={"B"}).problems() == [
        "status.publishable has statuses that are not importable: B"
    ]


@pytest.mark.django_db
def test_single_parent_needs_exactly_one(site):
    resolve = PageImporter.single_parent(BlogIndexPage)
    assert resolve() == site["blog"]
    site["home"].add_child(instance=BlogIndexPage(title="Second", slug="second"))
    with pytest.raises(ConfigurationError, match="more than one"):
        resolve()
    BlogIndexPage.objects.all().delete()
    with pytest.raises(ConfigurationError, match="none"):
        resolve()


def test_an_importer_without_a_parent():
    class Orphan(PageImporter):
        key = "orphan"
        page_model = HomePage

    with pytest.raises(ConfigurationError, match="has no parent"):
        Orphan().get_parent()


# --- Runs ---


@pytest.fixture
def config(site):
    return ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id="5" * 32
    )


@pytest.mark.django_db
def test_config_options_turn_images_off(config, notion, downloader, editors):
    config.options = {"import_images": False}
    config.save()
    notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/a.png?s=1")),
        body(fn.para("x")),
        source="5" * 32,
    )
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )

    result = _runs.run_now(run, fetch=downloader)

    assert result.items.get().dropped == {"image": 1}
    assert downloader.calls == []


@pytest.mark.django_db
def test_only_previews_can_be_applied(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )
    assert _runs.preview_problem(run, editors["writer"]) == "That run is not a preview."


@pytest.mark.django_db
def test_claiming_a_missing_or_running_run(config, editors):
    assert _runs.claim(999999) is None
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    token = _runs.claim(run.pk)
    assert token is not None
    with pytest.raises(ConfigurationError, match="not queued"):
        _runs.run_now(run)


@pytest.mark.django_db
def test_a_lost_config_lock_releases_nothing_else(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    ImportRun.objects.filter(pk=run.pk).update(status="failed")

    assert _runs.claim(run.pk) is None
    config.refresh_from_db()
    assert config.lease_token is None


@pytest.mark.django_db
def test_the_lease_is_renewed_while_working(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    token = _runs.claim(run.pk)
    assert token is not None
    lease = _runs.Lease(ImportRun.objects.get(pk=run.pk), token)
    before = ImportRun.objects.get(pk=run.pk).lease_expires
    lease.renewed = timezone.now() - timedelta(hours=1)

    lease.check()

    assert ImportRun.objects.get(pk=run.pk).lease_expires >= before
    config.refresh_from_db()
    assert config.lease_token == token
    ImportRun.objects.filter(pk=run.pk).update(lease_token=None)
    lease.renewed = timezone.now() - timedelta(hours=1)
    with pytest.raises(_runs.LeaseLost):
        lease.check()


@override_settings(WAGTAIL_NOTION_SYNC={"LOG_MAX_BYTES": 1024})
def test_the_run_log_is_capped():
    log = _runs.Log()
    for _ in range(100):
        log("x" * 50)
    assert log.lines[-1] == "[log truncated]"
    assert sum(len(line) + 1 for line in log.lines[:-1]) <= 1024
    log("more")
    assert log.lines[-1] == "[log truncated]"


@pytest.mark.django_db
def test_work_once_skips_runs_it_cannot_claim(config, editors, notion, downloader):
    first = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    other = ImportConfig.objects.create(
        name="Other", importer_key="blog", source_id="6" * 32
    )
    second = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=other
    )
    ImportConfig.objects.filter(pk=config.pk).update(
        lease_token="00000000-0000-0000-0000-000000000001",
        lease_expires=timezone.now() + timedelta(hours=1),
    )

    done = _runs.work_once(fetch=downloader)

    assert done is not None
    assert done.pk == second.pk
    assert ImportRun.objects.get(pk=first.pk).status == "queued"
    assert _runs.work_once(fetch=downloader) is None


@pytest.mark.django_db
def test_apply_records_the_created_page(site, notion, downloader):
    notion.add_page(post_props(), body(fn.para("x")))
    _, outcomes = apply(downloader=downloader)
    assert outcomes[0].page.pk == BlogPost.objects.get().pk


@pytest.mark.django_db
def test_page_imported_is_sent_after_commit(
    site, notion, downloader, django_capture_on_commit_callbacks
):
    received = []

    def handler(sender, **kwargs):
        received.append(kwargs)

    page_imported.connect(handler)
    try:
        notion.add_page(post_props(), body(fn.para("x")))
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            apply(downloader=downloader)
        assert received == []
        for callback in callbacks:
            callback()
    finally:
        page_imported.disconnect(handler)

    assert len(received) == 1
    assert received[0]["page"].pk == BlogPost.objects.get().pk
    assert received[0]["action"] == "CREATE"
    assert received[0]["revision"] is not None


@pytest.mark.django_db
def test_allow_slug_change(site, notion, downloader, monkeypatch):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    notion.edit(page_id, properties={"Slug": fn.rich("renamed")})
    monkeypatch.setattr(type(get_importer("blog")), "allow_slug_change", True)

    result, _ = apply(downloader=downloader)

    assert [i.action for i in result.items] == ["UPDATE"]
    latest = BlogPost.objects.get().get_latest_revision_as_object()
    assert latest.slug == "renamed"


@pytest.mark.django_db
def test_celery_run_rechecks_publish_rights(
    config, notion, downloader, editors, monkeypatch
):
    notion.add_page(post_props(status="Published"), body(fn.para("x")), source="5" * 32)
    run = _runs.create_run(
        importer_key="blog",
        mode="apply",
        actor=editors["publisher"],
        config=config,
        publish=True,
        queue=False,
    )
    editors["publisher"].groups.clear()
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)

    run_import(run.pk)

    item = ImportRun.objects.get(pk=run.pk).items.get()
    assert item.action == "CREATE"
    assert item.publish is False
    assert BlogPost.objects.get().live is False
