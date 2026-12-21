---
name: mac-disk-cleanup
description: "Intelligently find large files and free up disk space on a Mac without deleting anything important. Use this skill whenever the user wants to clean up their Mac, free up space, find what's taking up disk, deal with a full hard drive, or hunt down large files. Also triggers on 'my Mac is full', 'disk is almost full', 'reclaim space', 'free up storage', 'where did all my disk go', 'find big files', 'clean up node_modules', 'clear caches', 'I'm running out of space', 'startup disk full', 'optimize storage', or any complaint about disk space, slow Mac due to storage, or storage warnings. Even if the user just complains about their Mac being full without explicitly asking for cleanup, this skill applies."
---

# Mac Disk Cleanup

Find large files and reclaim disk space on macOS — intelligently, conservatively, and without deleting anything important. The skill scans, categorises, and recommends; the user approves; then a reviewable shell script does the actual work.

## Core principle: recommend, don't unilaterally delete

The user's data is irreplaceable. The skill's value is *finding* the space, not deciding what goes. Every deletion plan must be approved by the user, every action runs through a script they can read first, and destructive commands route through the macOS Trash so anything can be recovered.

This is non-negotiable. Even if the user says "just clean everything up", show them the plan first.

## The workflow

There are five phases. Don't skip ahead.

### Phase 1 — Confirm scope

Before scanning, ask two short questions if not already obvious from context:

1. **How aggressive?** *Conservative* (only obvious junk: caches, Trash, dev build artifacts, old installers), *Moderate* (above + large unused files >1GB), *Thorough* (above + anything >500MB anywhere in the home folder), *Deep* (full home walk + the macOS "System" storage hunt + duplicate detection).
2. **What's the goal?** Free up a specific amount of GB? Just hunt for the biggest offenders? Prepare for a backup/migration? Specifically chase the opaque "System" storage in About This Mac?

**Default to `deep`** unless the user explicitly says they want something quick. Deep is what surfaces the iOS device backups, Mail downloads, Adobe media cache, and other "where did my disk go?" culprits that the conservative modes won't find.

### Phase 2 — Scan

Run the bundled scanner. It walks the categories below and emits a JSON report to `/tmp/mac-disk-cleanup-scan.json`:

```bash
python3 "$SKILL_PATH/scripts/scan_disk.py" --mode deep --output /tmp/mac-disk-cleanup-scan.json
```

Modes: `conservative`, `moderate`, `thorough`, `deep` (default). Output path is configurable. The scanner is read-only and never touches files.

