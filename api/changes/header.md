# API changes by contract date

`/v1/version` and `/v1/codes` serve `contract`, the date of the API's last breaking change
(`build.Contract`). Each section below is one contract date, newest first: one line per field,
`added`, `changed` or `removed`, with its endpoint and, for a change, the old and the new form.
A task that changes a served field adds each line as its own file in `api/changes/`, never here,
and moves the contract date when the change is breaking (`AGENTS.md`, "Changing an API field").
`python3 scripts/api_changes.py --write` writes this file from those files; without `--write` it
prints every line, also the ones newer than this copy (`api/changes/README.md`).
