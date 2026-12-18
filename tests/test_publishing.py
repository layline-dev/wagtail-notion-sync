"""Publishing, draft safety, and what each run option may and may not do."""

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from notion_sync.api import reader

from tests import fake_notion as fn
from tests.conftest import png
from tests.helpers import actions, apply, body, plan, post_props
from tests.testapp.models import BlogPost, PersonPage
from wagtail_notion_sync._apply import Applier
from wagtail_notion_sync._importer import get_importer
from wagtail_notion_sync._plan import Planner, RunOptions
from wagtail_notion_sync._runs import has_force
from wagtail_notion_sync.models import ImportedPage

pytestmark = pytest.mark.django_db


def test_create_publishes_only_with_a_publishable_status_and_a_publisher(
    site, notion, downloader, editors
):
    notion.add_page(post_props(status="Published"), body(fn.para("x")))

    result, outcomes = apply(
        downloader=downloader, publish=True, actor=editors["publisher"]
    )

    assert result.items[0].publish is True
    assert outcomes[0].published is True
    assert BlogPost.objects.get().live is True


@pytest.mark.parametrize(
    ("status", "publish", "who", "reason"),
    [
        ("Ready", True, "publisher", "status is not publishable"),
        ("Published", False, "publisher", "publish not requested"),
        ("Published", True, None, "no user to publish as"),
        ("Published", True, "writer", "writer cannot publish this page"),
    ],
)
def test_create_stays_a_draft_when_publishing_is_not_allowed(
    site, notion, downloader, editors, status, publish, who, reason
):
    notion.add_page(post_props(status=status), body(fn.para("x")))
    actor = editors[who] if who else None

    result, _ = apply(downloader=downloader, publish=publish, actor=actor)

    assert result.items[0].publish is False
    assert result.items[0].publish_reason == reason
    assert BlogPost.objects.get().live is False


def test_force_admits_any_status_as_a_draft_and_never_publishes(
    site, notion, downloader, editors
):
    notion.add_page(post_props(status="Idea"), body(fn.para("x")))

    result, _ = apply(
        downloader=downloader, publish=True, force=True, actor=editors["publisher"]
    )

    assert actions(result) == ["CREATE"]
    assert result.items[0].publish is False
    assert BlogPost.objects.get().live is False


def test_allow_status_admits_that_status_only(site, notion, downloader):
    notion.add_page(post_props("One", status="Idea"), body(fn.para("x")))
    notion.add_page(post_props("Two", status="Draft"), body(fn.para("x")))

    result = plan(allow_statuses=["Idea"])

    assert actions(result) == ["CREATE", "SKIP"]


def test_status_only_change_makes_no_revision(site, notion, downloader):
    page_id = notion.add_page(post_props(status="Ready"), body(fn.para("x")))
    apply(downloader=downloader)
    revisions = BlogPost.objects.get().revisions.count()
    notion.edit(page_id, properties={"Status": fn.select("Published")})

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["NO-OP"]
    assert BlogPost.objects.get().revisions.count() == revisions
    assert ImportedPage.objects.get().source_last_edited is not None


def test_publish_action_publishes_the_importers_own_draft(
    site, notion, downloader, editors
):
    page_id = notion.add_page(post_props(status="Ready"), body(fn.para("x")))
    apply(downloader=downloader)
    notion.edit(page_id, properties={"Status": fn.select("Published")})

    result, outcomes = apply(
        downloader=downloader, publish=True, actor=editors["publisher"]
    )

    assert actions(result) == ["PUBLISH"]
    assert outcomes[0].published
    assert BlogPost.objects.get().live


def test_rights_lost_before_apply_leave_a_draft(site, notion, downloader, editors):

    notion.add_page(post_props(status="Published"), body(fn.para("x")))
    publisher = editors["publisher"]
    options = RunOptions(publish=True, actor=publisher)
    importer = get_importer("blog")
    with reader("default") as session:
        planned = Planner(importer, session, options).plan(fn.SOURCE)
        assert planned.items[0].publish
        publisher.groups.clear()
        outcome = Applier(importer, session, options, None, fetch=downloader).apply(
            planned.items[0]
        )

    assert outcome.published is False
    assert "cannot publish" in outcome.publish_reason
    assert BlogPost.objects.get().live is False


def test_draft_update_never_touches_the_live_page(site, notion, downloader, editors):
    page_id = notion.add_page(
        post_props(
            "Old title",
            Slug=fn.rich("post"),
            Tags=fn.multi_select("old"),
            Author=fn.select("Ada Lovelace"),
            Topics=fn.multi_select("Python"),
            Hero=fn.files("https://files.example.com/old.png?sig=1"),
        ),
        body(fn.para("Old body")),
    )
    downloader.responses["https://files.example.com/new.png"] = png((1, 2, 3))
    apply(downloader=downloader)
    BlogPost.objects.get().get_latest_revision().publish()
    live = BlogPost.objects.get()
    old_hero = live.hero_image_id
    other = PersonPage(title="Grace Hopper", slug="grace")
    site["ada"].get_parent().add_child(instance=other)
    notion.edit(
        page_id,
        properties={
            "Name": fn.title("New title"),
            "Tags": fn.multi_select("new"),
            "Author": fn.select("Grace Hopper"),
            "Topics": fn.multi_select("Django"),
            "Hero": fn.files("https://files.example.com/new.png?sig=1"),
        },
        blocks=body(fn.para("New body")),
    )

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["UPDATE"]
    fresh = BlogPost.objects.get()
    assert fresh.title == "Old title"
    assert "Old body" in fresh.body[0].value.source
    assert [t.name for t in fresh.tags.all()] == ["old"]
    assert fresh.author_id == site["ada"].pk
    assert [t.pk for t in fresh.topics.all()] == [site["python"].pk]
    assert fresh.hero_image_id == old_hero
    response = Client().get(fresh.url)
    assert response.status_code == 200
    html = response.content.decode()
    assert "Old title" in html and "Old body" in html and "Ada Lovelace" in html
    assert "New" not in html and "Grace" not in html and "Django" not in html

    fresh.get_latest_revision().publish()
    published = BlogPost.objects.get()
    assert published.title == "New title"
    assert "New body" in published.body[0].value.source
    assert [t.name for t in published.tags.all()] == ["new"]
    assert published.author_id == other.pk
    assert [t.pk for t in published.topics.all()] == [site["django"].pk]
    assert published.hero_image_id != old_hero


def test_force_import_permission_is_the_overwrite_authority(editors):

    assert has_force(editors["publisher"]) is True
    assert has_force(editors["writer"]) is False
    editors["publisher"].user_permissions.remove(
        Permission.objects.get(codename="force_import")
    )
    fresh = type(editors["publisher"]).objects.get(pk=editors["publisher"].pk)
    assert has_force(fresh) is False
