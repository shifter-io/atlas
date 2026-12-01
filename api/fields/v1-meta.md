### `/v1/meta`

The reference data every page shares; every field in [answers/meta.md](answers/meta.md).
Each `ranges[]` entry is the range list's (`build.Ranges`) plus `hours`: the length of the
methodology window the range reads, from the published snapshot's
`methodology.settings.windows` (`configs/methodology.toml` `windows = [24, 168, 720]`), so 24,
168 and 720; null, and listed in `na` as `ranges[].hours`, for a range the snapshot has no window
for or when nothing is published. `windowHours` is the shortest window (24): the window a
24-hour figure covers; null and in `na` when nothing is published.

