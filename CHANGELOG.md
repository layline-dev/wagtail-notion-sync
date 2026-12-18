# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-18

### Changed

- Support Django Notion Sync 0.3.0 while retaining compatibility with 0.2.0.

## [0.1.0] - 2026-12-14

First release.

### Added

- `PageImporter`, `StatusPolicy`, `prop` readers and `register`: declare how a
  Notion database maps onto a Wagtail page model.
- Preview and apply runs with per-page actions (`CREATE`, `UPDATE`,
  `PUBLISH`, `NO-OP`, `SKIP`, `ERROR`, `ORPHANED`), reasons, warnings and
  dropped-content counts; an apply stops if anything changed since its preview.
- Draft safety: updates save revisions only; publishing needs a publishable
  status, a request and a user with publish rights, checked at apply time.
- Wagtail-edit detection by owned content; `overwrite_wagtail_edits` for users
  with `force_import`.
- `BodyMapper`, `DefaultBodyMapper` and `NotionBodyBlock` for page bodies;
  mappers render through `MapContext` (`flow`, `inline`, `features`, `image`,
  and drop and warning reporting).
- Image import with dedupe, safe downloads and expired-URL refresh.
- Notion page links as Wagtail page links.
- Optional Notion text colours as classed spans (`RICH_TEXT_COLORS`), with the
  `notion_color_css` template tag and editor CSS.
- Queued runs with leases, `wagtail_notion_sync_worker`, optional Celery
  dispatch, and `wagtail_notion_sync_import` for the command line.
- Wagtail admin for import configs, previews, applies and run history.
- `wagtail_notion_sync_check`, system checks `E001` to `E006` and `W001` to
  `W003`, and the `page_imported` signal.

[Unreleased]: https://github.com/layline-dev/wagtail-notion-sync/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/layline-dev/wagtail-notion-sync/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/layline-dev/wagtail-notion-sync/releases/tag/v0.1.0
