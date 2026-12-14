"""Signals sent by wagtail-notion-sync."""

from django.dispatch import Signal

__all__ = ["page_imported"]

# Sent after the transaction that created a revision (or published) commits.
# Arguments: page, revision (None for a publish of an existing revision),
# action (an Action), run (the ImportRun, or None).
page_imported = Signal()
