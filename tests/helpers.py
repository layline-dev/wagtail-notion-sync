"""Shared helpers: build Notion pages, then plan and apply as a run would."""

from typing import Any

from notion_sync.api import reader

from tests import fake_notion as fn
from wagtail_notion_sync._apply import Applier, Outcome
from wagtail_notion_sync._importer import get_importer
from wagtail_notion_sync._plan import Plan, Planner, RunOptions


def post_props(
    name: str = "Hello world", status: str = "Ready", **extra: Any
) -> dict[str, Any]:
    props = {
        "Name": fn.title(name),
        "Slug": fn.rich(""),
        "Status": fn.select(status),
        "Excerpt": fn.rich("A short dek"),
        "Date": fn.date("2026-12-01"),
    }
    props.update(extra)
    return props


def body(*blocks: dict[str, Any]) -> list[dict[str, Any]]:
    return [fn.para("Notes before the body"), fn.divider(), *blocks]


def plan(key: str = "blog", source: str | None = fn.SOURCE, **options: Any) -> Plan:
    importer = get_importer(key)
    with reader("default") as session:
        return Planner(importer, session, RunOptions(**options)).plan(source)


def apply(
    key: str = "blog",
    downloader: Any = None,
    source: str | None = fn.SOURCE,
    **options: Any,
) -> tuple[Plan, list[Outcome]]:
    importer = get_importer(key)
    opts = RunOptions(**options)
    with reader("default") as session:
        result = Planner(importer, session, opts).plan(source)
        applier = Applier(importer, session, opts, None, fetch=downloader)
        outcomes = [applier.apply(item) for item in result.items]
    return result, outcomes


def actions(result: Plan) -> list[str]:
    return [str(item.action) for item in result.items]
