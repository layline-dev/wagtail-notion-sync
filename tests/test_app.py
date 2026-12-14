import pytest
from django.apps import apps
from django.core.checks import run_checks

import wagtail_notion_sync


def test_the_app_is_installed():
    config = apps.get_app_config("wagtail_notion_sync")
    assert config.verbose_name == "Notion imports"


def test_the_version_is_a_string():
    assert isinstance(wagtail_notion_sync.__version__, str)


@pytest.mark.django_db
def test_system_checks_pass_for_the_test_project():
    assert run_checks(include_deployment_checks=False) == []
