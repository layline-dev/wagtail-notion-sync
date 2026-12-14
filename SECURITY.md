# Security policy

## Supported versions

Until 1.0, only the latest release gets security fixes.

## Reporting a vulnerability

Please don't open a public issue. Report it privately through GitHub instead:
go to the repository's **Security** tab and choose **Report a vulnerability**
([direct link](https://github.com/layline-dev/wagtail-notion-sync/security/advisories/new)).

Include what you found, how to reproduce it, and the versions of the package,
Wagtail, Django and Python you used. You should get a reply within a week.
Once a fix is released, the advisory is published, with credit to you unless
you'd rather not be named.

## Scope

These are the parts most likely to matter:

- **Content from Notion.** Imported text is escaped; only the HTML the
  package itself builds reaches a rich-text field. Report anything that gets
  markup or script from Notion into a page.
- **Image downloads.** Downloads go only to public addresses, re-check every
  redirect, ignore proxy settings and are capped in size and time. Report a
  way to make the server fetch an internal address.
- **Publishing and overwrites.** Publishing needs a named user with publish
  rights, and overwriting Wagtail edits needs the package's force permission;
  both are re-checked when a queued run executes. Report any path around them.
- **Secrets.** The Notion token should never reach a model, a log line, an
  exception message or the admin.
