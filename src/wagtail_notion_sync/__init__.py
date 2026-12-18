"""Import Notion pages into Wagtail as page revisions.

The names below are the public API; see "Public API" in the README.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "0.1.1"

__all__ = [
    "Action",
    "Importer",
    "PageImporter",
    "StatusPolicy",
    "__version__",
    "prop",
    "register",
]

if TYPE_CHECKING:
    from wagtail_notion_sync._importer import (
        Action,
        Importer,
        PageImporter,
        StatusPolicy,
        register,
    )
    from wagtail_notion_sync._props import prop

_LAZY = {
    "Action": "wagtail_notion_sync._importer",
    "Importer": "wagtail_notion_sync._importer",
    "PageImporter": "wagtail_notion_sync._importer",
    "StatusPolicy": "wagtail_notion_sync._importer",
    "register": "wagtail_notion_sync._importer",
    "prop": "wagtail_notion_sync._props",
}


def __getattr__(name: str) -> Any:
    # Imported on first use: these need Django's app registry, which is not
    # ready while INSTALLED_APPS is being loaded.
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module), name)
