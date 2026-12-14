"""System checks, the check command, and the image downloader."""

import http.server
import threading
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone
from wagtail.images import get_image_model

from tests import fake_notion as fn
from tests.conftest import png
from tests.helpers import apply, body, post_props
from tests.testapp.models import BlogPost
from wagtail_notion_sync import PageImporter, _checks, _images, prop, register
from wagtail_notion_sync._importer import unregister
from wagtail_notion_sync.exceptions import ContentError, SourceError
from wagtail_notion_sync.models import (
    ImportConfig,
    ImportedImage,
    ImportedPage,
    ImportRun,
)

# --- System checks ----------------------------------------------------------


def ids(messages):
    return sorted(m.id for m in messages)


def test_the_test_project_passes_every_check(db):
    assert _checks.check_settings() == []
    assert _checks.check_importers() == []
    assert _checks.check_configs() == []
    assert _checks.check_queue() == []


@override_settings(WAGTAIL_NOTION_SYNC={"NOPE": 1})
def test_e001_bad_settings():
    assert ids(_checks.check_settings()) == ["wagtail_notion_sync.E001"]


@override_settings(WAGTAIL_NOTION_SYNC={"NOTION_TARGET": "elsewhere"})
def test_e003_unknown_target():
    assert ids(_checks.check_settings()) == ["wagtail_notion_sync.E003"]


@override_settings(WAGTAIL_NOTION_SYNC={"DISPATCH": "celery"})
def test_e004_celery_missing(monkeypatch):
    monkeypatch.setattr(_checks.importlib.util, "find_spec", lambda name: None)
    assert ids(_checks.check_settings()) == ["wagtail_notion_sync.E004"]


def test_e006_notion_sync_missing(monkeypatch):
    monkeypatch.setattr(_checks.apps, "is_installed", lambda name: False)
    assert ids(_checks.check_settings()) == ["wagtail_notion_sync.E006"]


@pytest.fixture
def broken_importer():
    @register
    class Broken(PageImporter):
        key = "broken"
        page_model = BlogPost
        body_field = "nope"
        body_mapper = object
        fields = {
            "dek": prop.checkbox("Excerpt"),
            "missing": prop.text("Missing"),
            "featured": "not a reader",
        }

    yield Broken
    unregister("broken")


def test_e002_lists_every_importer_problem(broken_importer):
    messages = _checks.check_importers()
    assert ids(messages) == ["wagtail_notion_sync.E002"] * 7
    text = " | ".join(m.msg for m in messages)
    for expected in (
        "has no parent",
        'fields must map "title"',
        'field "featured" is not a prop.* reader',
        'field "missing" does not exist on BlogPost',
        'field "dek"',
        'body_field "nope" does not exist',
        "body_mapper must be a BodyMapper",
    ):
        assert expected in text


def test_e002_not_a_page_model():
    class NotPage(PageImporter):
        key = "x"
        page_model = ImportConfig

    assert NotPage().validate() == ["page_model must be a Wagtail Page model"]


def test_e005_inbound_mapping_on_a_page_model(monkeypatch):
    class Mapping:
        model = BlogPost
        inbound = True

    monkeypatch.setattr("notion_sync.mapping.registered", lambda: [Mapping()])
    assert ids(_checks.check_importers()) == ["wagtail_notion_sync.E005"]


def test_w003_class_mode_without_a_colour_feature(monkeypatch):
    with override_settings(WAGTAIL_NOTION_SYNC={"RICH_TEXT_COLORS": {"MODE": "class"}}):
        assert _checks.check_importers() == []
        monkeypatch.setattr(_checks, "_rich_text_features", lambda importer: [["bold"]])
        assert ids(_checks.check_importers()) == ["wagtail_notion_sync.W003"]


@pytest.mark.django_db
def test_w001_and_e003_for_configs():
    ImportConfig.objects.create(name="Gone", importer_key="gone", source_id="a" * 32)
    ImportConfig.objects.create(
        name="Far", importer_key="blog", source_id="b" * 32, notion_target="far"
    )
    assert ids(_checks.check_configs()) == [
        "wagtail_notion_sync.E003",
        "wagtail_notion_sync.W001",
    ]


