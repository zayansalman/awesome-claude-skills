#!/usr/bin/env python3
"""
build_cleanup.py — Turn an approved-findings JSON into a reviewable
bash cleanup script for macOS.

The generated script:
  • defaults to dry-run; user must pass --execute to actually delete
  • routes deletions through ~/.Trash (AppleScript), never `rm -rf`
  • re-checks safety rules at runtime, refusing protected paths
  • logs every action to ~/.mac-cleanup-log-<timestamp>.txt
  • prints running totals as it goes

Usage:
    python3 build_cleanup.py --approved /tmp/approved.json \\
                             --output ~/Desktop/mac-cleanup-YYYYMMDD.sh

Input JSON shape: a list of finding objects (same shape as scan_disk emits).
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import stat
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_TEMPLATE = r"""#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Mac disk cleanup script — generated {generated_at}
# Items to clean: {item_count}
# Estimated space to reclaim: {total_human}
#
# USAGE:
#   bash {script_name}                # DRY RUN — prints what would happen
#   bash {script_name} --execute      # Actually move items to Trash
#   bash {script_name} --execute -y   # Skip per-category confirmation prompts
#
# All deletions go to ~/.Trash and can be recovered until Trash is emptied.
# A full log is written to ~/.mac-cleanup-log-<timestamp>.txt
# ---------------------------------------------------------------------------

set -u

DRY_RUN=1
ASSUME_YES=0
for arg in "$@"; do
  case "$arg" in
    --execute) DRY_RUN=0 ;;
    -y|--yes) ASSUME_YES=1 ;;
    -h|--help)
      head -n 20 "$0" | tail -n 15
      exit 0
      ;;
  esac
done

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="$HOME/.mac-cleanup-log-$TIMESTAMP.txt"
RECLAIMED=0
PROCESSED=0
SKIPPED=0

log() {{
  echo "$@" | tee -a "$LOG_FILE"
}}

