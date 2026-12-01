# The API changelog, one file per line

`api/CHANGES.md` lists every served field added, changed or removed, by contract date. Many
pull requests add lines to it, so each line is its own file here, and no two pull requests edit
the same file (SHARED-LISTS-1). `scripts/api_changes.py` puts them together.

## Adding a line

A task that adds, changes or removes a served field (`AGENTS.md`, "Changing an API field"):

1. Add one file per line in `api/changes/<contract date>/`: the date of the contract the change
   ships under (`build.Contract`; a breaking change moves it to its own date, so a new folder).
2. Name it `<issue number>-<short name>.md`, for example `1480-added-peers.md`; two lines of
   one task: `1480-added-peers.md`, `1480-removed-peer-count.md`.
3. Write the line as before: one `- ` list item (`added`, `changed` or `removed`, its endpoint,
   for a change the old and the new form), its next lines indented by two spaces, one newline at
   the end.

Never edit `api/CHANGES.md` in a task: a pull request that regenerates it conflicts with every
other one that does. To fix a line, edit its file and run `--write` in the same pull request
(`--check` fails while `api/CHANGES.md` holds the old text).

## The order

Dates come newest first. Within a date a higher number comes first, so a newer task's line comes
before an older one's; the same number, by file name. The numbers `0001` to `0075` are the lines
moved here from `api/CHANGES.md` on 2026-12-01, in their old order (`0001` the oldest of its
date), and `1472-changed-api-peers-1.md`, the line of the task that merged just before; every
task since uses its issue number, which is higher.

## The combined file

- `python3 scripts/api_changes.py` prints the whole changelog, every file here included.
- `python3 scripts/api_changes.py --write` writes it to `api/CHANGES.md`. It runs in a pull
  request of its own, before each production deploy (`docs/release-checklist.md`), so the
  published file catches up with the lines added since.
- `python3 scripts/api_changes.py --check` (CI, `tier1`) fails when `api/CHANGES.md` is not what
  `--write` writes from some of these files in their order: a line added, edited or moved there
  by hand, or a line whose file was edited since. It prints how many newer lines wait for
  `--write`.

`header.md` is the text above the first date.
