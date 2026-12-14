# wagtail-notion-sync

Import pages from a Notion database into Wagtail, as page revisions.

The importer is one-way, Notion to Wagtail. Every run can be previewed before
it writes. It saves drafts unless publishing is asked for and allowed, and it
never silently overwrites changes an editor made in Wagtail. It reads Notion
through [django-notion-sync](https://github.com/layline-dev/django-notion-sync).

- [What it does not do](#what-it-does-not-do)
- [Compatibility](#compatibility) and [Install](#install)
- [Settings](#settings)
- [Writing an importer](#writing-an-importer)
- [Page references](#page-references), [Body mappers](#body-mappers),
  [Images](#images), [Links](#links), [Text colours](#text-colours)
- [Status, publishing and permissions](#status-publishing-and-permissions)
- [Wagtail edits and overwrite](#wagtail-edits-and-overwrite)
- [Running imports](#running-imports) and the [Admin](#admin)
- [System checks](#system-checks) and [Commands](#commands)
- [Public API](#public-api), [Deprecation policy](#deprecation-policy),
  [Security](#security)

## What it does not do

- It never writes to Notion.
- It never deletes, unpublishes or moves Wagtail pages. A Notion page that
  disappears from its database is reported as `ORPHANED` in a full preview and
  nothing else happens.
- It imports one database into pages under one parent. Page trees, several
  locales and separate metadata databases are not supported yet.
- Copies, aliases and translations of an imported page are unmanaged: the
  importer never updates them. `wagtail_notion_sync_check` lists likely copies.

## Compatibility

| | Supported |
|---|---|
| Python | 3.12, 3.13, 3.14 |
| Django | 5.2, 6.0, 6.1 |
| Wagtail | 7.4 LTS (7.4.3 or later) and newer |
| django-notion-sync | 0.2 |
| Database | PostgreSQL, SQLite |

## Install

```console
pip install wagtail-notion-sync
# with Celery dispatch:
pip install "wagtail-notion-sync[celery]"
```

```python
INSTALLED_APPS = [
    # ...
    "notion_sync",
    "wagtail_notion_sync",
]

NOTION_SYNC = {
    "TARGETS": {
        "default": {"TOKEN": env("NOTION_TOKEN")},
    },
}
```

Then run `python manage.py migrate`. The Notion integration behind the token
needs read access to the database and to any pages its rows link to. It never
needs write access.

## Settings

All optional, in a `WAGTAIL_NOTION_SYNC` dict. Unknown keys and invalid values
are refused (check `wagtail_notion_sync.E001`).

| Key | Default | Meaning |
|---|---|---|
| `NOTION_TARGET` | `"default"` | The `NOTION_SYNC["TARGETS"]` entry used when a config names none |
| `DISPATCH` | `"command"` | `"command"`: queued runs wait for `wagtail_notion_sync_worker`. `"celery"`: they are also sent to a Celery task when the transaction commits |
| `RUN_LEASE_SECONDS` | `300` | How long a worker holds a run without renewing; renewed every third of it |
| `PREVIEW_VALID_SECONDS` | `3600` | How long a preview can still be applied |
| `MAX_PAGES_PER_RUN` | `200` | A larger source is refused with a message |
| `LOG_MAX_BYTES` | `200000` | Per-run log cap |
| `IMAGE_USER_AGENT` | `"wagtail-notion-sync/<version>"` | Sent with image downloads |
| `IMAGE_MAX_BYTES` | 20 MiB | Larger images are refused |
| `IMAGE_TIMEOUT_SECONDS` | `30` | Per download |
| `IMAGE_COLLECTION` | `None` | Collection name for new images (created if missing); `None` is the root |
| `RICH_TEXT_COLORS` | `{"MODE": "drop"}` | See [Text colours](#text-colours) |

## Writing an importer

Importers live in a `notion_importers.py` module in any installed app; they
are found automatically, like `notion_mappings.py` in django-notion-sync.

```python
# myapp/notion_importers.py
from wagtail_notion_sync import PageImporter, StatusPolicy, prop, register
from wagtail_notion_sync.body import DefaultBodyMapper

from myapp.models import ArticleIndexPage, ArticlePage, PersonPage


@register
class ArticleImporter(PageImporter):
    key = "articles"  # used by configs and the CLI
    label = "Articles"
    page_model = ArticlePage
    parent = PageImporter.single_parent(ArticleIndexPage)
    status = StatusPolicy(
        "Status",
        importable={"Ready", "Published"},
        publishable={"Published"},
    )
    body_start = "divider"  # the body starts after the first divider
    skip_sections = ("Review notes",)  # headings whose sections are left out
    skip_titles = ("Template",)  # rows never imported
    body_field = "body"
    body_mapper = DefaultBodyMapper
    import_images = True

    fields = {
        "title": prop.title("Name"),
        "slug": prop.slug("Slug", source="Name"),
        "intro": prop.text("Excerpt"),
        "date": prop.date("Date"),
        "author": prop.page("Author", model=PersonPage),
        "tags": prop.multi_select("Tags"),
        "hero_image": prop.image("Hero"),
        "featured": prop.checkbox("Featured"),
    }
```

`parent` is any callable returning the parent page; `single_parent(Model)`
uses the only page of that type. `status` may be `None` to import every row.
`body_start` may also be a heading's text; `None` takes the whole page.

### Property readers

| Reader | Notion property types | Page field |
|---|---|---|
| `prop.title(name)` | title, text | text; required by default |
| `prop.text(name)` | title, text, select, status, multi-select (joined), URL, email, phone, number, formula, unique ID | text, length-checked |
| `prop.rich_text(name)` | title, text | `RichTextField` (formatting kept) |
| `prop.slug(name, source=None)` | as `text`; falls back to the `source` property when blank | slug, slugified |
| `prop.date(name)` | date, date formula, created or edited time | `DateField` or `DateTimeField` (stored in UTC; a date without a time is midnight in the site's time zone) |
| `prop.checkbox(name)` | checkbox | `BooleanField` |
| `prop.number(name)` | number | integer, float or decimal field |
| `prop.multi_select(name)` | multi-select, or comma-separated text | tags or a `JSONField` list |
| `prop.page(name, model=...)` | relation, select, text | `ForeignKey` to a page |
| `prop.pages(name, model=...)` | relation, multi-select, comma-separated text | `ParentalManyToManyField` |
| `prop.image(name)` | files | `ForeignKey` to the image model |

Every reader but `checkbox` takes `required=`. A required property that is
missing or blank skips the page with a reason. A blank optional property is
left out of the write, so it never erases a value already on the page. An
image property that is present but empty clears the image.

A slug change on an existing page is skipped ("needs a Wagtail move and
redirect") unless the importer sets `allow_slug_change = True`. A new page
whose slug a sibling already has is skipped.

## Page references

`prop.page` and `prop.pages` find pages of `model` by `title` (default) or
`slug` (`match="slug"`), live or draft, optionally under `parent=` (a page or
a callable). For a Notion relation, a related page that was itself imported
is used directly; otherwise its title is matched. No match, or more than one,
skips the page and lists the candidates. The importer never picks the first of
several.

## Body mappers

The page body is read into a small intermediate representation, then a
`BodyMapper` turns it into StreamField data. The node classes, from
`wagtail_notion_sync.body`, are `Paragraph`, `Heading`, `List` (of
`ListItem`), `Quote`, `Callout`, `Code`, `Table`, `Image`, `Divider`, `Toggle`
and `Unsupported`. Synced blocks are read from their original, column layouts
are flattened, and child pages are not inlined.

`DefaultBodyMapper` writes to `NotionBodyBlock`, a ready-made `StreamBlock`
with `heading`, `paragraph`, `quote`, `callout`, `code`, `image`, `table` and
`divider` blocks:

```python
from wagtail.fields import StreamField
from wagtail_notion_sync.body import NotionBodyBlock


class ArticlePage(Page):
    body = StreamField(NotionBodyBlock(), blank=True)
```

For your own blocks, subclass `BodyMapper` (or `DefaultBodyMapper`, whose
`map_block` handles one node) and return a list of `{"type", "value"}` dicts:

```python
from wagtail_notion_sync.body import BodyMapper, Heading, Paragraph


class ArticleBodyMapper(BodyMapper):
    def map(self, nodes, ctx):
        out = []
        for node in nodes:
            if isinstance(node, Heading):
                out.append({"type": "heading", "value": node.text.plain})
            elif isinstance(node, Paragraph):
                features = ctx.features("text")
                out.append({"type": "text", "value": ctx.flow([node], features)})
            else:
                ctx.drop_node(node)  # counted in the preview
        return out
```

`ctx.flow(nodes, features)` renders nodes as rich-text HTML for a field with
those features; formatting the field does not allow is dropped and counted.
`ctx.features("text")` gives the features of a rich-text block in the body
field (a path such as `ctx.features("quote", "text")` reaches nested blocks).
`ctx.image(node)` gives the value for an `ImageChooserBlock` (an `ImageRef`,
or `None` when images are off); it becomes a Wagtail image when the run is
applied. Everything a mapper drops shows in the preview.

## Images

Images in the body and in image properties are downloaded into the Wagtail
image library when a run is applied, never during a preview. Each Notion file
is imported once: Notion-hosted files are keyed by their path (their signed
URLs change hourly), external images by URL, and identical files share one
Wagtail image. A signed URL that has expired is fetched once more with a fresh
URL from Notion.

Downloads only go to public addresses (also after redirects), ignore proxy
environment variables, and are limited by content type, size and time. Set
`import_images = False` on an importer, or `"import_images": false` in a
config's options, to skip images; they are then dropped and counted.

## Links

A link or mention pointing at a Notion page that has been imported becomes a
Wagtail page link, so its URL follows the page. A link to a Notion page that
has not been imported becomes plain text with a warning. No `notion.so` or
`notion.site` URL is written into a page.

## Text colours

Notion text can carry a colour (`gray`, `brown`, `orange`, `yellow`, `green`,
`blue`, `purple`, `pink`, `red`) or the same as a background (`red_background`
and so on). By default colours are dropped and counted.

```python
WAGTAIL_NOTION_SYNC = {
    "RICH_TEXT_COLORS": {
        "MODE": "class",  # or "drop" (default)
        "CLASS_PREFIX": "notion-",  # default
        "COLORS": {  # optional; only used to generate CSS
            "red": "#d44c47",
            "red_background": "#fdebec",
        },
    },
}
```

In `"class"` mode coloured text is written as `<span class="notion-red">` or
`<span class="notion-red-background">`, only in fields that enable the matching
rich-text feature. The package registers one feature per colour; add them to
the fields that should keep colours:

```python
from wagtail_notion_sync.body import color_features

body = RichTextField(features=["bold", "italic", "link", *color_features()])
```

Elsewhere the colour is dropped and counted, so content never holds spans the
editor would strip. The classes go into the content and the hex values go into
CSS. With `COLORS` set, `{% load wagtail_notion_sync %}{% notion_color_css %}`
renders a `<style>` block for your templates, and the same CSS is added to the
Wagtail editor. Sites with a strict Content Security Policy leave `COLORS`
empty and style the class names in their own stylesheet. Check `W003` warns
when `"class"` mode is on but no imported field enables a colour.

## Status, publishing and permissions

- `StatusPolicy(property, importable=..., publishable=...)`: rows whose status
  is not importable are skipped. A row is published only if its status is
  publishable, publishing was requested for the run, and the run's user may
  publish that page. Otherwise the revision is saved as a draft and the
  preview says why.
- Publish rights are checked again right before publishing, so a user who
  loses them after queueing a run gets drafts.
- An update is not published when the page has unpublished Wagtail changes in
  fields the importer does not own; publishing those is the editor's call.
- `wagtail_notion_sync.run_import` lets a user preview and apply imports in
  the admin.
- `wagtail_notion_sync.force_import` also allows importing statuses outside
  the policy (always as drafts) and overwriting Wagtail edits.
- Updates never save the page row: they save a new revision built on the
  latest one. A draft update never changes what visitors see.

## Wagtail edits and overwrite

Before updating a page, the importer compares the content of the fields it
owns in the page's latest revision with what it last wrote. If an editor saves
the page between the preview (or plan) and the moment the importer writes, the
page is left alone and the run reports it; preview again. A plain editor
Publish or Save that changed nothing it owns does not count as an edit, and
neither do changes to fields it does not own (for example the Promote tab),
which are carried forward.

| Notion changed? | Owned content edited in Wagtail? | Result |
|---|---|---|
| no | no | `NO-OP` (or `PUBLISH`) |
| no | yes | `NO-OP`, noted |
| yes | no | `UPDATE` |
| yes | yes | `SKIP: edited in Wagtail since the last import`, unless the run sets **overwrite Wagtail edits**; the preview then lists the fields it will replace |

A page linked to Notion without an import baseline (for example after moving
from another importer) is adopted without a new revision if it already matches
Notion, and skipped otherwise.

## Running imports

Runs are queued and executed by a worker, outside web requests:

```console
python manage.py wagtail_notion_sync_worker           # loop
python manage.py wagtail_notion_sync_worker --once    # for cron or a timer
```

With `DISPATCH = "celery"`, queued runs are also sent to the
`wagtail_notion_sync.tasks.run_import` task. A worker holds a run through a
lease; a run whose worker stopped is marked `interrupted` by the next worker
and can be retried as a new run from the admin. Only one run per config runs
at a time.

From the command line (runs inline, and is recorded like any other run):

```console
python manage.py wagtail_notion_sync_import articles --all --config Articles --dry-run
python manage.py wagtail_notion_sync_import articles --page-id https://www.notion.so/...
python manage.py wagtail_notion_sync_import articles --all --config Articles --publish --user alice
```

| Option | |
|---|---|
| `--all` or `--page-id ID` | Every page in the config's database, or given pages (IDs or URLs; repeatable) |
| `--config NAME` | The import config to use |
| `--dry-run` | Preview only |
| `--publish` | Publish where allowed; needs `--user` with publish rights |
| `--user NAME` | Run as this user |
| `--allow-status S`, `--force` | Import that status, or any status, as drafts; need a `--user` with `force_import` |
| `--overwrite-wagtail-edits` | Needs a `--user` with `force_import` |
| `--rerender` | Write a new revision even when Notion is unchanged |

## Admin

Under **Settings**:

- **Notion imports**: import configs (name, importer, Notion target, database
  ID or URL, image option, publish default, enabled).
- **Notion import runs**: queue a preview for a config, see each page's
  planned action with reasons, warnings, dropped content and Wagtail edits,
  then **Apply this preview**. Only the user who ran the preview can apply it,
  within `PREVIEW_VALID_SECONDS` and before the config changes. If Notion or
  a page changed since the preview, the apply stops before writing anything
  and asks for a new preview. History lists every run, newest first, 50 per
  page.

Force and overwrite options are only shown to users with `force_import`.

## System checks

| ID | Problem |
|---|---|
| `wagtail_notion_sync.E001` | `WAGTAIL_NOTION_SYNC` is invalid |
| `wagtail_notion_sync.E002` | An importer is invalid (missing key or parent, a mapped field that does not exist or has the wrong type, a bad body field or mapper, a bad status policy) |
| `wagtail_notion_sync.E003` | `NOTION_TARGET`, or a config's target, is not in `NOTION_SYNC["TARGETS"]` |
| `wagtail_notion_sync.E004` | `DISPATCH` is `"celery"` but Celery is not installed |
| `wagtail_notion_sync.E005` | A Wagtail page model has a django-notion-sync mapping that writes Notion edits to it (that would bypass revisions) |
| `wagtail_notion_sync.E006` | `notion_sync` is not in `INSTALLED_APPS` |
| `wagtail_notion_sync.W001` | A config uses an importer that is not registered |
| `wagtail_notion_sync.W002` | (`--deploy`) Runs have waited longer than `RUN_LEASE_SECONDS`; is a worker running? |
| `wagtail_notion_sync.W003` | Colour `"class"` mode is on, but no imported field enables a colour |

## Commands

| Command | |
|---|---|
| `wagtail_notion_sync_import` | Preview or import from the command line (above) |
| `wagtail_notion_sync_worker [--once] [--sleep S]` | Execute queued runs |
| `wagtail_notion_sync_check [--config NAME]` | For each enabled config: the database can be read, every mapped property exists with a usable type, and pages that look like unmanaged copies. Calls Notion; writes nothing |

## Public API

| Import | Names |
|---|---|
| `wagtail_notion_sync` | `PageImporter`, `Importer` (protocol), `StatusPolicy`, `prop`, `register`, `Action`, `__version__` |
| `wagtail_notion_sync.body` | `BodyMapper` (`map(nodes, ctx)`), `DefaultBodyMapper` (also `map_block(node, ctx)`), `NotionBodyBlock`, `MapContext` (its methods `flow`, `inline`, `features`, `image`, `drop`, `drop_node`, `warn`), `ImageRef` (an opaque value), `RichText`, `color_features`, and the node classes |
| `wagtail_notion_sync.models` | `ImportConfig`, `ImportRun`, `ImportRunItem`, `ImportedPage`, `ImportedImage` |
| `wagtail_notion_sync.signals` | `page_imported`, sent after commit with `page`, `revision` (`None` for a publish of an existing revision), `action` and `run` |
| `wagtail_notion_sync.exceptions` | `NotionImportError`, and its subclasses `ConfigurationError`, `SourceError`, `ContentError` |

Settings keys, command options, check IDs and permission names are public too.
Modules whose names start with `_` are internal and may change in any release,
and so are attributes of `MapContext` and `ImageRef` not listed above.

`ImportedPage` links a Wagtail page to its Notion page ID (one each, unique)
and records what was last imported. Deleting the page deletes the link, and
the next preview shows `CREATE`. `ImportedImage` links a Notion file to a
Wagtail image; deleting the image deletes the link, and the file is downloaded
again when next used.

## Deprecation policy

Before 1.0, a minor release may change the public API. Where the old behaviour
can be kept, it stays for one more minor release with a `DeprecationWarning`.
Every change is listed in the [changelog](CHANGELOG.md).

## Security

Report vulnerabilities privately; see [SECURITY.md](SECURITY.md). The Notion
token is read by django-notion-sync; this package never stores, logs or shows
it. Run logs hold Notion page IDs and error messages, not signed file URLs.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

BSD 3-Clause. See [LICENSE](LICENSE).
