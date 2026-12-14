"""Property readers, one at a time, against a stub context."""

from decimal import Decimal
from typing import Any

import pytest
from django.db import models

from tests import fake_notion as fn
from tests.testapp.models import BlogPost, PersonPage
from wagtail_notion_sync import prop
from wagtail_notion_sync._notion import SourcePage
from wagtail_notion_sync._props import MISSING, Skip, as_text


class Ctx:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.lookups: list[tuple[Any, ...]] = []

    def render(self, text, features):
        return "".join(item.get("plain_text", "") for item in text.items)

    def warn(self, message):
        self.warnings.append(message)

    def find_pages(self, model, values, notion_ids, match, parent):
        self.lookups.append((model, values, notion_ids, match, parent))
        return [len(values) + len(notion_ids)] * max(1, len(values) + len(notion_ids))

    def image(self, source_key, url, hosted):
        return ("image", source_key, hosted)


def read(reader, value, field=None, **others):
    page = SourcePage(
        id="p",
        last_edited_time=None,
        properties={reader.property: value, **others},
        blocks=[],
    )
    ctx = Ctx()
    return reader.read(page, ctx, field), ctx


def field(name):
    return BlogPost._meta.get_field(name)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (fn.title("T"), "T"),
        (fn.select("S"), "S"),
        (fn.status("Done"), "Done"),
        (fn.multi_select("a", "b"), "a, b"),
        ({"type": "url", "url": "https://e.com"}, "https://e.com"),
        ({"type": "email", "email": None}, ""),
        ({"type": "number", "number": 3}, "3"),
        ({"type": "number", "number": None}, ""),
        ({"type": "formula", "formula": {"type": "string", "string": "f"}}, "f"),
        ({"type": "formula", "formula": {"type": "number", "number": None}}, ""),
        ({"type": "unique_id", "unique_id": {"prefix": "POST", "number": 7}}, "POST-7"),
        ({"type": "unique_id", "unique_id": {"prefix": None, "number": 7}}, "7"),
        ({"type": "unique_id", "unique_id": {"number": None}}, ""),
        ({"type": "people", "people": []}, ""),
        ({}, ""),
    ],
)
def test_as_text(value, expected):
    assert as_text(value) == expected


def test_missing_property():
    page = SourcePage(id="p", last_edited_time=None, properties={}, blocks=[])
    ctx = Ctx()
    assert prop.text("Dek").read(page, ctx, None) is MISSING
    assert ctx.warnings == ['Property "Dek" is not in Notion.']
    with pytest.raises(Skip, match="is missing"):
        prop.title("Name").read(page, ctx, None)
    assert repr(MISSING) == "MISSING" and not MISSING


def test_text_length_limit():
    with pytest.raises(Skip, match="the field allows"):
        read(prop.text("T"), fn.rich("x" * 300), models.CharField(max_length=10))
    assert (
        read(prop.text("T"), fn.rich("  ok "), models.CharField(max_length=10))[0]
        == "ok"
    )


def test_rich_text_prop():
    assert read(prop.rich_text("S"), fn.rich("hi"))[0] == "<p>hi</p>"
    assert read(prop.rich_text("S"), fn.rich(""))[0] is MISSING
    assert read(prop.rich_text("S"), fn.select("plain"))[0] == "plain"


def test_slug():
    reader = prop.slug("Slug", source="Name")
    assert (
        read(reader, fn.rich(""), field("slug"), Name=fn.title("Héllo World"))[0]
        == "héllo-world"
    )
    assert read(reader, fn.rich("Given"), field("slug"))[0] == "given"
    assert read(prop.slug("Slug"), fn.rich(""))[0] is MISSING
    with pytest.raises(Skip, match="is empty"):
        read(prop.slug("Slug", required=True), fn.rich(""))
    with pytest.raises(Skip, match="valid slug"):
        read(prop.slug("Slug"), fn.rich("!!!"))
    assert (
        read(
            prop.slug("Slug"), fn.rich("a-" + "b" * 300), models.SlugField(max_length=5)
        )[0]
        == "a-bbb"
    )


