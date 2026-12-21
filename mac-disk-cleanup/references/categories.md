# Category catalogue

Reference for what each scan category covers, the specific paths/patterns
involved, and how to talk about each one to the user.

## 1. Developer junk (`dev`)

The biggest single source of recoverable space on a dev machine. All items
here regenerate automatically when the relevant tool runs again.

### Fixed system paths

| Path | Subcategory | Notes |
|---|---|---|
| `~/Library/Developer/Xcode/DerivedData` | Xcode DerivedData | Often 10-50 GB. Regenerates on next build. |
| `~/Library/Developer/CoreSimulator/Devices` | iOS Simulator devices | Each iOS version is several GB. Delete unused ones. |
| `~/Library/Developer/CoreSimulator/Caches` | Simulator caches | Safe to clear. |
| `~/Library/Caches/Homebrew` | Homebrew cache | Use `brew cleanup` or delete directly. |
| `~/Library/Caches/JetBrains` | JetBrains caches | IntelliJ/PyCharm/WebStorm shared cache. |
| `~/Library/Caches/com.apple.dt.Xcode` | Xcode caches | Safe to clear. |
| `~/.npm` | npm cache | Safe to clear or `npm cache clean --force`. |
| `~/.yarn/cache` | Yarn cache | Safe. |
| `~/Library/pnpm/store` | pnpm content store | pnpm refetches as needed. |
| `~/Library/Caches/pip`, `~/.cache/pip` | pip cache | Safe. |
| `~/Library/Application Support/Code/Cache*` | VS Code caches | Safe. |
| `~/Library/Containers/com.docker.docker/Data/vms` | Docker VM image | Large but RISKY — recommend `docker system prune -a` first. |

### Project build directories (walked across home tree)

| Name | What it is |
|---|---|
| `node_modules` | Node dependencies. Reinstall with `npm install` / `yarn` / `pnpm install`. |
| `.next` | Next.js build cache |
| `dist`, `build` | Generic JS / TS / Python build output |
| `target` | Rust / Java / Maven build output |
| `__pycache__` | Python bytecode |
| `.venv`, `venv`, `env` | Python virtual environments (only delete if you can re-create) |
| `.pytest_cache`, `.mypy_cache`, `.ruff_cache` | Test/lint caches |
| `.turbo`, `.parcel-cache`, `.gradle` | Build tool caches |
| `.terraform` | Terraform plugin cache |
| `.serverless`, `.aws-sam` | Cloud framework build caches |

### Special handling

- **Active projects** — if the parent project's `.git` has uncommitted
  changes, downgrade to `review` and tell the user.
- **`.venv` directories** — these are virtual environments, not just
  caches. Mark `review` not `safe`; user must reinstall packages.
- **`Docker.raw`** — the Docker Desktop disk image. Recommend running
  `docker system prune -a` *before* offering to delete the image itself.

## 2. Downloads / Desktop / Trash (`downloads`)

Classic clutter zones, but only Trash is fully safe.

| Source | Threshold | Recommendation |
|---|---|---|
| `~/.Trash` | any | `safe` — already-deleted items |
| `~/Downloads` (installers .dmg/.pkg/.iso/.zip >30 days) | >30 MB | `safe` |
| `~/Downloads` (anything >500 MB) | >500 MB | `review` |
| `~/Downloads` (anything >90 days old) | >30 MB | `review` |
| `~/Desktop` (any item) | >500 MB | `review` — usually wants to move to Documents |

## 3. App caches & logs (`caches`)

Walks `~/Library/Caches` and surfaces any subdirectory >50 MB. Known-safe
caches (Chrome, Safari, Firefox, Arc, Edge, Slack, Spotify, Discord,
Figma, VS Code, Telegram, Zoom, Xcode) are marked `safe`. Unknown cache
directories are marked `review`.

Also includes:
- `~/Library/Logs` (the whole directory, if >100 MB) — `safe`
- `~/Library/Application Support/*/Cache` subdirectories — `safe`
- `~/Library/Application Support/*/CachedData` — `safe`
- `~/Library/Application Support/*/Service Worker` — `safe` (web app caches)
- `~/Library/Application Support/*/GPUCache` — `safe`

What we do **not** clean here:
- `~/Library/Application Support/<app>/` itself (that's user data)
- `~/Library/Preferences` (settings)
- `~/Library/Saved Application State` (window positions — small anyway)

## 4. Large media (`media`)

Always `manual_review` — never auto-delete. The user's videos, photos,
disk images, and design files are typically irreplaceable.

Scanned roots (depending on mode):
- `moderate`: `~/Movies`, `~/Downloads`, `~/Desktop`
- `deep` / `thorough`: above + `~/Documents`, `~/Pictures`, full home walk

Extensions tracked: `.mov`, `.mp4`, `.mkv`, `.avi`, `.wmv`, `.m4v`,
`.webm`, `.iso`, `.dmg`, `.psd`, `.sketch`, `.fig`, `.zip`, `.tar`,
`.gz`, `.7z`, `.rar`.

Threshold: 500 MB. Below that, not worth flagging individually.

Photos libraries (`*.photoslibrary`) are not descended into — Photos
manages its own storage and breaking into its package will corrupt it.

## 5. Duplicates (`duplicate`, thorough/deep only)

For large media files (>500 MB), the scanner can compute MD5 hashes and
flag exact duplicates. Recommendation is always `review` — the user picks
which copy to keep.

This is off by default because hashing GB of files is slow. Enable with
`--include-duplicates`.

## Mode summary

| Mode | Threshold | Scope |
|---|---|---|
| `conservative` | 100 MB | Caches, Trash, build artifacts, old installers |
| `moderate` | 50 MB | + large unused files (>1 GB) in standard places |
| `thorough` | 10 MB | + media everywhere, smaller build dirs |
| `deep` | 10 MB | Full home walk, all categories, duplicates on by default |