The deep mode walks the *entire* home tree (using BSD `find` for speed, with `-prune` so it doesn't descend into matches), hunts every well-known macOS storage-bloat path, and runs MD5-based duplicate detection on large media. It typically takes 30 seconds to 3 minutes depending on disk size.

Categories scanned (see `references/categories.md` for the full catalogue and paths):

- **Developer junk (`dev`)** — `node_modules`, Xcode `DerivedData`, Xcode Archives, iOS Simulators, iOS DeviceSupport, pip/npm/yarn/pnpm caches, Homebrew caches, JetBrains caches, `__pycache__`, `.venv`, build/dist/target/.next/.turbo dirs, Docker VM image, and the full set of build-tool caches (see categories.md). Walked across the entire home tree.
- **macOS "System" hunt (`system`)** — the hidden bloat that makes About This Mac → Storage's "System" bar so big: **iOS device backups** (often the #1 culprit, 50-200GB), **iOS firmware downloads** (.ipsw files), **Mail attachment downloads**, **Messages attachments**, **Adobe Media Cache** (Premiere/AE — often 10-50GB), **Apple Loops / Logic / GarageBand** sound libraries, **sandboxed container caches** under `~/Library/Containers` and `~/Library/Group Containers`, **diagnostic reports**, Spotify offline cache, Apple Music/TV caches, Discord/Slack/Teams caches. Also surfaces `info`-only items for things macOS manages itself (Time Machine local snapshots — `tmutil thinlocalsnapshots`, Quick Look cache — `qlmanage -r cache`, sleepimage).
- **Downloads, Desktop, Trash (`downloads`)** — old DMGs/PKGs/ISOs, large stale downloads, Trash contents.
- **App caches & logs (`caches`)** — `~/Library/Caches`, `~/Library/Logs`, per-app cache dirs.
- **Large media (`media`)** — large files in user-content folders, flagged but never auto-cleaned. In deep mode, the threshold rises to 1 GB to keep the noise down.
- **Duplicates (`duplicate`)** — exact-match (MD5) duplicate large media files. Enabled by default in deep mode.

### Phase 3 — Present findings

Read the scan JSON and produce a clean summary for the user. Lead with totals and the biggest wins, not a wall of paths. A good summary looks like:

```
Found 124.7 GB recoverable across 487 items.

Where your "System" storage actually went:
  • 67.3 GB — 2 iPhone backups (one from a device you no longer own)
  • 14.2 GB — Adobe Premiere media cache
  • 8.9 GB — iOS firmware downloads (.ipsw files)
  • 4.1 GB — Mail attachment downloads

Developer junk (safe — all regenerates):
  • 18.4 GB — Xcode DerivedData
  • 9.1 GB — 14 node_modules folders in old projects
  • 2.8 GB — npm cache + Homebrew cache

Downloads & Desktop:
  • 4.7 GB — old DMGs from 2024 in ~/Downloads

Needs your review (irreplaceable — confirm per item):
  • 6.4 GB — 8 large video files in ~/Movies
  • 2.1 GB — Messages attachments

FYI (macOS manages these, don't delete manually):
  • Time Machine local snapshots — run `tmutil thinlocalsnapshots / 999999999999 4`
  • Quick Look thumbnail cache — run `qlmanage -r cache`
```

Group by category. **Always lead with the `system` category if any items were found there** — that's the answer to "where did my disk go?" Show: size, path, age (last modified), and a short *reason* for the recommendation. Sort categories by total recoverable GB, descending. Surface `info`-only items at the bottom in a "FYI" section so the user sees the OS-managed commands.

### Phase 4 — Approve per category

Walk the user through categories one at a time. For each:

- Show the items in that category with sizes
- Ask if they want to clean **all**, **some** (let them pick which), or **none**
- For ambiguous items (large media, anything in Documents/Pictures/Movies/Music, anything <30 days old), require explicit confirmation per item — not bulk approval

Save the approved set as a Python list / JSON to `/tmp/mac-disk-cleanup-approved.json`.

### Phase 5 — Generate the cleanup script

Run the bundled generator:

```bash
python3 "$SKILL_PATH/scripts/build_cleanup.py" \
  --approved /tmp/mac-disk-cleanup-approved.json \
  --output ~/Desktop/mac-cleanup-$(date +%Y%m%d-%H%M%S).sh
```

The generated script:

- **Defaults to `--dry-run`.** Running it with no args prints what *would* happen and deletes nothing. The user must pass `--execute` to actually do it.
- **Uses macOS Trash, not `rm`.** Items go to `~/.Trash` (via AppleScript) so they're recoverable. The only exception is emptying the Trash itself, which is explicit and prompted.
- **Logs every action** to `~/.mac-cleanup-log-<timestamp>.txt` so there's an audit trail.
- **Re-checks safety rules at runtime.** Even if Claude misclassifies something, the script refuses to touch protected paths.
- **Shows running totals.** "Reclaimed 8.3 GB so far, 12 items remaining..."

Tell the user: "Open the script, read it, then run `bash <path>` first to dry-run. Once you're happy, run `bash <path> --execute`."

## Safety rails (always on, no exceptions)

These are enforced both by Claude's recommendations *and* by the generated script. See `references/protected-paths.md` for the full list.

**Never touch:**
- `/Applications/*` and `/System/*`, `/Library/*` (root level — not `~/Library`)
- iCloud-synced paths (`~/Library/Mobile Documents/com~apple~CloudDocs/*`, anything under `~/Library/CloudStorage/*`)
- Dropbox, Google Drive, OneDrive, Box sync folders
- `~/Documents`, `~/Pictures`, `~/Movies`, `~/Music` — *flag for manual review only*, never auto-approve deletion
- Time Machine local snapshots (`/Volumes/com.apple.TimeMachine.localsnapshots/*`)
- Anything modified in the last 30 days unless the user explicitly overrides per-item
- Git repositories with uncommitted changes (check before touching `node_modules` or build dirs)
- SSH keys, GPG keys, password manager files, browser profile data (only caches, not bookmarks/history)

**Treat with extreme care:**
- Hidden dotfiles in `$HOME` (config, not junk)
- Anything under a `.git` directory
- `~/Library/Application Support` (data, not cache — cache subdirs only)

## Picking the right tool

For each phase, the scanner and script handle the heavy lifting. You shouldn't be writing one-off `find` commands or `du` invocations — that's what `scripts/scan_disk.py` is for. If you find yourself reaching for shell loops, that's a signal you should be calling the script or adding a feature to it.

That said, for very targeted lookups ("how big is just this one folder") a one-off `du -sh <path>` is fine.

## Talking to the user

The user came here because their disk is full and they're frustrated. Be efficient:

- Lead with the headline number ("47 GB recoverable") not the methodology
- Use GB/MB, not bytes
- Default to conservative — they can always ask for more aggressive
- Don't lecture about what each cache is unless they ask
- If they say "just do it", still show the plan, but make approval as fast as possible (categorical not item-by-item for clearly-safe stuff)

## When this skill doesn't apply

- The user wants to *organize* files, not delete them → use `folder-organizer` instead
- The user is asking about cloud storage (iCloud, Dropbox quotas) — this skill is local disk only
- The user is on Linux or Windows — this skill is macOS-specific (paths and Trash mechanics differ)