@pytest.mark.django_db
def test_w002_stuck_queue():

    run = ImportRun.objects.create(importer_key="blog", mode="preview")
    ImportRun.objects.filter(pk=run.pk).update(
        created_at=timezone.now() - timedelta(days=1)
    )
    assert ids(_checks.check_queue()) == ["wagtail_notion_sync.W002"]


# --- wagtail_notion_sync_check ------------------------------------------------

SOURCE = "3" * 32


def full_props(**changes):
    """Every property the blog importer reads, as Notion returns them."""
    props = post_props(
        Author=fn.select(None),
        Topics=fn.relation(),
        Tags=fn.multi_select(),
        Hero=fn.files(),
        Featured=fn.checkbox(False),
    )
    props.update(changes)
    return {k: v for k, v in props.items() if v is not None}


def check(*args):
    out = StringIO()
    try:
        call_command("wagtail_notion_sync_check", *args, stdout=out)
    except CommandError as error:
        return out.getvalue(), str(error)
    return out.getvalue(), None


def test_check_command_passes_a_good_config(site, notion):
    ImportConfig.objects.create(name="Blog", importer_key="blog", source_id=SOURCE)
    notion.add_page(full_props(), body(fn.para("x")), source=SOURCE)

    output, error = check()

    assert error is None, output
    assert "No problems found." in output


def test_check_command_reports_missing_and_mistyped_properties(site, notion):
    ImportConfig.objects.create(name="Blog", importer_key="blog", source_id=SOURCE)
    props = full_props(Excerpt=None, Featured=fn.rich("yes"))
    notion.add_page(props, body(fn.para("x")), source=SOURCE)

    output, error = check("--config", "Blog")

    assert error == "2 problem(s) found."
    assert 'property "Excerpt" (for dek) is not in Notion.' in output
    assert 'property "Featured" (for featured) is a rich_text property' in output


def test_check_command_reports_unreadable_sources_and_unknown_importers(site, notion):
    ImportConfig.objects.create(name="Gone", importer_key="gone", source_id=SOURCE)
    ImportConfig.objects.create(name="Empty", importer_key="blog", source_id="4" * 32)
    notion.missing_sources.add("4" * 32)

    output, error = check()

    assert error == "2 problem(s) found."
    assert "No importer" in output and "cannot be read" in output


def test_check_command_notes_empty_sources_and_unmanaged_copies(
    site, notion, downloader
):

    config = ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id=SOURCE
    )
    output, error = check()
    assert "the source has no pages" in output and error is None
    notion.add_page(full_props(), body(fn.para("x")), source=SOURCE)
    apply(downloader=downloader, config=config, source=SOURCE)
    site["blog"].add_child(
        instance=BlogPost(title="Hello world", slug="hello-world-copy")
    )

    output, _ = check()

    assert "looks like an unmanaged copy" in output
    assert ImportedPage.objects.count() == 1


def test_check_command_unknown_config(db):
    assert check("--config", "Nope")[1] == "No import config named 'Nope'."


# --- Images -----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "ftp://e.com/a.png",
        "http:///a.png",
        "http://localhost/a.png",
        "http://x.localhost/a.png",
        "http://127.0.0.1/a.png",
        "http://10.0.0.1/a.png",
        "http://[::1]/a.png",
        "http://169.254.169.254/latest",
    ],
)
def test_non_public_urls_are_refused(url):
    with pytest.raises(ContentError):
        _images.check_url(url)


def test_public_url_passes():
    _images.check_url("https://files.example.com/a.png")


def test_dns_answers_must_all_be_public(monkeypatch):
    def answers(*addresses):
        return lambda *a, **k: [(2, 1, 6, "", (address, 443)) for address in addresses]

    monkeypatch.setattr(_images.socket, "getaddrinfo", answers("93.184.215.14"))
    assert _images.public_address("e.com", 443) == "93.184.215.14"
    monkeypatch.setattr(
        _images.socket, "getaddrinfo", answers("93.184.215.14", "10.1.1.1")
    )
    with pytest.raises(ContentError):
        _images.public_address("e.com", 443)
    monkeypatch.setattr(_images.socket, "getaddrinfo", answers())
    with pytest.raises(SourceError):
        _images.public_address("e.com", 443)

    def fail(*a, **k):
        raise OSError("no")

    monkeypatch.setattr(_images.socket, "getaddrinfo", fail)
    with pytest.raises(SourceError):
        _images.public_address("e.com", 443)


