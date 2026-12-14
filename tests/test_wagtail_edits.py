"""The Wagtail-edit rule, through Wagtail's real edit view.

An editor's unchanged Publish must not look like an edit (the rich-text and
StreamField round trip is canonicalised on both sides); real edits to owned
fields must stop the importer unless overwrite is asked for; edits to fields
the importer does not own are carried forward.
"""

import pytest
from wagtail.images import get_image_model

from tests import fake_notion as fn
from tests.conftest import png
from tests.editing import edit_form_data, post_edit, post_revert
from tests.helpers import actions, apply, body, plan, post_props
from tests.testapp.models import Article, BlogPost
from wagtail_notion_sync.models import ImportedPage

pytestmark = pytest.mark.django_db


@pytest.fixture
def imported(site, notion, downloader, editors, client):
    page_id = notion.add_page(
        post_props(
            Tags=fn.multi_select("b", "a"),
            Author=fn.select("Ada Lovelace"),
            Topics=fn.multi_select("Python", "Django"),
            Hero=fn.files("https://files.example.com/hero.png?sig=1"),
        ),
        body(
            fn.heading(1, "Intro"),
            fn.para(
                "Some ",
                fn.text("bold", bold=True),
                " and a ",
                fn.text("link", href="https://example.com/x?a=1&b=2"),
            ),
            fn.bullet("one"),
            fn.bullet("two", children=[fn.bullet("nested")]),
            fn.numbered("first"),
            fn.quote("Quoted"),
            fn.image("https://files.example.com/body.png?sig=1", caption="Cap"),
            fn.divider(),
            fn.block("code", None, rich_text=fn.rt("print(1)"), language="python"),
        ),
    )
    apply(downloader=downloader)
    client.force_login(editors["publisher"])
    return page_id


def latest(page_id_db: int) -> BlogPost:
    return BlogPost.objects.get(pk=page_id_db).get_latest_revision_as_object()


def test_unchanged_editor_publish_is_not_an_edit(imported, notion, downloader, client):
    post = BlogPost.objects.get()
    post_edit(client, post, edit_form_data(latest(post.pk)), publish=True)
    post = BlogPost.objects.get()
    assert post.live
    notion.edit(imported, properties={"Excerpt": fn.rich("A better dek")})

    result = plan()

    assert actions(result) == ["UPDATE"]
    assert result.items[0].wagtail_edited is False


def test_unchanged_editor_publish_without_notion_change_is_a_no_op(imported, client):
    post = BlogPost.objects.get()
    post_edit(client, post, edit_form_data(latest(post.pk)), publish=True)

    result = plan()

    assert actions(result) == ["NO-OP"]
    assert result.items[0].wagtail_edited is False


def test_editor_body_edit_then_notion_change_is_skipped(imported, notion, client):
    post = BlogPost.objects.get()
    data = edit_form_data(latest(post.pk))
    data["body-1-value"] = data["body-1-value"].replace("Some", "Edited")
    post_edit(client, post, data, publish=False)
    notion.edit(imported, properties={"Excerpt": fn.rich("A better dek")})

    result = plan()

    assert actions(result) == ["SKIP"]
    assert "edited in Wagtail since the last import" in result.items[0].reason
    assert "pub" in result.items[0].reason


def test_editor_edit_with_overwrite_updates_and_names_fields(
    imported, notion, client, editors
):
    post = BlogPost.objects.get()
    data = edit_form_data(latest(post.pk))
    data["dek"] = "Editor dek"
    post_edit(client, post, data, publish=False)
    notion.edit(imported, properties={"Excerpt": fn.rich("A better dek")})

    result = plan(overwrite_wagtail_edits=True, actor=editors["publisher"])

    assert actions(result) == ["UPDATE"]
    assert result.items[0].replaced_fields == ["dek"]


def test_editor_adds_an_image_to_the_body_then_notion_change_skips(
    imported, notion, client
):
    post = BlogPost.objects.get()
    data = edit_form_data(latest(post.pk))
    count = data["body-count"]
    image = get_image_model().objects.create(
        title="Editor's", width=4, height=3, file="x.png"
    )
    data["body-count"] = count + 1
    data[f"body-{count}-type"] = "image"
    data[f"body-{count}-deleted"] = ""
    data[f"body-{count}-order"] = count
    data[f"body-{count}-id"] = ""
    data[f"body-{count}-value-image"] = image.pk
    data[f"body-{count}-value-caption"] = ""
    post_edit(client, post, data, publish=False)
    notion.edit(imported, properties={"Excerpt": fn.rich("A better dek")})

    result = plan()

    assert actions(result) == ["SKIP"]


