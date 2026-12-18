"""Planning decisions: properties, references, boundaries, identity, links."""

import httpx
import pytest
from django.test import override_settings
from wagtail.images import get_image_model
from wagtail.models import Page

from tests import fake_notion as fn
from tests.conftest import png
from tests.helpers import actions, apply, body, plan, post_props
from tests.testapp.models import BlogPost, PersonPage
from wagtail_notion_sync._ids import canonical_id
from wagtail_notion_sync.exceptions import ConfigurationError
from wagtail_notion_sync.models import ImportConfig, ImportedImage, ImportedPage

pytestmark = pytest.mark.django_db


def test_missing_body_boundary_is_a_skip(site, notion):
    notion.add_page(post_props(), [fn.para("No divider anywhere")])

    item = plan().items[0]

    assert item.action == "SKIP"
    assert "body boundary" in item.reason


def test_skipped_sections_and_skip_titles(site, notion, downloader):
    notion.add_page(
        post_props(),
        body(
            fn.para("Keep"),
            fn.heading(2, "Review notes"),
            fn.para("Drop me"),
            fn.heading(3, "Still dropped"),
            fn.heading(2, "Next"),
            fn.para("Keep too"),
        ),
    )
    notion.add_page(post_props("Template"), body(fn.para("x")))

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["CREATE", "SKIP"]
    text = str(BlogPost.objects.get().get_latest_revision_as_object().body.raw_data)
    assert "Keep" in text and "Keep too" in text
    assert "Drop me" not in text and "Still dropped" not in text


def test_required_property_empty_is_a_skip(site, notion):
    notion.add_page(post_props(name=""), body(fn.para("x")))

    item = plan().items[0]

    assert item.action == "SKIP"
    assert '"Name"' in item.reason


def test_ambiguous_page_reference_is_a_skip_listing_candidates(site, notion):
    people = site["ada"].get_parent()
    twin = people.add_child(instance=PersonPage(title="Ada Lovelace", slug="ada-2"))
    notion.add_page(post_props(Author=fn.select("Ada Lovelace")), body(fn.para("x")))

    item = plan().items[0]

    assert item.action == "SKIP"
    assert "more than one PersonPage" in item.reason
    assert str(twin.pk) in item.reason and str(site["ada"].pk) in item.reason


def test_missing_page_reference_is_a_skip(site, notion):
    notion.add_page(post_props(Author=fn.select("Nobody")), body(fn.para("x")))

    item = plan().items[0]

    assert item.action == "SKIP"
    assert 'No PersonPage matches "Nobody"' in item.reason


def test_relation_reference_uses_imported_page_then_title(site, notion, downloader):
    person_id = notion.add_page(
        {"Name": fn.title("Ada Lovelace")}, [], source=fn.PEOPLE_SOURCE
    )
    notion.add_page(post_props(Author=fn.relation(person_id)), body(fn.para("x")))

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["CREATE"]
    assert (
        BlogPost.objects.get().get_latest_revision_as_object().author_id
        == site["ada"].pk
    )


def test_truncated_relation_is_completed_from_property_items(site, notion, downloader):
    topic = notion.add_page({"Name": fn.title("Python")}, [], source=fn.TOPICS_SOURCE)
    prop = fn.relation(*[topic] * 25, has_more=True)
    page_id = notion.add_page(post_props(Topics=prop), body(fn.para("x")))
    notion.property_items[(page_id, prop["id"])] = [
        {"object": "property_item", "type": "relation", "relation": {"id": topic}}
    ]

    result = plan()

    assert actions(result) == ["CREATE"]
    assert result.items[0].payload["topics"] == [site["python"].pk]
    assert notion.count("GET", "/properties/") == 1


def test_blank_optional_property_never_erases_an_existing_value(
    site, notion, downloader
):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    notion.edit(
        page_id,
        properties={"Excerpt": fn.rich(""), "Date": fn.date(None)},
        blocks=body(fn.para("y")),
    )

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["UPDATE"]
    latest = BlogPost.objects.get().get_latest_revision_as_object()
    assert latest.dek == "A short dek"
    assert str(latest.published_date) == "2026-12-01"


