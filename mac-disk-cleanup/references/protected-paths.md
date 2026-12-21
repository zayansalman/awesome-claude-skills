# Protected paths — never touch

These rules apply at both Claude's recommendation layer and the runtime
script. If anything in the approved list resolves into one of these, the
script refuses and logs `REFUSED (protected path)`.

## Absolute deny (system + apps)

- `/System/*`, `/Library/*` (root-level Library, *not* `~/Library`)
- `/Applications/*`
- `/usr/*`, `/bin/*`, `/sbin/*`
- `/private/var/*` (this holds the dynamic system + DBs)
- `/` or `/Users` themselves

Touching these will not free space — macOS reserves and protects them — and
will likely break things.

## Cloud-synced — local deletion cascades to other devices

- `~/Library/Mobile Documents/com~apple~CloudDocs/*` — iCloud Drive
- `~/Library/CloudStorage/*` — iCloud + third-party cloud (Box, Dropbox, GDrive)
- `~/Dropbox/*`, `~/Google Drive/*`, `~/OneDrive/*`, `~/Box/*`

These look like local folders but deletion replicates to every device on
the user's account. Always skip.

## Secrets & credentials

- `~/Library/Keychains/*`
- `~/.ssh/*`
- `~/.gnupg/*`
- `~/.password-store/*`
- `~/.aws/*`, `~/.gcloud/*`, `~/.config/gcloud/*`
- `~/.docker/config.json` (contains auth tokens)

Even when these directories grow, they grow with credentials — never bulk-clean.

## User-content folders — flag only, no auto-clean

- `~/Documents/*`
- `~/Pictures/*` (and any `*.photoslibrary` / `*.photolibrary`)
- `~/Movies/*`
- `~/Music/*` (and the `Music.app` library inside)

These are where the user's irreplaceable work lives. The scanner may flag
large items here for *manual review*, but the recommendation column is
always `manual_review` — never `safe`. Approval must be item-by-item.

The one carve-out: if a developer build directory (`node_modules`, `.next`,
`dist`, `build`, `target`, `__pycache__`) is found inside `~/Documents`,
that *specific subdirectory* is fair game — the surrounding source code is
not. Be precise about what's being approved.

## Recency override

Anything modified in the last 30 days is downgraded from `safe` to
`review`, even if the category would normally be "safe". Recently-touched
files are likely in active use.

## Git working copies

Before touching `node_modules` or build artifacts inside a git repo,
check whether the repo has uncommitted work. If it does, downgrade to
`review` and surface that fact to the user — they may want to commit
or stash first. (`git -C <repo> status --porcelain` returns non-empty
when there are changes.)

## Time Machine local snapshots

- `/Volumes/com.apple.TimeMachine.localsnapshots/*`

These are managed by `tmutil` and macOS auto-thins them when space is
needed. Don't recommend manual deletion; instead tell the user about
`tmutil thinlocalsnapshots / 999999999999 4` as a *suggestion only* —
do not put it into the generated script.

## What about `~/Library/Application Support`?

This is mostly user data, not cache — app preferences, projects, local
databases. Only the explicit `*/Cache`, `*/CachedData`, `*/Service Worker`,
or `*/GPUCache` subdirectories inside it are candidates. Never bulk-clean
`Application Support` itself.