class Handler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
    seen: list[dict[str, str]] = []

    def do_GET(self):  # noqa: N802
        Handler.seen.append(dict(self.headers))
        status, headers, content = self.routes.get(self.path, (404, {}, b""))
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    """A loopback server, with the public-address rules relaxed for it only."""
    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(_images, "check_url", lambda url: None)
    monkeypatch.setattr(_images, "public_address", lambda host, port: "127.0.0.1")
    Handler.routes = {}
    Handler.seen = []
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_download_ok_sends_the_user_agent(server):
    Handler.routes["/a.png"] = (200, {"Content-Type": "image/png"}, png())

    with override_settings(WAGTAIL_NOTION_SYNC={"IMAGE_USER_AGENT": "probe/1"}):
        result = _images.download(f"{server}/a.png")

    assert result.content == png() and result.content_type == "image/png"
    assert Handler.seen[0]["User-Agent"] == "probe/1"


@pytest.mark.parametrize(
    ("route", "error", "message"),
    [
        ((200, {"Content-Type": "text/html"}, b"<html>"), ContentError, "content type"),
        (
            (200, {"Content-Type": "image/png", "Content-Length": "999999"}, b""),
            ContentError,
            "IMAGE_MAX_BYTES",
        ),
        (
            (200, {"Content-Type": "image/png"}, b"x" * 2048),
            ContentError,
            "IMAGE_MAX_BYTES",
        ),
        ((403, {}, b""), _images.ExpiredURL, "refused"),
        ((500, {}, b""), SourceError, "HTTP 500"),
    ],
)
def test_download_limits(server, route, error, message):
    Handler.routes["/a"] = route
    with override_settings(WAGTAIL_NOTION_SYNC={"IMAGE_MAX_BYTES": 1024}):
        with pytest.raises(error, match=message):
            _images.download(f"{server}/a")


def test_redirects_are_checked_again(server, monkeypatch):
    Handler.routes["/r"] = (302, {"Location": "http://10.0.0.1/a.png"}, b"")
    checked = []
    real = _images.ContentError

    def check(url):
        checked.append(url)
        if "10.0.0.1" in url:
            raise real("non-public")

    monkeypatch.setattr(_images, "check_url", check)
    with pytest.raises(ContentError):
        _images.download(f"{server}/r")
    assert checked == [f"{server}/r", "http://10.0.0.1/a.png"]


@pytest.mark.django_db
def test_get_or_import_reuses_files_and_refreshes_expired_urls(site, downloader):
    downloader.responses["https://s/a.png"] = png()
    downloader.expired.add("https://s/old.png")

    first = _images.get_or_import(
        "k1",
        "https://s/old.png",
        title="A",
        fetch=downloader,
        refresh=lambda: "https://s/a.png",
    )
    again = _images.get_or_import("k1", "https://s/a.png", title="A", fetch=downloader)
    same_file = _images.get_or_import(
        "k2", "https://s/a.png", title="B", fetch=downloader
    )

    assert first == again == same_file
    assert get_image_model().objects.count() == 1
    assert ImportedImage.objects.count() == 2
    with pytest.raises(_images.ExpiredURL):
        _images.get_or_import("k3", "https://s/old.png", title="C", fetch=downloader)


@pytest.mark.django_db
@override_settings(WAGTAIL_NOTION_SYNC={"IMAGE_COLLECTION": "From Notion"})
def test_images_go_to_the_named_collection(site, downloader):
    downloader.responses["https://s/a.png"] = png()

    pk = _images.get_or_import("k", "https://s/a.png", title="", fetch=downloader)

    image = get_image_model().objects.get(pk=pk)
    assert image.collection.name == "From Notion" and image.title == "Notion image"


@pytest.mark.django_db
def test_unreadable_image_is_refused(site, downloader):
    downloader.responses["https://s/a.png"] = b"not an image"
    with pytest.raises(ContentError):
        _images.get_or_import("k", "https://s/a.png", title="A", fetch=downloader)
