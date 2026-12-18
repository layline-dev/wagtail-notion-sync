"""A fake Notion API at the HTTP boundary, for the read calls the importer uses.

Every request is recorded, so "nothing was fetched" is an assertion. Pages and
blocks are built with the helpers below; IDs are random dashed UUIDs, as
Notion sends them.
"""

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import respx

BASE = "https://api.notion.com/v1"
SOURCE = "d" * 32
PEOPLE_SOURCE = "e" * 32
TOPICS_SOURCE = "f" * 32


def new_id() -> str:
    return str(uuid.uuid4())


def text(content: str, **annotations: Any) -> dict[str, Any]:
    href = annotations.pop("href", None)
    item = {
        "type": "text",
        "text": {"content": content, "link": {"url": href} if href else None},
        "plain_text": content,
        "href": href,
        "annotations": {
            "bold": False,
            "italic": False,
            "strikethrough": False,
            "underline": False,
            "code": False,
            "color": "default",
            **annotations,
        },
    }
    return item


def mention(page_id: str, title: str) -> dict[str, Any]:
    return {
        "type": "mention",
        "mention": {"type": "page", "page": {"id": page_id}},
        "plain_text": title,
        "href": f"https://www.notion.so/{page_id.replace('-', '')}",
        "annotations": text("")["annotations"],
    }


def rt(*items: Any) -> list[dict[str, Any]]:
    return [text(i) if isinstance(i, str) else i for i in items]


# --- Properties --------------------------------------------------------------


def title(value: str) -> dict[str, Any]:
    return {"id": "title", "type": "title", "title": rt(value) if value else []}


def rich(value: str) -> dict[str, Any]:
    return {
        "id": new_id()[:4],
        "type": "rich_text",
        "rich_text": rt(value) if value else [],
    }


def select(name: str | None) -> dict[str, Any]:
    return {
        "id": new_id()[:4],
        "type": "select",
        "select": {"name": name} if name else None,
    }


def status(name: str | None) -> dict[str, Any]:
    return {
        "id": new_id()[:4],
        "type": "status",
        "status": {"name": name} if name else None,
    }


def multi_select(*names: str) -> dict[str, Any]:
    return {
        "id": new_id()[:4],
        "type": "multi_select",
        "multi_select": [{"name": n} for n in names],
    }


def date(start: str | None) -> dict[str, Any]:
    return {
        "id": new_id()[:4],
        "type": "date",
        "date": {"start": start} if start else None,
    }


def checkbox(value: bool) -> dict[str, Any]:
    return {"id": new_id()[:4], "type": "checkbox", "checkbox": value}


def relation(*page_ids: str, has_more: bool = False) -> dict[str, Any]:
    return {
        "id": new_id()[:4],
        "type": "relation",
        "relation": [{"id": p} for p in page_ids],
        "has_more": has_more,
    }


def files(*urls: str, hosted: bool = True) -> dict[str, Any]:
    entries = []
    for url in urls:
        if hosted:
            entries.append({"name": "f", "type": "file", "file": {"url": url}})
        else:
            entries.append({"name": "f", "type": "external", "external": {"url": url}})
    return {"id": new_id()[:4], "type": "files", "files": entries}


# --- Blocks ------------------------------------------------------------------


def block(
    kind: str, children: list[dict[str, Any]] | None = None, **data: Any
) -> dict[str, Any]:
    return {
        "object": "block",
        "id": new_id(),
        "type": kind,
        "has_children": bool(children),
        kind: data,
        "_children": children or [],
    }