# Safety: never touch these no matter what the approved list says
is_protected() {{
  local p="$1"
  case "$p" in
    /System/*|/Library/*|/Applications/*|/usr/*|/bin/*|/sbin/*|/private/var/*) return 0 ;;
    "$HOME/Library/Mobile Documents"/*) return 0 ;;
    "$HOME/Library/CloudStorage"/*) return 0 ;;
    "$HOME/Dropbox"/*|"$HOME/Google Drive"/*|"$HOME/OneDrive"/*|"$HOME/Box"/*) return 0 ;;
    "$HOME/Library/Keychains"/*|"$HOME/.ssh"/*|"$HOME/.gnupg"/*) return 0 ;;
    "$HOME/.password-store"/*) return 0 ;;
    /|/Users|/Users/*) [[ "$p" == "/" || "$p" == "/Users" ]] && return 0 ;;
  esac
  return 1
}}

# Move to Trash via AppleScript (recoverable)
trash_item() {{
  local target="$1"
  local size_label="$2"
  local reason="$3"

  if [[ ! -e "$target" ]]; then
    log "  SKIP (gone): $target"
    SKIPPED=$((SKIPPED + 1))
    return
  fi

  if is_protected "$target"; then
    log "  REFUSED (protected path): $target"
    SKIPPED=$((SKIPPED + 1))
    return
  fi

  if [[ $DRY_RUN -eq 1 ]]; then
    log "  [dry-run] would trash: $target  ($size_label)  — $reason"
    return
  fi

  # Actual size for accounting (du -sk before deletion)
  local kb
  kb=$(du -sk "$target" 2>/dev/null | awk '{{print $1}}')

  # Use AppleScript for true Trash semantics
  if osascript -e "tell application \"Finder\" to delete (POSIX file \"$target\" as alias)" >/dev/null 2>&1; then
    RECLAIMED=$((RECLAIMED + ${{kb:-0}}))
    PROCESSED=$((PROCESSED + 1))
    log "  TRASHED: $target  ($size_label)"
  else
    log "  ERROR moving to Trash: $target"
    SKIPPED=$((SKIPPED + 1))
  fi
}}

prompt_category() {{
  local category="$1"
  local count="$2"
  local total="$3"
  if [[ $ASSUME_YES -eq 1 || $DRY_RUN -eq 1 ]]; then return 0; fi
  echo
  read -r -p ">> Proceed with $category ($count items, $total)? [y/N/q] " ans
  case "$ans" in
    y|Y|yes) return 0 ;;
    q|Q|quit) echo "Aborted."; exit 0 ;;
    *) return 1 ;;
  esac
}}

# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
{header_block}

echo
if [[ $DRY_RUN -eq 1 ]]; then
  log "=== DRY RUN — no files will be modified. Pass --execute to do it for real. ==="
else
  log "=== EXECUTING — items will be moved to ~/.Trash ==="
fi
log "Log file: $LOG_FILE"
echo

{category_blocks}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo
if [[ $DRY_RUN -eq 1 ]]; then
  log "=== DRY RUN COMPLETE ==="
  log "Would process $PROCESSED items. Re-run with --execute to actually clean."
else
  reclaimed_mb=$((RECLAIMED / 1024))
  reclaimed_gb_int=$((reclaimed_mb / 1024))
  reclaimed_gb_frac=$(( (reclaimed_mb % 1024) * 10 / 1024 ))
  log "=== CLEANUP COMPLETE ==="
  log "Processed: $PROCESSED items"
  log "Skipped:   $SKIPPED items"
  log "Reclaimed: ~${{reclaimed_gb_int}}.${{reclaimed_gb_frac}} GB (in ~/.Trash — empty it to free for real)"
fi
"""


def human_size(n: int) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def build_category_block(category: str, items: list[dict]) -> str:
    total_bytes = sum(i["size_bytes"] for i in items)
    pretty = {
        "dev": "Developer junk",
        "downloads": "Downloads / Desktop / Trash",
        "caches": "App caches & logs",
        "media": "Large media files",
    }.get(category, category)

    lines = [
        f'log "--- {pretty} ({len(items)} items, {human_size(total_bytes)}) ---"',
        f'if prompt_category {shlex.quote(pretty)} {len(items)} {shlex.quote(human_size(total_bytes))}; then',
    ]
    for item in items:
        path = item["path"]
        size_label = human_size(item["size_bytes"])
        reason = item.get("reason", "")[:120].replace('"', "'")
        lines.append(
            f'  trash_item {shlex.quote(path)} {shlex.quote(size_label)} {shlex.quote(reason)}'
        )
    lines.append("else")
    lines.append(f'  log "Skipped category: {pretty}"')
    lines.append("fi")
    lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--approved", required=True,
                    help="Path to approved findings JSON (list of finding dicts)")
    ap.add_argument("--output", required=True, help="Path to write the .sh script")
    args = ap.parse_args()

    with open(args.approved) as f:
        approved = json.load(f)

    if isinstance(approved, dict) and "findings" in approved:
        items = approved["findings"]
    else:
        items = approved

    if not items:
        print("No items in approved list. Nothing to generate.", file=sys.stderr)
        sys.exit(1)

    total_bytes = sum(i["size_bytes"] for i in items)

    # Group by category, preserving order from biggest category to smallest
    by_cat: dict[str, list[dict]] = {}
    for item in items:
        by_cat.setdefault(item.get("category", "other"), []).append(item)
    ordered_cats = sorted(by_cat.items(),
                          key=lambda kv: sum(i["size_bytes"] for i in kv[1]),
                          reverse=True)

    category_blocks = "\n".join(build_category_block(c, items) for c, items in ordered_cats)

    header_lines = [
        f'log "Generated: {datetime.now().isoformat(timespec="seconds")}"',
        f'log "Items: {len(items)} | Estimated reclaim: {human_size(total_bytes)}"',
    ]
    header_block = "\n".join(header_lines)

    script_name = os.path.basename(args.output)

    script = SCRIPT_TEMPLATE.format(
        generated_at=datetime.now().isoformat(timespec="seconds"),
        item_count=len(items),
        total_human=human_size(total_bytes),
        script_name=script_name,
        header_block=header_block,
        category_blocks=category_blocks,
    )

    out = Path(args.output).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(script)
    out.chmod(out.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    print(f"Generated cleanup script: {out}")
    print(f"  Items:     {len(items)}")
    print(f"  Estimated: {human_size(total_bytes)}")
    print()
    print("Next steps:")
    print(f"  1. Open it and read through:   open -t {out}")
    print(f"  2. Dry-run first:              bash {out}")
    print(f"  3. When happy, actually run:   bash {out} --execute")


if __name__ == "__main__":
    main()
