"""Two workers racing for one run, on a real database (PostgreSQL in CI).

SQLite in memory cannot be shared between threads in tests, so these run on
PostgreSQL only; the claim logic itself is covered on both in test_runs.py.
"""

import threading

import pytest
from django.conf import settings
from django.db import connection

from tests import fake_notion as fn
from tests.helpers import body, post_props
from tests.testapp.models import BlogPost
from wagtail_notion_sync import _runs
from wagtail_notion_sync.models import ImportConfig, ImportRun

pytestmark = [
    # serialized_rollback restores the Wagtail root page that a flush removes.
    pytest.mark.django_db(transaction=True, serialized_rollback=True),
    pytest.mark.skipif(
        settings.DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql",
        reason="needs PostgreSQL",
    ),
]


def race(target, count=8):
    barrier = threading.Barrier(count)
    results = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            value = target()
        finally:
            connection.close()
        with lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_one_queued_run_is_claimed_once(site, editors):
    config = ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id="7" * 32
    )
    run = _runs.create_run(
        importer_key="blog", mode="preview", actor=editors["writer"], config=config
    )

    tokens = race(lambda: _runs.claim(run.pk))

    assert len([t for t in tokens if t is not None]) == 1
    assert ImportRun.objects.get(pk=run.pk).status == "running"


def test_racing_workers_apply_a_run_once(site, notion, downloader, editors):
    config = ImportConfig.objects.create(
        name="Blog", importer_key="blog", source_id="8" * 32
    )
    notion.add_page(post_props(), body(fn.para("x")), source="8" * 32)
    _runs.create_run(
        importer_key="blog", mode="apply", actor=editors["writer"], config=config
    )

    done = race(lambda: _runs.work_once(fetch=downloader), count=4)

    assert len([r for r in done if r is not None]) == 1
    assert BlogPost.objects.count() == 1
    assert BlogPost.objects.get().revisions.count() == 1