def para(*items: Any, children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return block("paragraph", children, rich_text=rt(*items), color="default")


def heading(level: int, value: str, **data: Any) -> dict[str, Any]:
    return block(f"heading_{level}", None, rich_text=rt(value), color="default", **data)


def bullet(*items: Any, children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return block("bulleted_list_item", children, rich_text=rt(*items))


def numbered(
    *items: Any, children: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return block("numbered_list_item", children, rich_text=rt(*items))


def divider() -> dict[str, Any]:
    return block("divider")


def quote(*items: Any) -> dict[str, Any]:
    return block("quote", None, rich_text=rt(*items), color="default")


def image(url: str, *, hosted: bool = True, caption: str = "") -> dict[str, Any]:
    kind = "file" if hosted else "external"
    return block(
        "image",
        None,
        type=kind,
        **{kind: {"url": url}},
        caption=rt(caption) if caption else [],
    )


class FakeNotion:
    def __init__(self, router: respx.Router) -> None:
        self.router = router
        self.pages: dict[str, dict[str, Any]] = {}
        self.children: dict[str, list[dict[str, Any]]] = {}
        self.sources: dict[str, list[str]] = {}
        self.missing_sources: set[str] = set()
        # The most items one list response holds (Notion: 100).
        self.page_limit = 100
        self.property_items: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.failures: list[tuple[str, str, httpx.Response]] = []
        router.route(method="GET", url__regex=rf"{BASE}/pages/(?P<page>[^/]+)$").mock(
            side_effect=self._get_page
        )
        router.route(
            method="GET",
            url__regex=rf"{BASE}/pages/(?P<page>[^/]+)/properties/(?P<prop>[^/?]+)",
        ).mock(side_effect=self._get_property)
        router.route(
            method="GET", url__regex=rf"{BASE}/blocks/(?P<block>[^/]+)/children"
        ).mock(side_effect=self._children)
        router.route(
            method="POST", url__regex=rf"{BASE}/data_sources/(?P<ds>[^/]+)/query"
        ).mock(side_effect=self._query)

    # --- Building ------------------------------------------------------------

    def add_page(
        self,
        properties: dict[str, Any],
        blocks: list[dict[str, Any]] | None = None,
        *,
        source: str | None = SOURCE,
        page_id: str | None = None,
        edited: str = "2026-12-01T10:00:00.000Z",
    ) -> str:
        page_id = page_id or new_id()
        self.pages[page_id] = {
            "object": "page",
            "id": page_id,
            "url": f"https://www.notion.so/{page_id.replace('-', '')}",
            "last_edited_time": edited,
            "in_trash": False,
            "parent": {"type": "data_source_id", "data_source_id": source},
            "properties": properties,
        }
        self.set_blocks(page_id, blocks or [])
        if source:
            self.sources.setdefault(source, []).append(page_id)
        return page_id

    def set_blocks(self, parent_id: str, blocks: list[dict[str, Any]]) -> None:
        stored = []
        for item in blocks:
            children = item.pop("_children", [])
            item["has_children"] = bool(children) or item.get("has_children", False)
            stored.append(item)
            if children:
                self.set_blocks(item["id"], children)
        self.children[parent_id] = stored

    def edit(
        self,
        page_id: str,
        *,
        properties: dict[str, Any] | None = None,
        blocks: list[dict[str, Any]] | None = None,
        edited: str | None = None,
    ) -> None:
        page = self.pages[page_id]
        if properties:
            page["properties"] = {**page["properties"], **properties}
        if blocks is not None:
            self.set_blocks(page_id, blocks)
        page["last_edited_time"] = edited or datetime.now(UTC).isoformat()

    def fail_next(self, method: str, path_part: str, response: httpx.Response) -> None:
        self.failures.append((method, path_part, response))

    # --- Inspecting ----------------------------------------------------------

    def requests(self) -> list[httpx.Request]:
        return [call.request for call in self.router.calls]

    def count(self, method: str, path_part: str) -> int:
        return sum(
            1 for r in self.requests() if r.method == method and path_part in r.url.path
        )

    # --- Handlers ------------------------------------------------------------

    def _failure(self, request: httpx.Request) -> httpx.Response | None:
        for index, (method, path, response) in enumerate(self.failures):
            if request.method == method and path in request.url.path:
                del self.failures[index]
                return response
        return None

    @staticmethod
    def _key(value: str) -> str:
        return value.replace("-", "")

    def _find(self, store: dict[str, Any], key: str) -> Any:
        wanted = self._key(key)
        for stored, value in store.items():
            if self._key(stored) == wanted:
                return value
        return None

    def _get_page(self, request: httpx.Request, page: str) -> httpx.Response:
        failure = self._failure(request)
        if failure is not None:
            return failure
        found = self._find(self.pages, page)
        if found is None:
            return httpx.Response(
                404,
                json={
                    "object": "error",
                    "code": "object_not_found",
                    "message": "Not found.",
                },
            )
        return httpx.Response(200, json=found)

    def _get_property(
        self, request: httpx.Request, page: str, prop: str
    ) -> httpx.Response:
        items = None
        for (p, name), value in self.property_items.items():
            if self._key(p) == self._key(page) and name == prop:
                items = value
        if items is None:
            return httpx.Response(
                404,
                json={"object": "error", "code": "object_not_found", "message": "No."},
            )
        return self._list(request, items)

    def _list(self, request: httpx.Request, items: list[Any]) -> httpx.Response:
        """One page of a GET list, as Notion paginates it.

        Page size is the smaller of the request's ``page_size`` and
        ``self.page_limit``, so tests can force several pages.
        """
        size = min(int(request.url.params.get("page_size") or 100), self.page_limit)
        cursor = request.url.params.get("start_cursor")
        start = int(cursor.removeprefix("cur_")) if cursor else 0
        chunk = items[start : start + size]
        more = start + size < len(items)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "results": chunk,
                "has_more": more,
                "next_cursor": f"cur_{start + size}" if more else None,
            },
        )

    def _children(self, request: httpx.Request, block: str) -> httpx.Response:
        failure = self._failure(request)
        if failure is not None:
            return failure
        found = self._find(self.children, block)
        return self._list(request, found or [])

    def _query(self, request: httpx.Request, ds: str) -> httpx.Response:
        failure = self._failure(request)
        if failure is not None:
            return failure
        if ds.replace("-", "") in self.missing_sources:
            return httpx.Response(
                404,
                json={
                    "object": "error",
                    "code": "object_not_found",
                    "message": "No data source.",
                },
            )
        body = json.loads(request.content or b"{}")
        ids = self.sources.get(ds, [])
        size = min(body.get("page_size") or 100, self.page_limit)
        start = int(body.get("start_cursor") or 0)
        chunk = ids[start : start + size]
        more = start + size < len(ids)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "results": [self.pages[i] for i in chunk],
                "has_more": more,
                "next_cursor": str(start + size) if more else None,
            },
        )


def start() -> tuple[respx.MockRouter, FakeNotion]:
    router = respx.mock(assert_all_mocked=True, assert_all_called=False)
    return router, FakeNotion(router)


ID_RE = re.compile(r"[0-9a-f]{32}")