def test_present_but_empty_image_property_clears_the_image(site, notion, downloader):
    page_id = notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/a.png?s=1")),
        body(fn.para("x")),
    )
    apply(downloader=downloader)
    assert BlogPost.objects.get().get_latest_revision_as_object().hero_image_id
    notion.edit(page_id, properties={"Hero": fn.files()})

    result, _ = apply(downloader=downloader)

    assert actions(result) == ["UPDATE"]
    assert BlogPost.objects.get().get_latest_revision_as_object().hero_image_id is None


def test_metadata_only_change_is_an_update(site, notion, downloader):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    notion.edit(page_id, properties={"Featured": fn.checkbox(True)})

    assert actions(plan()) == ["UPDATE"]


def test_slug_change_on_an_existing_page_is_a_skip(site, notion, downloader):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    notion.edit(page_id, properties={"Slug": fn.rich("other-slug")})

    item = plan().items[0]

    assert item.action == "SKIP"
    assert "Slug would change" in item.reason


def test_slug_taken_by_a_sibling_is_a_skip(site, notion):
    site["blog"].add_child(instance=BlogPost(title="Existing", slug="hello-world"))
    notion.add_page(post_props(), body(fn.para("x")))

    item = plan().items[0]

    assert item.action == "SKIP"
    assert "already has the slug" in item.reason


def test_deleted_page_previews_as_create(site, notion, downloader):
    notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    BlogPost.objects.get().delete()

    assert ImportedPage.objects.count() == 0
    assert actions(plan()) == ["CREATE"]


def test_deleted_image_is_imported_again(site, notion, downloader):
    notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/a.png?s=1")),
        body(fn.para("x")),
    )
    apply(downloader=downloader)
    get_image_model().objects.all().delete()
    assert ImportedImage.objects.count() == 0
    BlogPost.objects.get().delete()

    apply(downloader=downloader)

    assert len(downloader.calls) == 2
    assert BlogPost.objects.get().get_latest_revision_as_object().hero_image_id


def test_alias_target_is_refused(site, notion, downloader):
    notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    post = BlogPost.objects.get()
    alias = post.create_alias(parent=site["home"], update_slug="alias-copy")
    record = ImportedPage.objects.get()
    record.page = alias
    record.save()

    item = plan().items[0]

    assert item.action == "ERROR"
    assert "alias" in item.reason


def test_import_images_off_drops_and_counts(site, notion, downloader):
    notion.add_page(
        post_props(Hero=fn.files("https://files.example.com/a.png?s=1")),
        body(fn.image("https://files.example.com/b.png?s=1"), fn.para("x")),
    )

    result, _ = apply(downloader=downloader, import_images=False)

    assert result.items[0].dropped == {"image": 2}
    assert downloader.calls == []
    assert BlogPost.objects.get().get_latest_revision_as_object().hero_image_id is None


def test_unbaselined_page_matching_notion_is_adopted_without_a_revision(
    site, notion, downloader
):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    record = ImportedPage.objects.get()
    record.wagtail_hash = None
    record.last_revision = None
    record.source_hash = ""
    record.save()
    revisions = BlogPost.objects.get().revisions.count()

    result, outcomes = apply(downloader=downloader)

    assert actions(result) == ["NO-OP"]
    assert result.items[0].adopt
    assert BlogPost.objects.get().revisions.count() == revisions
    record.refresh_from_db()
    assert (
        record.wagtail_hash and record.source_hash and record.last_revision_id is None
    )
    notion.edit(page_id, properties={"Excerpt": fn.rich("Later")})
    assert actions(plan()) == ["UPDATE"]


