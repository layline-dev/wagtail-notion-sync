"""Guard rules that hold even when something changes between plan and apply.

Each test pins one rule that an earlier check would usually also enforce, so
the later check is shown to matter on its own.
"""

from datetime import timedelta

import pytest
from django.utils import timezone
from notion_sync.api import reader

from tests import fake_notion as fn
from tests.editing import edit_form_data, post_edit
from tests.helpers import apply, body, plan, post_props
from tests.testapp.models import BlogIndexPage, BlogPost
from wagtail_notion_sync import PageImporter, _runs, prop, register
from wagtail_notion_sync._apply import Applier
from wagtail_notion_sync._importer import get_importer, unregister
from wagtail_notion_sync._plan import Planner, RunOptions
from wagtail_notion_sync.exceptions import ContentError
from wagtail_notion_sync.models import ImportConfig, ImportedPage, ImportRun

pytestmark = pytest.mark.django_db


def latest(post):
    return BlogPost.objects.get(pk=post.pk).get_latest_revision_as_object()


def plan_then_apply(options, between, apply_options=None, downloader=None):
    importer = get_importer("blog")
    with reader("default") as session:
        planned = Planner(importer, session, options).plan(fn.SOURCE)
        between()
        applier = Applier(
            importer, session, apply_options or options, None, fetch=downloader
        )
        return planned, applier.apply(planned.items[0])


# --- Publishing ----------------------------------------------------------------


def test_an_actor_deactivated_before_apply_gets_a_draft(
    site, notion, downloader, editors
):
    notion.add_page(post_props(status="Published"), body(fn.para("x")))
    publisher = editors["publisher"]

    def deactivate():
        type(publisher).objects.filter(pk=publisher.pk).update(is_active=False)

    planned, outcome = plan_then_apply(
        RunOptions(publish=True, actor=publisher), deactivate, downloader=downloader
    )

    assert planned.items[0].publish is True
    assert outcome.published is False
    assert "is not active" in outcome.publish_reason
    assert BlogPost.objects.get().live is False


def test_rights_lost_before_an_update_is_applied_leave_a_draft(
    site, notion, downloader, editors
):
    page_id = notion.add_page(post_props(status="Ready"), body(fn.para("x")))
    apply(downloader=downloader)
    notion.edit(
        page_id,
        properties={"Status": fn.select("Published"), "Excerpt": fn.rich("New")},
    )
    publisher = editors["publisher"]

    planned, outcome = plan_then_apply(
        RunOptions(publish=True, actor=publisher),
        publisher.groups.clear,
        downloader=downloader,
    )

    assert str(planned.items[0].action) == "UPDATE"
    assert planned.items[0].publish is True
    assert outcome.published is False
    assert "cannot publish" in outcome.publish_reason
    assert BlogPost.objects.get().live is False


def test_apply_without_an_actor_never_publishes(site, notion, downloader, editors):
    notion.add_page(post_props(status="Published"), body(fn.para("x")))

    planned, outcome = plan_then_apply(
        RunOptions(publish=True, actor=editors["publisher"]),
        lambda: None,
        apply_options=RunOptions(publish=True, actor=None),
        downloader=downloader,
    )

    assert planned.items[0].publish is True
    assert outcome.published is False
    assert outcome.publish_reason == "no user to publish as"


def test_forced_runs_never_publish_even_a_publishable_status(site, notion, editors):
    notion.add_page(post_props(status="Published"), body(fn.para("x")))

    item = plan(force=True, publish=True, actor=editors["publisher"]).items[0]

    assert item.action == "CREATE"
    assert item.publish is False
    assert item.publish_reason == "forced runs never publish"


def test_an_allowed_status_is_imported_as_a_draft_only(site, notion, editors):
    notion.add_page(post_props(status="Idea"), body(fn.para("x")))

    item = plan(
        allow_statuses=["Idea"], publish=True, actor=editors["publisher"]
    ).items[0]

    assert item.action == "CREATE"
    assert item.publish is False
    assert item.publish_reason == "status is not publishable"


@pytest.fixture
def unpublished_import(site, notion, downloader, editors, client):
    """A publishable page imported as a draft, and an editor logged in."""
    page_id = notion.add_page(post_props(status="Published"), body(fn.para("x")))
    apply(downloader=downloader)
    client.force_login(editors["publisher"])
    return page_id


