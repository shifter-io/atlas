# The docs pages' appended paragraphs, one file each

Some sections of the docs pages get a new `<p><strong>…(TASK-ID, …)</strong>…</p>` paragraph
from many tasks, so tasks of the same day conflicted there. In those sections each paragraph is
its own file here, and no two pull requests edit the same file (SHARED-LISTS-3).
`scripts/doc_paragraphs.py` puts them into the page.

| Folder | Page and place |
|---|---|
| `index-latency/` | `docs/index.html`, "Time-weighted metrics and latency under load": the rules after the census wave, before "Why a fixed basket of 38 countries" |
| `index-browser-scores/` | `docs/index.html`, "Browser targets": the score rules after the `browser_overall` paragraph, before `traffic.by_test` |
| `index-network-overlap/` | `docs/index.html`, "Network scores, ranks and overlap": the overlap rules after the `overlap` paragraph, before the one on `exclusiveIps` |
| `index-storage/` | `docs/index.html`, "6. PostgreSQL persistence": after the table of tables, before "Schema v5" |
| `index-ci/` | `docs/index.html`, "7. Validate in CI": how a change reaches `main` and the CI after the merge, after the commands, before "Tests outside CI" |

## Adding a paragraph

1. Add one file in the section's folder, named `<issue number>-<short name>.html`, for example
   `1490-outage-grace-1.html`. It goes after every paragraph already there.
2. Write the paragraph as before, on one line: `<p>` to `</p>`, one newline at the end.
3. A paragraph that belongs between two others takes a number between theirs (`0045-….html`
   between `0040-…` and `0050-…`); the same number goes by file name.

Never edit the lines between `<!-- docs/paragraphs/<folder>/: … -->` and
`<!-- end of docs/paragraphs/<folder>/ -->` in the page: two pull requests that each add a line
there conflict. To change a paragraph, edit its file and run `--write` in the same pull request
(`--check` fails while the page holds the old text).

## The order

A lower number comes first. `0010` to `0110` are the paragraphs moved here on 2026-12-01, in
their old order, ten apart so a paragraph can go between them; every task since uses its issue
number, which is higher, so it comes last.

## The page

- `python3 scripts/doc_paragraphs.py --write` writes every folder's files, in order, between its
  two lines. It runs in a pull request of its own, before each production deploy
  (`docs/release-checklist.md`), or whenever a page should show its newest paragraphs.
- `python3 scripts/doc_paragraphs.py --check` (CI, `tier1`) fails when a generated part holds a
  line that is not one of its folder's files in their order: a paragraph added, edited or moved
  there by hand, or one whose file was edited since. It prints how many newer paragraphs wait for
  `--write`.

Sections left on the page: the edits of `docs/campaign.html`, `docs/browser.html` and the rest
of `docs/index.html` change existing paragraphs and table rows in place (one file per paragraph
would not stop two tasks editing the same one), or keep hand-ordered prose with anchors that
scripts and other pages link to (`#unit-drift`, `#chrome-update`, `#network-scores`).
