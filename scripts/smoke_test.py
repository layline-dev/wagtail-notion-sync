"""Exercise an installed copy of the package, not the source tree.

Run it from outside the repository, with the interpreter of an environment
the built wheel was installed into:

    python /path/to/scripts/smoke_test.py

A test run from the repository root can pass against the source files while
the wheel is broken or missing a module. This one fails unless the package is
imported from site-packages.
"""

import sys
from pathlib import Path

import django
from django.conf import settings
from django.core.management import call_command

settings.configure(
    SECRET_KEY="smoke-test-only",
    USE_TZ=True,
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    INSTALLED_APPS=[
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.sessions",
        "django.contrib.messages",
        "django.contrib.staticfiles",
        "wagtail.users",
        "wagtail.images",
        "wagtail.documents",
        "wagtail.admin",
        "wagtail",
        "modelcluster",
        "taggit",
        "notion_sync",
        "wagtail_notion_sync",
    ],
    NOTION_SYNC={"TARGETS": {"default": {"TOKEN": "-".join(["smoke", "token"])}}},
    STATIC_URL="/static/",
)
django.setup()

import wagtail_notion_sync  # noqa: E402

location = Path(wagtail_notion_sync.__file__).resolve()
assert "site-packages" in location.parts, f"imported from the source tree: {location}"
assert (location.parent / "py.typed").exists(), "py.typed missing from the wheel"

call_command("migrate", verbosity=0)
call_command("check", fail_level="ERROR")

print(f"wagtail-notion-sync {wagtail_notion_sync.__version__} OK", file=sys.stderr)
