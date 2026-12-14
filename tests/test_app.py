import pytest
from django.apps import apps
from django.core.checks import run_checks
from django.core.management import call_command

import wagtail_notion_sync


def test_the_app_is_installed():
    config = apps.get_app_config("wagtail_notion_sync")
    assert config.verbose_name == "Notion imports"


def test_the_version_is_a_string():
    assert isinstance(wagtail_notion_sync.__version__, str)


@pytest.mark.django_db
def test_system_checks_pass_for_the_test_project():
    # wagtailadmin.W001 means Wagtail itself was installed from source without
    # its built admin CSS (the CI job against Wagtail's main branch); it says
    # nothing about this package.
    messages = run_checks(include_deployment_checks=False)
    assert [m for m in messages if m.id != "wagtailadmin.W001"] == []


@pytest.mark.django_db
def test_migrations_match_the_models_on_this_wagtail():
    # One hand-written migration serves Wagtail 7.4 and 8.x; every matrix
    # combination runs this.
    call_command("makemigrations", "--check", "--dry-run", verbosity=0)
