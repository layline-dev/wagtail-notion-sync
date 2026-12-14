"""Drive Wagtail's real page edit view, as an editor would.

`edit_form_data` builds the POST data the edit form would send for a page
object, field by field, with rich text converted through Draftail's own
form-data helper. Tests then change a value and POST it to the real view.
"""

from typing import Any

from django.urls import reverse
from modelcluster.fields import ParentalManyToManyField
from taggit.managers import TaggableManager
from wagtail import blocks
from wagtail.fields import RichTextField, StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.models import Page
from wagtail.rich_text import RichText
from wagtail.test.utils.form_data import rich_text

PAGE_FIELDS = ("title", "slug", "seo_title", "search_description")


def block_data(block: Any, value: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(block, blocks.StreamBlock):
        children = list(value or [])
        out[f"{prefix}-count"] = len(children)
        for i, child in enumerate(children):
            out[f"{prefix}-{i}-type"] = child.block_type
            out[f"{prefix}-{i}-deleted"] = ""
            out[f"{prefix}-{i}-order"] = i
            out[f"{prefix}-{i}-id"] = child.id or ""
            block_data(child.block, child.value, f"{prefix}-{i}-value", out)
    elif isinstance(block, blocks.StructBlock):
        for name, child in block.child_blocks.items():
            block_data(child, value.get(name), f"{prefix}-{name}", out)
    elif isinstance(block, blocks.ListBlock):
        items = (
            list(value.bound_blocks)
            if hasattr(value, "bound_blocks")
            else [None for _ in value]
        )
        raw = list(value)
        out[f"{prefix}-count"] = len(raw)
        for i, item_value in enumerate(raw):
            item_id = items[i].id if items and items[i] is not None else ""
            out[f"{prefix}-{i}-deleted"] = ""
            out[f"{prefix}-{i}-order"] = i
            out[f"{prefix}-{i}-id"] = item_id or ""
            block_data(block.child_block, item_value, f"{prefix}-{i}-value", out)
    elif isinstance(block, blocks.RichTextBlock):
        source = value.source if isinstance(value, RichText) else (value or "")
        out[prefix] = rich_text(source, features=block.features)
    elif isinstance(block, ImageChooserBlock):
        out[prefix] = value.pk if value is not None else ""
    elif isinstance(block, blocks.BooleanBlock):
        if value:
            out[prefix] = "on"
    elif isinstance(block, blocks.StaticBlock):
        return
    else:
        out[prefix] = "" if value is None else str(value)


def edit_form_data(page: Page) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in PAGE_FIELDS:
        out[name] = getattr(page, name) or ""
    for field in page._meta.get_fields():
        name = field.name
        if name in PAGE_FIELDS or getattr(field, "model", None) is Page:
            continue
        if not getattr(field, "concrete", False) and not isinstance(
            field, TaggableManager | ParentalManyToManyField
        ):
            continue
        if field.auto_created or name.endswith("_ptr"):
            continue
        if isinstance(field, StreamField):
            block_data(field.stream_block, getattr(page, name), name, out)
        elif isinstance(field, RichTextField):
            out[name] = rich_text(getattr(page, name) or "", features=field.features)
        elif isinstance(field, TaggableManager):
            out[name] = ", ".join(sorted(t.name for t in getattr(page, name).all()))
        elif isinstance(field, ParentalManyToManyField):
            out[name] = [obj.pk for obj in getattr(page, name).all()]
        elif field.is_relation:
            value = getattr(page, field.attname)
            out[name] = value if value is not None else ""
        else:
            value = getattr(page, name)
            if isinstance(value, bool):
                if value:
                    out[name] = "on"
            elif value is not None:
                out[name] = value.isoformat() if hasattr(value, "isoformat") else value
    return out


def post_edit(client: Any, page: Page, data: dict[str, Any], *, publish: bool) -> Any:
    if publish:
        data = {**data, "action-publish": "action-publish"}
    response = client.post(reverse("wagtailadmin_pages:edit", args=[page.pk]), data)
    assert response.status_code == 302, _errors(response)
    return response


def post_revert(
    client: Any, page: Page, revision_id: int, data: dict[str, Any], *, publish: bool
) -> Any:
    if publish:
        data = {**data, "action-publish": "action-publish"}
    url = reverse("wagtailadmin_pages:revisions_revert", args=[page.pk, revision_id])
    response = client.post(url, data)
    assert response.status_code == 302, _errors(response)
    return response


def _errors(response: Any) -> str:
    context = getattr(response, "context", None) or {}
    form = context.get("form") if hasattr(context, "get") else None
    if form is not None:
        return f"form errors: {form.errors.as_json()}"
    return f"status {response.status_code}"