def test_promote_only_edit_is_carried_forward(imported, notion, downloader, client):
    post = BlogPost.objects.get()
    data = edit_form_data(latest(post.pk))
    data["seo_title"] = "Promoted title"
    post_edit(client, post, data, publish=False)
    notion.edit(imported, properties={"Excerpt": fn.rich("A better dek")})

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["UPDATE"]
    obj = latest(post.pk)
    assert obj.seo_title == "Promoted title"
    assert obj.dek == "A better dek"


def test_revision_restore_counts_as_an_edit(imported, notion, downloader, client):
    post = BlogPost.objects.get()
    first_revision = post.latest_revision_id
    notion.edit(imported, properties={"Excerpt": fn.rich("Second dek")})
    apply(downloader=downloader)
    # The editor restores the first revision through the revisions view.
    old = BlogPost.objects.get(pk=post.pk).revisions.get(pk=first_revision).as_object()
    post_revert(client, post, first_revision, edit_form_data(old), publish=False)
    notion.edit(imported, properties={"Excerpt": fn.rich("Third dek")})

    result = plan()

    assert actions(result) == ["SKIP"]


def test_publish_is_never_planned_on_an_editor_revision(imported, editors, client):
    post = BlogPost.objects.get()
    post_edit(client, post, edit_form_data(latest(post.pk)), publish=False)
    # Hash unchanged (no real edit), but the latest revision is the editor's.
    result = plan(publish=True, actor=editors["publisher"])

    assert actions(result) == ["NO-OP"]


def test_draft_update_on_unowned_editor_change_does_not_publish(
    imported, notion, downloader, client, editors
):
    notion.edit(imported, properties={"Status": fn.select("Published")})
    apply(downloader=downloader, publish=True, actor=editors["publisher"])
    post = BlogPost.objects.get()
    assert post.live
    data = edit_form_data(latest(post.pk))
    data["seo_title"] = "Unpublished promote change"
    post_edit(client, post, data, publish=False)
    notion.edit(imported, properties={"Excerpt": fn.rich("Changed")})

    result, outcomes = apply(
        downloader=downloader, publish=True, actor=editors["publisher"]
    )

    assert actions(result) == ["UPDATE"]
    assert result.items[0].publish is False
    assert "does not own" in result.items[0].publish_reason
    assert BlogPost.objects.get().seo_title == ""


def test_struct_child_named_id_is_content(site, notion, downloader, client, editors):
    page_id = notion.add_page(
        {"Name": fn.title("Art"), "Summary": fn.rich("Sum")}, [fn.para("text")]
    )
    apply("articles", downloader=downloader)
    article = Article.objects.get()
    obj = article.get_latest_revision_as_object()
    obj.body = [
        *[(b.block_type, b.value) for b in obj.body],
        ("pair", {"id": "x1", "label": "L"}),
    ]
    # An editor adds the pair block, then saves unchanged once more.
    client.force_login(editors["publisher"])
    post_edit(client, article, edit_form_data(obj), publish=False)
    record = ImportedPage.objects.get()
    record.wagtail_hash = __import__(
        "wagtail_notion_sync._policy", fromlist=["x"]
    ).digest(
        __import__("wagtail_notion_sync._policy", fromlist=["x"]).owned_snapshot(
            __import__("wagtail_notion_sync._importer", fromlist=["x"]).get_importer(
                "articles"
            ),
            Article.objects.get().get_latest_revision_as_object(),
            __import__("wagtail_notion_sync._plan", fromlist=["x"]).image_keys(),
        )
    )
    record.save()
    data = edit_form_data(Article.objects.get().get_latest_revision_as_object())
    index = [k for k, v in data.items() if v == "pair"][0].split("-")[1]
    data[f"body-{index}-value-id"] = "x2"
    post_edit(client, article, data, publish=False)
    notion.edit(page_id, properties={"Summary": fn.rich("Sum 2")})

    assert actions(plan("articles")) == ["SKIP"]


def test_png_helper_makes_an_image():
    assert png().startswith(b"\x89PNG")
