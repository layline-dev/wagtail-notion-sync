# wagtail-notion-sync

Import pages from a Notion database into Wagtail, as page revisions.

> **Status: in development.** Nothing is released yet. This README grows with
> the code; the sections below describe what exists today.

The importer is one-way, Notion to Wagtail. It previews every run before
writing, saves drafts unless publishing is asked for and allowed, and never
silently overwrites changes an editor made in Wagtail. It reads Notion through
[django-notion-sync](https://github.com/layline-dev/django-notion-sync).

## What it does not do

- It never writes to Notion.
- It never deletes, unpublishes or moves Wagtail pages.

## Compatibility

| | Supported |
|---|---|
| Python | 3.12, 3.13, 3.14 |
| Django | 5.2, 6.0, 6.1 |
| Wagtail | 7.4 LTS (7.4.3 or later) and newer |
| django-notion-sync | 0.2 |

## Install

```console
pip install wagtail-notion-sync
```

```python
INSTALLED_APPS = [
    # ...
    "notion_sync",
    "wagtail_notion_sync",
]
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

BSD 3-Clause. See [LICENSE](LICENSE).
