"""Runs: queue, leases, preview then apply, fingerprints, retries, the CLI."""

from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from tests import fake_notion as fn
from tests.editing import edit_form_data, post_edit
from tests.helpers import body, post_props
from tests.testapp.models import BlogPost
from wagtail_notion_sync import _runs
from wagtail_notion_sync.exceptions import ConfigurationError, ContentError
from wagtail_notion_sync.models import ImportConfig, ImportRun
from wagtail_notion_sync.tasks import run_import

pytestmark = pytest.mark.django_db

SOURCE = "1" * 32


@pytest.fixture
def config(site):
    return ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id=SOURCE
    )


def add(notion, *args, **kwargs):
    return notion.add_page(*args, source=SOURCE, **kwargs)


def preview(config, actor, downloader, **kwargs):
    run = _runs.create_run(
        importer_key="blog",
        mode=ImportRun.Mode.PREVIEW,
        actor=actor,
        config=config,
        **kwargs,
    )
    return _runs.run_now(run, fetch=downloader)


def test_preview_then_apply(config, notion, downloader, editors):
    add(notion, post_props(), body(fn.para("x")))
    previewed = preview(config, editors["writer"], downloader)
    assert previewed.status == "succeeded"
    assert previewed.counts == {"CREATE": 1}
    assert BlogPost.objects.count() == 0

    applied = _runs.run_now(
        _runs.apply_preview(previewed, editors["writer"]), fetch=downloader
    )

    assert applied.status == "succeeded", applied.error
    assert applied.counts == {"CREATE": 1}
    assert BlogPost.objects.count() == 1
    item = applied.items.get()
    assert item.page_id == BlogPost.objects.get().pk and item.revision_id


def test_content_change_after_preview_stops_the_apply(
    config, notion, downloader, editors
):
    page_id = add(notion, post_props(), body(fn.para("x")))
    previewed = preview(config, editors["writer"], downloader)
    notion.edit(page_id, properties={"Excerpt": fn.rich("Changed")})

    applied = _runs.run_now(
        _runs.apply_preview(previewed, editors["writer"]), fetch=downloader
    )

    assert applied.status == "failed"
    assert applied.error == _runs.CHANGED
    assert BlogPost.objects.count() == 0


def test_a_new_source_page_after_preview_stops_the_apply(
    config, notion, downloader, editors
):
    add(notion, post_props("One", Slug=fn.rich("one")), body(fn.para("x")))
    previewed = preview(config, editors["writer"], downloader)
    add(notion, post_props("Two", Slug=fn.rich("two")), body(fn.para("x")))

    applied = _runs.run_now(
        _runs.apply_preview(previewed, editors["writer"]), fetch=downloader
    )

    assert applied.error == _runs.CHANGED


@pytest.mark.parametrize(
    "problem", ["other user", "expired", "config edited", "not succeeded"]
)
def test_a_preview_that_may_not_be_applied_is_refused(
    config, notion, downloader, editors, problem
):
    add(notion, post_props(), body(fn.para("x")))
    previewed = preview(config, editors["writer"], downloader)
    actor = editors["writer"]
    if problem == "other user":
        actor = editors["publisher"]
    elif problem == "expired":
        ImportRun.objects.filter(pk=previewed.pk).update(
            finished_at=timezone.now() - timedelta(hours=2)
        )
    elif problem == "config edited":
        config.name = "Renamed"
        config.save()
    else:
        ImportRun.objects.filter(pk=previewed.pk).update(status="failed")
    previewed.refresh_from_db()

    with pytest.raises(ConfigurationError):
        _runs.apply_preview(previewed, actor)


def test_a_run_is_claimed_once(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )

    first = _runs.claim(run.pk)
    second = _runs.claim(run.pk)

    assert first is not None and second is None


def test_one_running_run_per_config(config, editors):
    a = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    b = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )

    assert _runs.claim(a.pk) is not None
    assert _runs.claim(b.pk) is None
    assert ImportRun.objects.get(pk=b.pk).status == "queued"


def test_a_revoked_lease_stops_the_worker(config, notion, downloader, editors):
    add(notion, post_props(), body(fn.para("x")))
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )
    token = _runs.claim(run.pk)
    ImportRun.objects.filter(pk=run.pk).update(
        lease_expires=timezone.now() - timedelta(seconds=1)
    )
    assert _runs.recover_expired() == 1

    result = _runs.execute(ImportRun.objects.get(pk=run.pk), token, fetch=downloader)

    assert result.status == "interrupted"
    assert BlogPost.objects.count() == 0
    assert "no longer held" in result.log


def test_interrupted_run_retries_as_a_new_preview(config, editors):
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )
    _runs.claim(run.pk)
    ImportRun.objects.filter(pk=run.pk).update(
        lease_expires=timezone.now() - timedelta(seconds=1)
    )
    _runs.recover_expired()

    retry = _runs.retry_as_new_run(ImportRun.objects.get(pk=run.pk), editors["writer"])

    assert retry.mode == "preview" and retry.retry_of_id == run.pk
    with pytest.raises(ConfigurationError):
        _runs.retry_as_new_run(retry, editors["writer"])


