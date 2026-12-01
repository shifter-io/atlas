# api/FIELDS.md, one file per section

`api/FIELDS.md` maps every served field to its source. Many pull requests edit it, so each
section is its own file here, and two pull requests that edit different sections never edit the
same file (SHARED-LISTS-2). `scripts/api_fields.py` puts them together.

## Editing a section

- A section is a heading line of any level (`#` to `######`) with its text up to the next
  heading: one file here, `<name>.md`, starting with its heading line and ending in a newline,
  with no other heading in it (a `#` inside a code fence does not count).
- To change a section, edit its file. `order.txt` lists the files in their order, so the
  heading's file is easy to find there.
- To add a section, add its file (`<name>.md`: lowercase letters, digits and `-`) and its line
  in `order.txt` where it goes. To split a section, its new heading starts a new file. To
  remove one, delete its file and its line.

Never edit `api/FIELDS.md` in a task: a pull request that regenerates it conflicts with every
other one that does. Links and references such as `FIELDS.md, "Browser targets"` keep
pointing at `api/FIELDS.md`, which keeps every heading as its file has it.

## The combined file

- `python3 scripts/api_fields.py` prints `api/FIELDS.md` as the files give it now, every edit
  since the last `--write` included.
- `python3 scripts/api_fields.py --write` writes `api/FIELDS.md` and records the SHA-256 of each
  section in `written.txt`. It runs in a pull request of its own, before each production deploy
  (`docs/release-checklist.md`), so the published file catches up with the sections edited
  since.
- `python3 scripts/api_fields.py --check` (CI, `tier1`) fails when `api/FIELDS.md` is not what
  the last `--write` wrote (`written.txt`), that is, after a hand edit there, or when a file or
  `order.txt` does not follow the layout above. It lists the sections edited, added, removed or
  moved since the last `--write`.

The 52 files were cut from `api/FIELDS.md` on 2026-12-01, one per heading, and give it back
byte for byte (`tests/test_api_fields.py`).