def test_unbaselined_page_that_differs_is_skipped_unless_overwritten(
    site, notion, downloader, editors
):
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    record = ImportedPage.objects.get()
    record.wagtail_hash = None
    record.save()
    notion.edit(page_id, properties={"Excerpt": fn.rich("Different")})

    assert (
        plan().items[0].reason
        == "No import baseline; Wagtail content differs from Notion."
    )
    item = plan(overwrite_wagtail_edits=True, actor=editors["publisher"]).items[0]
    assert item.action == "UPDATE"
    assert item.replaced_fields == ["dek"]


def test_page_ids_accept_urls_and_dashed_ids(site, notion):
    page_id = notion.add_page(post_props(), body(fn.para("x")), source=None)
    url = f"https://www.notion.so/My-Post-{page_id.replace('-', '')}?pvs=4"

    result = plan(source=None, page_ids=[url, page_id])

    assert result.discovered == 1
    assert result.items[0].notion_page_id == canonical_id(page_id)


def test_too_many_pages_are_refused(site, notion):
    for n in range(3):
        notion.add_page(post_props(f"P{n}"), body(fn.para("x")))

    with override_settings(WAGTAIL_NOTION_SYNC={"MAX_PAGES_PER_RUN": 2}):
        with pytest.raises(ConfigurationError, match="MAX_PAGES_PER_RUN"):
            plan()


def test_orphans_are_reported_for_a_full_source_preview(site, notion, downloader):
    config = ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id="0" * 32
    )
    page_id = notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader, config=config)
    notion.sources[fn.SOURCE].remove(page_id)

    result = plan(config=config)

    assert actions(result) == ["ORPHANED"]
    assert BlogPost.objects.count() == 1


def test_notion_page_links_become_wagtail_page_links(site, notion, downloader):
    first = notion.add_page(
        post_props("First", Slug=fn.rich("first")), body(fn.para("x"))
    )
    apply(downloader=downloader)
    notion.add_page(
        post_props("Second", Slug=fn.rich("second")),
        body(
            fn.para(
                "See ",
                fn.mention(first, "First"),
                " and ",
                fn.text("missing", href="https://www.notion.so/Gone-" + "a" * 32),
            )
        ),
    )

    result, _ = apply(downloader=downloader)

    second = result.items[1]
    assert second.action == "CREATE"
    html = (
        BlogPost.objects.get(slug="second")
        .get_latest_revision_as_object()
        .body[0]
        .value.source
    )
    first_page = BlogPost.objects.get(slug="first")
    assert f'id="{first_page.pk}"' in html and 'linktype="page"' in html
    assert "notion.so" not in html
    assert any("not imported" in w for w in second.warnings)


def test_source_read_errors_are_per_page(site, notion):

    good = notion.add_page(post_props("Good", Slug=fn.rich("good")), body(fn.para("x")))
    bad = notion.add_page(post_props("Bad", Slug=fn.rich("bad")), body(fn.para("x")))
    notion.fail_next(
        "GET",
        f"/blocks/{bad}/children",
        httpx.Response(
            404, json={"object": "error", "code": "object_not_found", "message": "Gone"}
        ),
    )

    result = plan()

    assert actions(result) == ["CREATE", "ERROR"]
    assert good


def test_page_in_trash_is_a_skip(site, notion):
    page_id = notion.add_page(post_props(), body(fn.para("x")), source=None)
    notion.pages[page_id]["in_trash"] = True

    item = plan(source=None, page_ids=[page_id]).items[0]

    assert item.action == "SKIP"
    assert "trash" in item.reason


def test_wagtail_page_type_mismatch_is_an_error(site, notion, downloader):
    notion.add_page(post_props(), body(fn.para("x")))
    apply(downloader=downloader)
    record = ImportedPage.objects.get()
    record.page = Page.objects.get(pk=site["ada"].pk)
    record.save()

    item = plan().items[0]

    assert item.action == "ERROR"
    assert "PersonPage" in item.reason


def test_png_fixture():
    assert png()