def test_overwrite_queued_by_a_user_who_lost_force_import_skips(
    config, notion, downloader, editors, client
):

    page_id = add(notion, post_props(), body(fn.para("x")))
    preview_run = preview(config, editors["publisher"], downloader)
    _runs.run_now(
        _runs.apply_preview(preview_run, editors["publisher"]), fetch=downloader
    )
    post = BlogPost.objects.get()
    client.force_login(editors["publisher"])
    data = edit_form_data(post.get_latest_revision_as_object())
    data["dek"] = "Editor"
    post_edit(client, post, data, publish=False)
    notion.edit(page_id, properties={"Excerpt": fn.rich("Notion")})
    run = _runs.create_run(
        importer_key="blog",
        mode="apply",
        actor=editors["publisher"],
        config=config,
        overwrite_wagtail_edits=True,
    )
    editors["publisher"].user_permissions.remove(
        Permission.objects.get(codename="force_import")
    )

    result = _runs.run_now(run, fetch=downloader)

    assert result.counts == {"SKIP": 1}
    assert "no longer has force_import" in result.log


def test_worker_runs_queued_runs(config, notion, downloader, editors, monkeypatch):
    add(notion, post_props(), body(fn.para("x")))
    _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)
    out = StringIO()

    call_command("wagtail_notion_sync_worker", "--once", stdout=out)

    assert "succeeded" in out.getvalue()
    assert not ImportRun.objects.filter(status="queued").exists()


def test_celery_dispatch_sends_the_run_on_commit(
    config, editors, settings, django_capture_on_commit_callbacks, monkeypatch
):
    sent = []
    monkeypatch.setattr("wagtail_notion_sync.tasks.run_import.delay", sent.append)
    settings.WAGTAIL_NOTION_SYNC = {"DISPATCH": "celery"}

    with django_capture_on_commit_callbacks(execute=True):
        run = _runs.create_run(
            importer_key="blog", mode="preview", actor=editors["writer"], config=config
        )

    assert sent == [run.pk]


def test_celery_task_runs_a_queued_run(
    config, notion, downloader, editors, monkeypatch
):

    add(notion, post_props(), body(fn.para("x")))
    run = _runs.create_run(
        importer_key="blog",
        mode="preview",
        actor=editors["writer"],
        config=config,
        queue=False,
    )
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)

    run_import(run.pk)
    run_import(run.pk)  # already taken: does nothing

    assert ImportRun.objects.get(pk=run.pk).status == "succeeded"


# --- CLI --------------------------------------------------------------------


def cli(*args):
    out = StringIO()
    call_command("wagtail_notion_sync_import", *args, stdout=out)
    return out.getvalue()


def test_cli_dry_run_writes_nothing(config, notion):
    add(notion, post_props(), body(fn.para("x")))

    output = cli("blog", "--all", "--dry-run")

    assert "CREATE" in output and "Hello world" in output
    assert BlogPost.objects.count() == 0
    assert ImportRun.objects.get().origin == "cli"


def test_cli_imports_drafts_without_a_user(config, notion, monkeypatch, downloader):
    add(notion, post_props(), body(fn.para("x")))
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)

    cli("blog", "--all")

    assert BlogPost.objects.get().live is False


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--publish"], "--publish needs --user"),
        (["--force"], "force_import"),
        (["--allow-status", "Idea"], "force_import"),
        (["--overwrite-wagtail-edits"], "force_import"),
        (["--overwrite-wagtail-edits", "--user", "writer"], "force_import"),
        (["--publish", "--user", "writer"], "cannot publish"),
        (["--user", "nobody"], "No active user"),
    ],
)
def test_cli_refuses_flags_without_authority(config, editors, args, message):
    with pytest.raises(CommandError, match=message):
        cli("blog", "--all", *args)


def test_cli_publishes_with_a_publisher(
    config, notion, editors, monkeypatch, downloader
):
    add(notion, post_props(status="Published"), body(fn.para("x")))
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)

    output = cli("blog", "--all", "--publish", "--user", "pub")

    assert "[publish]" in output
    assert BlogPost.objects.get().live


def test_cli_page_id_without_config(site, notion, monkeypatch, downloader):
    page_id = notion.add_page(post_props(), body(fn.para("x")), source=None)
    monkeypatch.setattr("wagtail_notion_sync._images.download", downloader)

    cli("blog", "--page-id", page_id.replace("-", ""))

    assert BlogPost.objects.count() == 1


def test_cli_unknown_importer_and_config(config):
    with pytest.raises(CommandError, match="No importer"):
        cli("nope", "--all")
    with pytest.raises(CommandError, match="No import config"):
        cli("blog", "--all", "--config", "Missing")


def test_a_page_that_fails_is_an_error_and_the_run_continues(
    config, notion, downloader, editors
):
    add(
        notion,
        post_props("Bad", Slug=fn.rich("bad"), Hero=fn.files("https://s/bad.png?x=1")),
        body(fn.para("x")),
    )
    add(notion, post_props("Good", Slug=fn.rich("good")), body(fn.para("x")))
    downloader.responses["https://s/bad.png"] = ContentError(
        "Image has the content type text/html."
    )
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )

    result = _runs.run_now(run, fetch=downloader)

    assert result.status == "succeeded"
    assert result.counts == {"ERROR": 1, "CREATE": 1}
    bad = result.items.get(action="ERROR")
    assert bad.reason == "Image has the content type text/html."
    assert list(BlogPost.objects.values_list("slug", flat=True)) == ["good"]


def test_an_unexpected_exception_fails_the_run(
    config, notion, downloader, editors, monkeypatch
):
    add(notion, post_props(), body(fn.para("x")))
    run = _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )

    def boom(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr("wagtail_notion_sync._apply.Applier.apply", boom)
    result = _runs.run_now(run, fetch=downloader)

    assert result.status == "failed"
    assert "RuntimeError" in result.error or "bug" in result.error
    assert BlogPost.objects.count() == 0