def test_publish_is_not_planned_on_an_unchanged_editor_draft(
    unpublished_import, editors, client
):
    post = BlogPost.objects.get()
    assert plan(publish=True, actor=editors["publisher"]).items[0].action == "PUBLISH"
    # The editor saves a draft without changing anything the importer owns.
    post_edit(client, post, edit_form_data(latest(post)), publish=False)

    item = plan(publish=True, actor=editors["publisher"]).items[0]

    assert item.action == "NO-OP"
    assert BlogPost.objects.get().live is False


def test_publish_stops_if_an_editor_saved_after_the_plan(
    unpublished_import, editors, client, downloader
):
    post = BlogPost.objects.get()

    def editor_saves():
        post_edit(client, post, edit_form_data(latest(post)), publish=False)

    with pytest.raises(ContentError, match="changed in Wagtail after it was planned"):
        plan_then_apply(
            RunOptions(publish=True, actor=editors["publisher"]),
            editor_saves,
            downloader=downloader,
        )
    assert BlogPost.objects.get().live is False


# --- Updates build on the latest revision ----------------------------------------


def test_an_update_keeps_an_editors_unpublished_unowned_change(
    site, notion, downloader, editors, client
):
    page_id = notion.add_page(post_props(status="Published"), body(fn.para("x")))
    apply(downloader=downloader, publish=True, actor=editors["publisher"])
    post = BlogPost.objects.get()
    assert post.live
    client.force_login(editors["publisher"])
    data = edit_form_data(latest(post))
    data["seo_title"] = "Draft promote title"
    post_edit(client, post, data, publish=False)
    notion.edit(page_id, properties={"Excerpt": fn.rich("New dek")})

    apply(downloader=downloader)

    revision = latest(post)
    assert revision.seo_title == "Draft promote title"
    assert revision.dek == "New dek"
    live = BlogPost.objects.get(pk=post.pk)
    assert live.seo_title == "" and live.dek == "A short dek"


# --- Date-times round-trip through the revision -----------------------------------


@pytest.fixture
def timed_importer(site):
    @register
    class Timed(PageImporter):
        key = "timed"
        page_model = BlogPost
        parent = PageImporter.single_parent(BlogIndexPage)
        body_field = None
        fields = {
            "title": prop.title("Name"),
            "slug": prop.slug("Slug", source="Name"),
            "go_live_at": prop.date("When"),
        }

    yield "timed"
    unregister("timed")


@pytest.mark.parametrize(
    "when", ["2020-12-01T10:30:00.000-05:00", "2020-12-01T15:30:00.000Z"]
)
def test_an_unchanged_date_time_is_not_an_edit(
    timed_importer, notion, downloader, when
):
    page_id = notion.add_page(
        {"Name": fn.title("Timed"), "Slug": fn.rich("timed"), "When": fn.date(when)}
    )
    apply(timed_importer, downloader=downloader)
    notion.edit(page_id, properties={"Name": fn.title("Timed again")})

    result = plan(timed_importer)

    assert [str(i.action) for i in result.items] == ["UPDATE"]
    assert result.items[0].wagtail_edited is False
    revision = BlogPost.objects.get().get_latest_revision_as_object()
    assert revision.go_live_at.isoformat() == "2020-12-01T15:30:00+00:00"


def test_an_unbaselined_page_with_an_offset_date_time_is_adopted(
    timed_importer, notion, downloader
):
    notion.add_page(
        {
            "Name": fn.title("Timed"),
            "Slug": fn.rich("timed"),
            "When": fn.date("2020-12-01T10:30:00.000-05:00"),
        }
    )
    apply(timed_importer, downloader=downloader)
    ImportedPage.objects.update(wagtail_hash=None, source_hash="")

    item = plan(timed_importer).items[0]

    assert str(item.action) == "NO-OP"
    assert item.adopt is True


# --- Preview rules at execution time ---------------------------------------------


def test_a_preview_that_expired_while_queued_is_not_applied(
    site, notion, downloader, editors
):
    config = ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id="9" * 32
    )
    notion.add_page(post_props(), body(fn.para("x")), source="9" * 32)
    preview = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    preview = _runs.run_now(preview, fetch=downloader)
    queued = _runs.apply_preview(preview, editors["writer"])
    ImportRun.objects.filter(pk=preview.pk).update(
        finished_at=timezone.now() - timedelta(days=1)
    )

    result = _runs.run_now(queued, fetch=downloader)

    assert result.status == "failed"
    assert result.error == "The preview is too old; preview again."
    assert BlogPost.objects.count() == 0
