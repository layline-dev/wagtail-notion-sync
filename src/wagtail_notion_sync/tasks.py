"""The Celery task used when DISPATCH is "celery"."""

from celery import shared_task

from wagtail_notion_sync import _runs
from wagtail_notion_sync.models import ImportRun


@shared_task(name="wagtail_notion_sync.run_import", ignore_result=True)
def run_import(run_id: int) -> None:
    """Claim and execute one queued run. A run another worker took is skipped."""
    token = _runs.claim(run_id)
    if token is None:
        return
    _runs.execute(ImportRun.objects.get(pk=run_id), token)
