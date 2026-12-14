import io
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
import respx
from django.contrib.auth.models import Group, Permission
from PIL import Image as PILImage
from wagtail.models import GroupPagePermission, Page, Site

from tests import fake_notion
from tests.testapp.models import BlogIndexPage, HomePage, PersonPage, TopicPage
from wagtail_notion_sync import _images


@pytest.fixture
def notion() -> Iterator[fake_notion.FakeNotion]:
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield fake_notion.FakeNotion(router)


@pytest.fixture
def site(db: Any) -> dict[str, Page]:
    root = Page.get_first_root_node()
    home = root.add_child(instance=HomePage(title="Home", slug="test-home"))
    Site.objects.update_or_create(
        is_default_site=True,
        defaults={"hostname": "localhost", "root_page": home, "site_name": "Test"},
    )
    blog = home.add_child(instance=BlogIndexPage(title="Blog", slug="blog"))
    people = home.add_child(instance=Page(title="People", slug="people"))
    ada = people.add_child(instance=PersonPage(title="Ada Lovelace", slug="ada"))
    topics = home.add_child(instance=Page(title="Topics", slug="topics"))
    python = topics.add_child(instance=TopicPage(title="Python", slug="python"))
    django = topics.add_child(instance=TopicPage(title="Django", slug="django"))
    return {
        "root": root,
        "home": home,
        "blog": blog,
        "ada": ada,
        "python": python,
        "django": django,
    }


def png(color: tuple[int, int, int] = (200, 10, 10)) -> bytes:
    out = io.BytesIO()
    PILImage.new("RGB", (4, 3), color).save(out, "PNG")
    return out.getvalue()


@dataclass
class FakeDownloader:
    """Stands in for the real image download; records every URL."""

    responses: dict[str, Any] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    expired: set[str] = field(default_factory=set)

    def __call__(self, url: str) -> _images.Download:
        self.calls.append(url)
        key = url.split("?", 1)[0]
        if url in self.expired or key in self.expired:
            raise _images.ExpiredURL("expired")
        result = self.responses.get(url, self.responses.get(key))
        if isinstance(result, Exception):
            raise result
        if result is None:
            result = png()
        return _images.Download(result, "image/png")


@pytest.fixture
def downloader() -> FakeDownloader:
    return FakeDownloader()


@pytest.fixture
def editors(site: dict[str, Page], django_user_model: Any) -> dict[str, Any]:
    """A publisher, an editor who cannot publish, and an importer with force."""
    publishers = Group.objects.create(name="Publishers")
    writers = Group.objects.create(name="Writers")
    admin_access = Permission.objects.get(codename="access_admin")
    for group in (publishers, writers):
        group.permissions.add(admin_access)
        for perm in ("add_page", "change_page"):
            GroupPagePermission.objects.create(
                group=group,
                page=site["home"],
                permission=Permission.objects.get(
                    codename=perm, content_type__app_label="wagtailcore"
                ),
            )
    GroupPagePermission.objects.create(
        group=publishers,
        page=site["home"],
        permission=Permission.objects.get(codename="publish_page"),
    )
    run_import = Permission.objects.get(codename="run_import")
    force_import = Permission.objects.get(codename="force_import")
    publisher = django_user_model.objects.create_user("pub", password="x")
    publisher.groups.add(publishers)
    publisher.user_permissions.add(run_import, force_import)
    writer = django_user_model.objects.create_user("writer", password="x")
    writer.groups.add(writers)
    writer.user_permissions.add(run_import)
    return {"publisher": publisher, "writer": writer}
