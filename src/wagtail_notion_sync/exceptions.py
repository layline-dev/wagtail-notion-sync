"""Exceptions raised by wagtail-notion-sync.

All of them subclass `NotionImportError`. The name avoids `ImportError`, which
would shadow the Python builtin.
"""

__all__ = [
    "ConfigurationError",
    "ContentError",
    "NotionImportError",
    "SourceError",
]


class NotionImportError(Exception):
    """Base class for every error this package raises on purpose."""


class ConfigurationError(NotionImportError):
    """An importer, a config or a run request is not usable as given."""


class SourceError(NotionImportError):
    """Notion could not be read, or returned something unusable."""


class ContentError(NotionImportError):
    """A Notion page cannot be turned into the target page's content."""
