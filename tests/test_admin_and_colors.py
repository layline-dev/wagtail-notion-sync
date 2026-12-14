"""The Wagtail admin views, and text colours."""

import pytest
from django.template import Context, Template
from django.test import override_settings
from django.urls import reverse

from tests import fake_notion as fn
from tests.helpers import apply, body, post_props
from tests.testapp.models import Article
from wagtail_notion_sync import _runs
from wagtail_notion_sync._policy import canonical_rich_text
from wagtail_notion_sync.models import ImportConfig, ImportRun
from wagtail_notion_sync.wagtail_hooks import editor_color_css

pytestmark = pytest.mark.django_db

SOURCE = "2" * 32


@pytest.fixture
def config(site):
    return ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id=SOURCE
    )


def test_configs_are_managed_in_the_admin(admin_client, site):
    url = reverse("notion_import_configs:add")
    response = admin_client.post(
        url,
        {
            "name": "Blog",
            "importer_key": "blog",
            "notion_target": "",
            "source_id": f"https://www.notion.so/team/{'ab' * 16}?v={'cd' * 16}",
            "import_images": "0",
            "enabled": "on",
        },
    )
    assert response.status_code == 302, response.content[:2000]
    config = ImportConfig.objects.get()
    assert config.source_id == "ab" * 16
    assert config.options == {"import_images": False}
    edit = admin_client.get(reverse("notion_import_configs:edit", args=[config.pk]))
    assert edit.status_code == 200
    assert admin_client.get(reverse("notion_import_configs:index")).status_code == 200


def test_config_form_refuses_a_non_notion_source(admin_client, site):
    response = admin_client.post(
        reverse("notion_import_configs:add"),
        {
            "name": "Bad",
            "importer_key": "blog",
            "source_id": "not an id",
            "enabled": "on",
        },
    )
    assert response.status_code == 200
    assert ImportConfig.objects.count() == 0


def test_config_version_bumps_on_every_save(config):
    first = config.version
    config.enabled = False
    config.save()
    assert config.version == first + 1


def test_preview_apply_and_history_through_the_admin(
    config, notion, downloader, editors, client, monkeypatch
):
    notion.add_page(post_props(), body(fn.para("x")), source=SOURCE)
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)
    client.force_login(editors["writer"])
    index = client.get(reverse("wagtail_notion_sync_runs:index"))
    assert index.status_code == 200
    assert b"Overwrite Wagtail edits" not in index.content

    response = client.post(
        reverse("wagtail_notion_sync_runs:preview", args=[config.pk]), {"publish": "on"}
    )
    run = ImportRun.objects.get()
    assert response.status_code == 302 and run.publish is True
    _runs.work_once()
    detail = client.get(reverse("wagtail_notion_sync_runs:detail", args=[run.pk]))
    assert b"Apply this preview" in detail.content and b"Hello world" in detail.content

    response = client.post(
        reverse("wagtail_notion_sync_runs:apply", args=[run.pk]),
        {"publish": "", "force": "on"},
    )
    applied = ImportRun.objects.exclude(pk=run.pk).get()
    assert applied.preview_id == run.pk and applied.force is False
    _runs.work_once()
    applied.refresh_from_db()
    assert applied.status == "succeeded", applied.error


def test_users_without_run_import_are_refused(config, client, django_user_model):
    user = django_user_model.objects.create_user("nobody", password="x", is_staff=True)
    client.force_login(user)

    assert client.get(reverse("wagtail_notion_sync_runs:index")).status_code in (
        302,
        403,
    )
    assert client.post(
        reverse("wagtail_notion_sync_runs:preview", args=[config.pk])
    ).status_code in (302, 403)
    assert not ImportRun.objects.exists()


def test_force_options_need_force_import(config, client, editors):
    client.force_login(editors["writer"])

    response = client.post(
        reverse("wagtail_notion_sync_runs:preview", args=[config.pk]),
        {"overwrite_wagtail_edits": "on"},
    )

    # Wagtail's admin turns PermissionDenied into a redirect with a message.
    assert response.status_code in (302, 403)
    assert not ImportRun.objects.exists()
    client.force_login(editors["publisher"])
    index = client.get(reverse("wagtail_notion_sync_runs:index"))
    assert b"Overwrite Wagtail edits" in index.content


def test_apply_refusal_is_shown(config, notion, downloader, editors, client):
    notion.add_page(post_props(), body(fn.para("x")), source=SOURCE)
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    _runs.run_now(run, fetch=downloader)
    client.force_login(editors["publisher"])

    response = client.post(
        reverse("wagtail_notion_sync_runs:apply", args=[run.pk]), follow=True
    )

    assert b"only be applied by the user who ran it" in response.content


def test_retry_button_for_interrupted_runs(config, editors, client):
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )
    ImportRun.objects.filter(pk=run.pk).update(status="interrupted")
    client.force_login(editors["writer"])
    detail = client.get(reverse("wagtail_notion_sync_runs:detail", args=[run.pk]))
    assert b"Retry as new run" in detail.content

    client.post(reverse("wagtail_notion_sync_runs:retry", args=[run.pk]))

    assert ImportRun.objects.filter(retry_of=run).count() == 1


# --- Text colours -----------------------------------------------------------


def colored_page(notion):
    return notion.add_page(
        {"Name": fn.title("Art"), "Summary": fn.rich("Sum")},
        [
            fn.para(
                "plain ",
                fn.text("red", color="red"),
                " ",
                fn.text("hl", color="yellow_background"),
            )
        ],
    )


def test_colours_are_dropped_and_counted_by_default(site, notion, downloader):
    colored_page(notion)

    result, _ = apply("articles", downloader=downloader)

    assert result.items[0].dropped == {"color": 2}
    html = Article.objects.get().get_latest_revision_as_object().body[0].value.source
    assert "span" not in html


@override_settings(WAGTAIL_NOTION_SYNC={"RICH_TEXT_COLORS": {"MODE": "class"}})
def test_class_mode_writes_registered_spans_where_enabled(site, notion, downloader):
    colored_page(notion)

    result, _ = apply("articles", downloader=downloader)

    assert result.items[0].dropped == {}
    html = Article.objects.get().get_latest_revision_as_object().body[0].value.source
    assert '<span class="notion-red">red</span>' in html
    assert '<span class="notion-yellow-background">hl</span>' in html
    features = Article.body.field.stream_block.child_blocks["text"].features
    assert canonical_rich_text(html, features).count("notion-") == 2


@override_settings(WAGTAIL_NOTION_SYNC={"RICH_TEXT_COLORS": {"MODE": "class"}})
def test_class_mode_drops_colours_where_the_field_lacks_the_feature(
    site, notion, downloader
):
    notion.add_page(post_props(), body(fn.para(fn.text("red", color="red"))))

    result, _ = apply(downloader=downloader)

    assert result.items[0].dropped == {"color": 1}


@override_settings(
    WAGTAIL_NOTION_SYNC={
        "RICH_TEXT_COLORS": {
            "MODE": "class",
            "COLORS": {"red": "#d44c47", "red_background": "#fdebec"},
        }
    }
)
def test_palette_css_for_templates_and_the_editor():

    html = Template("{% load wagtail_notion_sync %}{% notion_color_css %}").render(
        Context()
    )
    assert html == (
        "<style>.notion-red{color:#d44c47}"
        ".notion-red-background{background-color:#fdebec}</style>"
    )
    assert str(editor_color_css()) == html


def test_no_palette_renders_nothing():

    assert (
        Template("{% load wagtail_notion_sync %}{% notion_color_css %}").render(
            Context()
        )
        == ""
    )
    assert str(editor_color_css()) == ""