def test_dates():
    reader = prop.date("D")
    assert (
        read(reader, fn.date("2026-12-01"), field("published_date"))[0] == "2026-12-01"
    )
    assert (
        read(reader, fn.date("2026-12-01T10:30:00+00:00"), models.DateTimeField())[0]
        == "2026-12-01T10:30:00+00:00"
    )
    formula = {
        "type": "formula",
        "formula": {"type": "date", "date": {"start": "2026-01-02"}},
    }
    assert read(reader, formula, models.DateField())[0] == "2026-01-02"
    created = {"type": "created_time", "created_time": "2026-03-04T05:06:07.000Z"}
    assert read(reader, created, models.DateField())[0] == "2026-03-04"
    assert read(reader, fn.date(None))[0] is MISSING
    with pytest.raises(Skip, match="unreadable date"):
        read(reader, {"type": "date", "date": {"start": "soon"}}, models.DateField())


def test_numbers():
    reader = prop.number("N")
    assert (
        read(reader, {"type": "number", "number": 4.0}, models.IntegerField())[0] == 4
    )
    assert (
        read(reader, {"type": "number", "number": 4.5}, models.FloatField())[0] == 4.5
    )
    assert read(reader, {"type": "number", "number": None})[0] is MISSING
    with pytest.raises(Skip, match="whole number"):
        read(reader, {"type": "number", "number": 4.5}, models.IntegerField())
    assert reader.check(models.DecimalField()) is None
    assert "needs a field of type" in reader.check(models.CharField())
    assert Decimal(
        str(read(reader, {"type": "number", "number": 1.25}, models.DecimalField())[0])
    ) == Decimal("1.25")


def test_checkbox_and_multi_select():
    assert read(prop.checkbox("C"), fn.checkbox(True))[0] is True
    reader = prop.multi_select("Tags")
    assert read(reader, fn.multi_select("b", "a", "a"))[0] == ["a", "b"]
    assert read(reader, fn.rich("x, y ,"))[0] == ["x", "y"]
    assert read(reader, fn.multi_select())[0] is MISSING
    assert reader.check(field("tags")) is None
    assert reader.check(models.JSONField()) is None
    assert "needs tags" in reader.check(models.CharField())


def test_page_references():
    one = prop.page("Author", model=PersonPage)
    many = prop.pages("Topics", model=PersonPage, match="slug", parent=lambda: "root")
    assert read(one, fn.select("Ada"))[0] == 1
    assert read(one, fn.select(None))[0] is MISSING
    with pytest.raises(Skip, match="more than one page"):
        read(
            one,
            fn.rich("A, B")
            | {"type": "multi_select", "multi_select": [{"name": "A"}, {"name": "B"}]},
        )
    value, ctx = read(many, fn.rich("a, b"))
    assert value == [2, 2]
    assert ctx.lookups == [(PersonPage, ["a", "b"], [], "slug", "root")]
    value, ctx = read(prop.pages("T", model=PersonPage), fn.select("solo"))
    assert ctx.lookups[0][1] == ["solo"]
    assert read(one, fn.relation("r1"))[0] == 1
    assert one.check(field("author")) is None
    assert "needs a ForeignKey" in one.check(models.CharField())
    assert many.check(field("topics")) is None
    assert "ParentalManyToManyField" in many.check(models.CharField())
    bad = prop.page("A", model=PersonPage, match="id")
    assert "match must be" in bad.check(field("author"))


def test_images():
    reader = prop.image("Hero")
    value, _ = read(reader, fn.files("https://files.example.com/a.png?sig=1"))
    assert value == ("image", "https://files.example.com/a.png", True)
    assert read(reader, fn.files())[0] is None
    assert read(reader, fn.rich("not files"))[0] is None
    value, ctx = read(reader, {"type": "files", "files": [{"type": "file_upload"}]})
    assert value is MISSING and "did not give a URL" in ctx.warnings[0]
