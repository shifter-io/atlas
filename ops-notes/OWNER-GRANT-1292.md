# One-time production step: let the deploy write the target catalog (PR #1292)

Prepared 17 Nov 2026 by the operator. Nothing has been changed on production. You run this once, from your Mac.

## What it is about

The public site's list of test categories (for example "Social media web app") lives in a small table that only the
database administrator account may write. Since PR #1292, every deploy fills in that list by itself, using the
server's normal account. That account can read the list but not write it.

This step gives the normal account permission to add and update rows in that one list, nothing else. Example: when
a new category such as "Social media web app" is added, the deploy writes it itself, and nobody has to run an extra
step as administrator.

## The command (asks for the administrator password, never shows or stores it)

```
ssh -t atlas-canada '~/atlas/ownership/run-admin-file.sh production grant-site-targets-20261117.sql'
```

It uses the same helper you used on 15 Nov for Shifter's headquarters. The helper asks for the password through the
database tool (`psql -W`), so the password is never saved and never shown.

## What it changes, exactly

- In the table `site.targets`, the account `proxy_reviews` may now add rows (INSERT) and change rows (UPDATE). It
  can already read them (SELECT).
- In the table `site.revision`, the account may now update the version counter (UPDATE). The list's trigger raises
  that counter on every change.

Nothing else changes:

- no deleting;
- no other table;
- no change of owner;
- no new role.

## The output you should see

```
connecting as proxy_admin to the production database; psql will ask for the password
Password:
BEGIN
DO
database proxy_reviews as proxy_admin
before: site.targets SELECT=yes INSERT=no UPDATE=no DELETE=no
before: site.revision SELECT=yes UPDATE=no
GRANT
GRANT
after: site.targets SELECT=yes INSERT=yes UPDATE=yes DELETE=no
after: site.revision SELECT=yes UPDATE=yes
COMMIT
```

If anything else appears, nothing has been changed: the file runs as one unit and stops on the first error.

## Check it afterwards (read-only, no password)

```
ssh atlas-canada '~/atlas/tmp/bin/pgrun ~/.config/atlas/production/database.toml -- -f ~/atlas/ownership/verify-site-targets-20261117.sql'
```

## Undo, if you ever want it

```
ssh -t atlas-canada '~/atlas/ownership/run-admin-file.sh production revoke-site-targets-20261117.sql'
```

It takes back exactly the two write permissions. Reading stays, as before.

## Files and their fingerprints (SHA-256)

| File | SHA-256 |
|---|---|
| `~/atlas/ownership/run-admin-file.sh` | `561fd081f6fabc630a93aacb9d4bab419b2205cdf2fe8e5a7ac2e16160253a2d` |
| `~/atlas/ownership/grant-site-targets-20261117.sql` | `9bc2adc30b3a20edba225dab33c3c14f5b74e0e4cc4a0b2d22fdcab931000f08` |
| `~/atlas/ownership/verify-site-targets-20261117.sql` | `8147f4b8fc2c39540250f46942d3725b536cdba70488a4e9df4e7986f0ff2889` |
| `~/atlas/ownership/revoke-site-targets-20261117.sql` | `834be78875cde7a1dce7c13ca06b7408661149024379d9ad1401dec2f80eedf5` |
| `~/atlas/ownership/catalog-targets-f088f9a1.sql` (the alternative below) | `1e319aba71f2082cee72cc40578a98fd21d45ec05788504370c68a29f6a0f5af` |

## Tested

- **Production:** read-only check, 17 Nov 2026 about 03:45 UTC. Today the account may only read both tables, and
  the list has 12 rows with no "Social media web app".
- **Staging:** the exact grant file was run as administrator, with its final COMMIT replaced by ROLLBACK, so
  nothing stayed. It switched exactly the three permissions shown above.
- **Undo:** run after the grant in the same rolled-back transaction, it went back to today's state exactly.

## The alternative without a permanent permission

Run the catalog file once as administrator, with the same helper:

```
ssh -t atlas-canada '~/atlas/ownership/run-admin-file.sh production catalog-targets-f088f9a1.sql'
```

It writes the 13 list rows now. The next deploy then finds the list complete and goes ahead.

The cost comes later. Any future change to the list stops the deploy until someone runs that change's catalog file
as administrator first. That includes:

- a new category;
- a new test;
- a changed difficulty.

Example: if a new test "TikTok web" is added next month, its deploy stops until you run the new file with your
password.
