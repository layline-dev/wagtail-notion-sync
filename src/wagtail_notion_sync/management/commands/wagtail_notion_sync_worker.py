"""Run queued Notion imports."""

import argparse
import math
import time
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from wagtail_notion_sync import _runs


def _seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("must be zero or a positive number")
    return seconds


class Command(BaseCommand):
    help = "Run queued Notion import runs (previews and applies)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--once",
            action="store_true",
            help="Run every queued run, then exit (for cron or a timer).",
        )
        parser.add_argument(
            "--sleep",
            type=_seconds,
            default=5.0,
            help="Seconds to wait when the queue is empty (default 5).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        while True:
            run = _runs.work_once()
            if run is not None:
                self.stdout.write(f"Run {run.pk}: {run.status}")
                continue
            if options["once"]:
                return
            time.sleep(options["sleep"])
