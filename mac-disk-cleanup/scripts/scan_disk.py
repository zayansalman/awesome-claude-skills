#!/usr/bin/env python3
"""
scan_disk.py — Read-only disk scanner for the mac-disk-cleanup skill.

Walks the entire user home tree plus the well-known macOS storage-bloat
locations, identifies recoverable disk space by category, applies safety
filters, and emits a JSON report. Never modifies or deletes anything.

Usage:
    python3 scan_disk.py --mode deep --output /tmp/scan.json
    python3 scan_disk.py --mode conservative
    python3 scan_disk.py --mode moderate --include-duplicates

Modes:
    conservative  Caches, Trash, build artifacts, old installers only
    moderate      + large unused files >1GB, broader cache walk
    thorough      + media everywhere, smaller build dirs, system hunt
    deep (DEFAULT) Full home walk, all categories, duplicates on, hunts the
                  hidden macOS "System" storage offenders aggressively
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable

HOME = Path.home()
NOW = time.time()
DAY = 86400


# ---------------------------------------------------------------------------
# Safety rules — paths the scanner will refuse to recommend touching
# ---------------------------------------------------------------------------

PROTECTED_PREFIXES = [
    "/System",
    "/Library",
    "/Applications",
    "/usr",
    "/bin",
    "/sbin",
    "/private/var",
    str(HOME / "Library" / "Mobile Documents"),       # iCloud Drive
    str(HOME / "Library" / "CloudStorage"),           # iCloud + 3rd party cloud
    str(HOME / "Dropbox"),
    str(HOME / "Google Drive"),
    str(HOME / "OneDrive"),
    str(HOME / "Box"),
    str(HOME / "Library" / "Keychains"),
    str(HOME / ".ssh"),
    str(HOME / ".gnupg"),
    str(HOME / ".password-store"),
    str(HOME / ".aws"),
    str(HOME / ".gcloud"),
    str(HOME / ".config" / "gcloud"),
]

# User-content folders — flag large items but require explicit per-item OK.
USER_CONTENT_FOLDERS = [
    HOME / "Documents",
    HOME / "Pictures",
    HOME / "Movies",
    HOME / "Music",
]

# When walking the home tree, prune these so we don't descend pointlessly.
HOME_WALK_PRUNE_NAMES = {
    ".Trash",                          # scanned separately
    "Library",                         # scanned via curated paths only
    ".git",                            # don't recurse into git internals
    ".hg", ".svn",
}


def is_protected(path: Path | str) -> bool:
    s = str(path)
    try:
        s = str(Path(s).resolve())
    except OSError:
        pass
    return any(s == p or s.startswith(p + os.sep) for p in PROTECTED_PREFIXES)


def is_user_content(path: Path) -> bool:
    s = str(path)
    return any(s.startswith(str(p) + os.sep) or s == str(p) for p in USER_CONTENT_FOLDERS)


# ---------------------------------------------------------------------------
# Findings model
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    path: str
    size_bytes: int
    category: str
    subcategory: str
    last_modified: float
    age_days: float
    recommendation: str    # "safe" | "review" | "manual_review" | "info"
    reason: str
    is_dir: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ScanReport:
    mode: str
    started_at: float
    duration_seconds: float
    total_recoverable_bytes: int
    findings: list[Finding] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    summary_by_category: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["findings"] = [f.to_dict() if hasattr(f, "to_dict") else f for f in self.findings]
        return d


# ---------------------------------------------------------------------------
# Utility: size, mtime, find wrappers
# ---------------------------------------------------------------------------

def du_size(path: Path) -> int:
    """Total size in bytes. Uses `du -sk` for directories."""
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            result = subprocess.run(
                ["du", "-sk", str(path)],
                capture_output=True, text=True, timeout=120
            )
            if result.returncode == 0 and result.stdout.strip():
                kb = int(result.stdout.split()[0])
                return kb * 1024
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return 0


def last_modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return NOW


def age_days(mtime: float) -> float:
    return (NOW - mtime) / DAY


def human_size(n: int) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def find_dirs(root: Path, names: set[str]) -> list[Path]:
    """Use BSD `find` (fast) to locate all directories matching `names`
    under `root`, pruning so we don't descend into matches or into
    standard ignore paths. Skips protected paths."""
    if not root.exists() or is_protected(root):
        return []
    name_expr: list[str] = []
    for i, n in enumerate(sorted(names)):
        if i > 0:
            name_expr += ["-o"]
        name_expr += ["-name", n]
    cmd = [
        "find", str(root),
        "(", "-type", "d", "(", *name_expr, ")", "-prune", "-print", ")",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return []
    if result.returncode not in (0, 1):
        return []
    out: list[Path] = []
    for line in result.stdout.splitlines():
        p = Path(line)
        if is_protected(p):
            continue
        out.append(p)
    return out


def find_large_files(root: Path, min_size_mb: int, exclude_under: list[Path] | None = None) -> list[Path]:
    """Use find to locate files >= min_size_mb (megabytes), skipping
    protected paths and the given excludes."""
    if not root.exists() or is_protected(root):
        return []
    cmd = ["find", str(root), "-type", "f", "-size", f"+{min_size_mb}M"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return []
    if result.returncode not in (0, 1):
        return []
    excludes = [str(e) + os.sep for e in (exclude_under or [])]
    out: list[Path] = []
    for line in result.stdout.splitlines():
        if any(line.startswith(e) for e in excludes):
            continue
        p = Path(line)
        if is_protected(p):
            continue
        # Skip Photos libraries' internals
        if ".photoslibrary/" in line or ".photolibrary/" in line:
            continue
        out.append(p)
    return out


# ---------------------------------------------------------------------------
# DEV JUNK — full home walk for build directories, plus curated tool paths
# ---------------------------------------------------------------------------

DEV_BUILD_DIRS = {
    "node_modules": "Node.js dependencies — `npm install` regenerates.",
    ".next": "Next.js build output — regenerates on next build.",
    "dist": "Build output directory — regenerates.",
    "build": "Build output directory — regenerates.",
    "out": "Build/export directory — regenerates.",
    "target": "Rust/Java/Maven build output — regenerates.",
    "__pycache__": "Python bytecode — regenerates automatically.",
    ".pytest_cache": "pytest cache — regenerates.",
    ".mypy_cache": "mypy type-check cache — regenerates.",
    ".ruff_cache": "ruff linter cache — regenerates.",
    ".turbo": "Turborepo cache — regenerates.",
    ".parcel-cache": "Parcel bundler cache — regenerates.",
    ".gradle": "Gradle build cache — regenerates.",
    ".terraform": "Terraform plugin cache — `terraform init` regenerates.",
    ".serverless": "Serverless framework build cache — regenerates.",
    ".aws-sam": "AWS SAM build cache — regenerates.",
    ".cargo-cache": "Cargo build cache — regenerates.",
    ".angular": "Angular build cache — regenerates.",
    ".nuxt": "Nuxt build cache — regenerates.",
    ".svelte-kit": "SvelteKit build cache — regenerates.",
    ".expo": "Expo build cache — regenerates.",
    ".vite": "Vite cache — regenerates.",
    ".cache": "Generic build/tool cache — usually regenerates.",
}

# Venvs we treat with extra care (deleting requires re-pip-install)
VENV_NAMES = {".venv", "venv", "env", ".env"}

DEV_FIXED_PATHS = [
    (HOME / "Library/Developer/Xcode/DerivedData", "Xcode DerivedData",
     "Xcode incremental build cache — often 10-50 GB. Regenerates on next build."),
    (HOME / "Library/Developer/Xcode/Archives", "Xcode Archives",
     "Old Xcode archive builds. Review — these are your shipped app artifacts."),
    (HOME / "Library/Developer/Xcode/iOS DeviceSupport", "iOS DeviceSupport",
     "Symbol files for iOS devices you've debugged. Old ones rarely needed."),
    (HOME / "Library/Developer/Xcode/watchOS DeviceSupport", "watchOS DeviceSupport",
     "Symbol files for watchOS devices."),
    (HOME / "Library/Developer/CoreSimulator/Caches", "iOS Simulator caches",
     "Cached simulator state. Safe."),
    (HOME / "Library/Developer/CoreSimulator/Devices", "iOS Simulator devices",
     "Each iOS version is several GB. Use `xcrun simctl delete unavailable` first."),
    (HOME / "Library/Caches/Homebrew", "Homebrew cache",
     "Run `brew cleanup` or delete directly."),
    (HOME / "Library/Caches/JetBrains", "JetBrains caches",
     "IntelliJ/PyCharm/WebStorm shared cache. Rebuilds index on next open."),
    (HOME / "Library/Caches/com.apple.dt.Xcode", "Xcode internal caches", "Safe."),
    (HOME / ".npm", "npm cache", "Safe to clear."),
    (HOME / ".yarn/cache", "Yarn cache", "Safe."),
    (HOME / "Library/pnpm/store", "pnpm content store",
     "pnpm refetches packages as needed."),
    (HOME / "Library/Caches/pip", "pip cache", "Safe."),
    (HOME / ".cache/pip", "pip cache (alt)", "Safe."),
    (HOME / "Library/Application Support/Code/Cache", "VS Code cache", "Safe."),
    (HOME / "Library/Application Support/Code/CachedData", "VS Code CachedData", "Safe."),
    (HOME / "Library/Application Support/Code/Service Worker/CacheStorage", "VS Code service worker cache", "Safe."),
    (HOME / "Library/Caches/com.microsoft.VSCode", "VS Code system cache", "Safe."),
    (HOME / "Library/Containers/com.docker.docker/Data/vms", "Docker VM image",
     "CAN BE 50GB+. RISKY — recommend `docker system prune -a` first."),
    (HOME / "Library/Containers/com.docker.docker/Data/log", "Docker logs", "Safe."),
    (HOME / "Library/Application Support/Google/AndroidStudio*", "Android Studio caches",
     "Safe — rebuilds on next open."),
]


def scan_dev_junk(min_size: int, deep: bool) -> list[Finding]:
    findings: list[Finding] = []

    # Curated fixed paths (resolve wildcards manually)
    for p, subcat, reason in DEV_FIXED_PATHS:
        candidates: list[Path] = []
        if "*" in str(p):
            parent = p.parent
            pattern = p.name
            if parent.exists():
                candidates.extend(parent.glob(pattern))
        else:
            candidates = [p]
        for c in candidates:
            if not c.exists() or is_protected(c):
                continue
            size = du_size(c)
            if size < min_size:
                continue
            mtime = last_modified(c)
            risky = ("VM image" in subcat) or ("Simulator devices" in subcat) or ("Archives" in subcat)
            rec = "review" if risky else "safe"
            findings.append(Finding(
                path=str(c), size_bytes=size, category="dev", subcategory=subcat,
                last_modified=mtime, age_days=age_days(mtime),
                recommendation=rec, reason=reason, is_dir=c.is_dir(),
            ))

    # Walk the entire home tree for build dirs (find -prune is fast)
    target_names = set(DEV_BUILD_DIRS.keys())
    if deep:
        target_names |= VENV_NAMES
    sys.stderr.write("  walking home tree for build directories...\n")
    matches = find_dirs(HOME, target_names)
    seen: set[str] = set()
    for entry in matches:
        if str(entry) in seen:
            continue
        seen.add(str(entry))
        # Don't recurse into Library — those are covered by curated paths
        if "/Library/" in str(entry):
            continue
        size = du_size(entry)
        if size < min_size:
            continue
        mtime = last_modified(entry)
        name = entry.name
        if name in VENV_NAMES:
            reason = ("Python virtual environment. Deleting requires running"
                      " your project's install step again to recreate.")
            rec = "review"
        else:
            reason = DEV_BUILD_DIRS.get(name, "Build/cache directory.")
            rec = "safe" if age_days(mtime) > 14 else "review"
            if age_days(mtime) <= 14:
                reason += f" (project active — touched {age_days(mtime):.0f} days ago)"
        findings.append(Finding(
            path=str(entry), size_bytes=size, category="dev", subcategory=name,
            last_modified=mtime, age_days=age_days(mtime),
            recommendation=rec, reason=reason, is_dir=True,
        ))
    return findings


# ---------------------------------------------------------------------------
# SYSTEM HUNT — the hidden offenders behind macOS "System" storage
# ---------------------------------------------------------------------------

SYSTEM_HUNT_PATHS = [
    # ---- the absolute classics ----
    (HOME / "Library/Application Support/MobileSync/Backup", "iOS device backups",
     "Backups of iPhones/iPads. OFTEN THE #1 SYSTEM-STORAGE CULPRIT — can be "
     "50-200 GB. Each subfolder is one device backup. Review which devices "
     "you still need backups for; delete obsolete ones.", "review"),
    (HOME / "Library/iTunes/iPhone Software Updates", "iOS software updates (legacy iTunes)",
     "Downloaded iOS .ipsw firmware images. Safe to delete — re-downloads if "
     "you ever need to restore.", "safe"),
    (HOME / "Library/Group Containers/group.com.apple.iTunes/iTunes/iPhone Software Updates", "iOS software updates",
     "Downloaded iOS .ipsw firmware images (newer macOS path). Safe.", "safe"),
    (HOME / "Library/Containers/com.apple.mail/Data/Library/Mail Downloads", "Mail attachments downloaded",
     "Mail.app's saved-attachment cache. Safe — Mail re-downloads from server when needed.", "safe"),
    (HOME / "Library/Mail/V10/MailData/Envelope Index-shm", "Mail Envelope Index (shm)",
     "Mail database shared memory file. Will be regenerated.", "review"),
    (HOME / "Library/Messages/Attachments", "Messages attachments",
     "Photos/videos/files sent via Messages. MAY contain things you want to keep. "
     "Manual review only.", "manual_review"),
    (HOME / "Library/Containers/com.apple.iChat/Data/Library/Caches", "Messages cache", "Safe.", "safe"),

    # ---- voice / siri / dictation ----
    (HOME / "Library/Application Support/com.apple.voicememos/Recordings", "Voice Memos",
     "Recorded voice memos. Manual review — these are your recordings.", "manual_review"),
    (HOME / "Library/Assistant/SiriVocabulary", "Siri vocabulary cache", "Safe — regenerates.", "safe"),

    # ---- Adobe (notorious bloat) ----
    (HOME / "Library/Application Support/Adobe/Common/Media Cache Files", "Adobe Media Cache Files",
     "Premiere/After Effects render previews. Safe — regenerate on next preview render. Often 10-50 GB.", "safe"),
    (HOME / "Library/Application Support/Adobe/Common/Media Cache", "Adobe Media Cache",
     "Premiere/After Effects peak files. Safe — regenerate.", "safe"),
    (HOME / "Library/Caches/Adobe", "Adobe app caches", "Safe.", "safe"),
    (HOME / "Library/Caches/com.adobe.Adobe Creative Cloud", "Creative Cloud cache", "Safe.", "safe"),
    (HOME / "Library/Logs/Adobe", "Adobe logs", "Safe.", "safe"),

    # ---- audio / video pro tools ----
    (HOME / "Library/Application Support/GarageBand", "GarageBand sound library",
     "GarageBand loops/instruments. ~10-15 GB. Review — only delete if you don't use GarageBand.", "review"),
    (HOME / "Library/Audio/Apple Loops", "Apple Loops",
     "Apple Loops audio content (shared by GarageBand/Logic). Often 10+ GB. Review.", "review"),
    (HOME / "Library/Application Support/Logic", "Logic Pro content",
     "Logic Pro instruments/samples. Can be 50+ GB. Review — only delete if you don't use Logic.", "review"),
    (HOME / "Movies/Final Cut Backups", "Final Cut Pro backups",
     "Final Cut auto-saved library backups. Review.", "review"),

    # ---- crash logs / diagnostic reports ----
    (HOME / "Library/Logs/DiagnosticReports", "User crash reports",
     "Per-user app crash logs. Safe to clear.", "safe"),
    (HOME / "Library/Logs/CrashReporter", "CrashReporter logs", "Safe.", "safe"),

    # ---- iCloud cached files ----
    (HOME / "Library/Application Support/CloudDocs/session/containers", "iCloud cached containers",
     "Cached iCloud Drive download data. macOS manages this; clearing is usually safe.", "review"),

    # ---- Spotify / Music / TV ----
    (HOME / "Library/Application Support/Spotify/PersistentCache", "Spotify offline cache",
     "Cached/offline Spotify songs. Safe — re-downloads if you still need them offline.", "safe"),
    (HOME / "Library/Caches/com.spotify.client", "Spotify cache", "Safe.", "safe"),
    (HOME / "Library/Containers/com.apple.TVApp/Data/Library/Caches", "Apple TV app cache", "Safe.", "safe"),
    (HOME / "Library/Containers/com.apple.Music/Data/Library/Caches", "Apple Music cache", "Safe.", "safe"),

    # ---- Discord / Slack / Teams ----
    (HOME / "Library/Application Support/discord/Cache", "Discord cache", "Safe.", "safe"),
    (HOME / "Library/Application Support/Slack/Cache", "Slack cache", "Safe.", "safe"),
    (HOME / "Library/Application Support/Slack/Service Worker/CacheStorage", "Slack service worker cache", "Safe.", "safe"),
    (HOME / "Library/Application Support/Microsoft/Teams/Cache", "Teams cache", "Safe.", "safe"),
    (HOME / "Library/Group Containers/UBF8T346G9.Office", "Office data caches",
     "Microsoft Office shared container — review, contains some user data too.", "review"),

    # ---- Browsers (extra to ~/Library/Caches walk) ----
    (HOME / "Library/Application Support/Google/Chrome/Default/Service Worker", "Chrome service worker", "Safe.", "safe"),
    (HOME / "Library/Application Support/Google/Chrome/Default/GPUCache", "Chrome GPU cache", "Safe.", "safe"),
    (HOME / "Library/Application Support/BraveSoftware/Brave-Browser/Default/Service Worker", "Brave service worker", "Safe.", "safe"),

    # ---- print / scan / mail / generic ----
    (HOME / "Library/Printers", "Printer drivers (user)",
     "User printer drivers — usually small but can grow.", "review"),
    (HOME / "Library/Caches/CloudKit", "CloudKit cache", "Safe.", "safe"),
    (HOME / "Library/Caches/com.apple.helpd", "Help cache", "Safe.", "safe"),
    (HOME / "Library/Caches/com.apple.iconservices.store", "Icon service cache", "Safe.", "safe"),
    (HOME / "Library/Caches/com.apple.parsec-fbf", "Spotlight parser cache", "Safe.", "safe"),
]


def scan_system_hunt(min_size: int) -> list[Finding]:
    """Hunt the macOS 'System' storage bloat. These are the paths Apple's
    storage UI lumps into the opaque 'System' bucket."""
    findings: list[Finding] = []
    for p, subcat, reason, default_rec in SYSTEM_HUNT_PATHS:
        if not p.exists() or is_protected(p):
            continue
        # For MobileSync/Backup, list each device backup as its own item
        if subcat == "iOS device backups":
            for sub in p.iterdir():
                if not sub.is_dir():
                    continue
                size = du_size(sub)
                if size < min_size:
                    continue
                mtime = last_modified(sub)
                findings.append(Finding(
                    path=str(sub), size_bytes=size,
                    category="system", subcategory="iOS device backup",
                    last_modified=mtime, age_days=age_days(mtime),
                    recommendation="review",
                    reason=f"iOS device backup ({human_size(size)}, last touched {age_days(mtime):.0f}d ago). "
                           "Confirm this isn't your only backup before deleting.",
                    is_dir=True,
                ))
            continue
        size = du_size(p)
        if size < min_size:
            continue
        mtime = last_modified(p)
        # Recency downgrade
        rec = default_rec
        if rec == "safe" and age_days(mtime) < 7:
            rec = "review"
            reason = reason + f" (touched {age_days(mtime):.0f}d ago — confirm app isn't actively using.)"
        findings.append(Finding(
            path=str(p), size_bytes=size, category="system", subcategory=subcat,
            last_modified=mtime, age_days=age_days(mtime),
            recommendation=rec, reason=reason, is_dir=p.is_dir(),
        ))

    # Walk every ~/Library/Containers/*/Data/Library/Caches and
    # ~/Library/Group Containers/*/Library/Caches for size offenders
    sys.stderr.write("  scanning sandboxed app caches (Containers/Group Containers)...\n")
    for base in [HOME / "Library/Containers", HOME / "Library/Group Containers"]:
        if not base.exists():
            continue
        try:
            for container in base.iterdir():
                if not container.is_dir() or container.name.startswith("."):
                    continue
                # Look for Caches and CachedData under Data/Library/
                candidates = [
                    container / "Data/Library/Caches",
                    container / "Data/Library/CachedData",
                    container / "Library/Caches",
                    container / "Library/CachedData",
                ]
                for c in candidates:
                    if not c.exists() or is_protected(c):
                        continue
                    size = du_size(c)
                    if size < min_size:
                        continue
                    mtime = last_modified(c)
                    findings.append(Finding(
                        path=str(c), size_bytes=size,
                        category="system", subcategory=f"Container cache: {container.name}",
                        last_modified=mtime, age_days=age_days(mtime),
                        recommendation="safe" if age_days(mtime) > 7 else "review",
                        reason=f"Cache inside the sandboxed container for {container.name}. "
                               "Safe — app regenerates.",
                        is_dir=True,
                    ))
        except OSError:
            continue

    # Quicklook thumbnail cache (in TMPDIR / -- we suggest qlmanage, not delete)
    findings.append(Finding(
        path="(run: qlmanage -r cache)",
        size_bytes=0, category="system", subcategory="Quick Look thumbnail cache",
        last_modified=NOW, age_days=0,
        recommendation="info",
        reason="Quick Look thumbnail cache lives in private dirs that change per session. "
               "Best cleared via: `qlmanage -r cache` (no risk).",
        is_dir=False,
    ))

    # Time Machine local snapshots — info only
    findings.append(Finding(
        path="(run: tmutil thinlocalsnapshots / 999999999999 4)",
        size_bytes=0, category="system", subcategory="Time Machine local snapshots",
        last_modified=NOW, age_days=0,
        recommendation="info",
        reason="macOS keeps local Time Machine snapshots that show up as 'System' or "
               "'Purgeable' storage. macOS auto-thins under pressure, but you can force it: "
               "`tmutil thinlocalsnapshots / 999999999999 4`",
        is_dir=False,
    ))

    # Sleepimage hint
    findings.append(Finding(
        path="/private/var/vm/sleepimage",
        size_bytes=0, category="system", subcategory="sleepimage",
        last_modified=NOW, age_days=0,
        recommendation="info",
        reason="macOS swap/hibernate image. Size = your RAM. Managed by the OS; "
               "do not delete manually. If huge, restart your Mac to clear it.",
        is_dir=False,
    ))

    return findings


# ---------------------------------------------------------------------------
# DOWNLOADS / DESKTOP / TRASH
# ---------------------------------------------------------------------------

STALE_INSTALLER_EXTS = {".dmg", ".pkg", ".iso", ".zip", ".tar.gz", ".tgz", ".7z"}


def scan_downloads_desktop_trash() -> list[Finding]:
    findings: list[Finding] = []

    trash = HOME / ".Trash"
    if trash.exists():
        size = du_size(trash)
        if size > 0:
            findings.append(Finding(
                path=str(trash), size_bytes=size,
                category="downloads", subcategory="Trash",
                last_modified=last_modified(trash), age_days=0,
                recommendation="safe",
                reason="Items already deleted, awaiting permanent removal.",
                is_dir=True,
            ))

    downloads = HOME / "Downloads"
    if downloads.exists():
        threshold = 30 * 1024 * 1024
        for entry in downloads.iterdir():
            try:
                if entry.is_symlink() or entry.name.startswith("."):
                    continue
                size = du_size(entry)
                if size < threshold:
                    continue
                mtime = last_modified(entry)
                age = age_days(mtime)
                ext = "".join(entry.suffixes).lower()
                is_installer = any(ext.endswith(e) for e in STALE_INSTALLER_EXTS)
                if is_installer and age > 30:
                    rec, reason = "safe", f"{ext} installer, {age:.0f} days old. Probably already installed."
                elif age > 90:
                    rec, reason = "review", f"Untouched for {age:.0f} days."
                elif size > 500 * 1024 * 1024:
                    rec, reason = "review", f"Large file ({human_size(size)}) in Downloads, {age:.0f} days old."
                else:
                    continue
                findings.append(Finding(
                    path=str(entry), size_bytes=size,
                    category="downloads", subcategory="Downloads",
                    last_modified=mtime, age_days=age,
                    recommendation=rec, reason=reason, is_dir=entry.is_dir(),
                ))
            except OSError:
                continue

    desktop = HOME / "Desktop"
    if desktop.exists():
        for entry in desktop.iterdir():
            try:
                if entry.is_symlink() or entry.name.startswith("."):
                    continue
                size = du_size(entry)
                if size < 500 * 1024 * 1024:
                    continue
                mtime = last_modified(entry)
                findings.append(Finding(
                    path=str(entry), size_bytes=size,
                    category="downloads", subcategory="Desktop",
                    last_modified=mtime, age_days=age_days(mtime),
                    recommendation="review",
                    reason=f"Large item on Desktop ({human_size(size)}). Move or delete.",
                    is_dir=entry.is_dir(),
                ))
            except OSError:
                continue
    return findings


# ---------------------------------------------------------------------------
# APP CACHES & LOGS (~/Library/Caches, ~/Library/Logs)
# ---------------------------------------------------------------------------

SAFE_CACHE_PATTERNS = [
    "com.google.Chrome", "com.apple.Safari", "org.mozilla.firefox",
    "company.thebrowser.Browser", "com.microsoft.edgemac",
    "com.brave.Browser", "com.operasoftware",
    "com.spotify.client", "com.tinyspeck.slackmacgap", "com.hnc.Discord",
    "com.figma.Desktop", "com.microsoft.VSCode", "com.tdesktop.Telegram",
    "us.zoom.xos", "com.apple.dt.Xcode", "Yarn", "Homebrew",
    "com.electron",
]


def scan_app_caches_logs(min_size: int) -> list[Finding]:
    findings: list[Finding] = []
    caches_dir = HOME / "Library/Caches"
    logs_dir = HOME / "Library/Logs"

    if caches_dir.exists():
        for entry in caches_dir.iterdir():
            try:
                if entry.is_symlink() or is_protected(entry):
                    continue
                size = du_size(entry)
                if size < min_size:
                    continue
                name = entry.name
                is_well_known = any(pat in name for pat in SAFE_CACHE_PATTERNS)
                rec = "safe" if is_well_known else "review"
                reason = (f"{name} cache ({human_size(size)}). App regenerates."
                          if is_well_known else
                          f"Cache directory for {name} ({human_size(size)}). Review before clearing.")
                mtime = last_modified(entry)
                findings.append(Finding(
                    path=str(entry), size_bytes=size,
                    category="caches", subcategory=name,
                    last_modified=mtime, age_days=age_days(mtime),
                    recommendation=rec, reason=reason, is_dir=True,
                ))
            except OSError:
                continue

    if logs_dir.exists():
        size = du_size(logs_dir)
        if size > 100 * 1024 * 1024:
            findings.append(Finding(
                path=str(logs_dir), size_bytes=size,
                category="caches", subcategory="System logs",
                last_modified=last_modified(logs_dir), age_days=0,
                recommendation="safe",
                reason=f"Application logs ({human_size(size)}). Safe to clear.",
                is_dir=True,
            ))
    return findings


# ---------------------------------------------------------------------------
# LARGE MEDIA — always manual_review
# ---------------------------------------------------------------------------

MEDIA_EXTS = {
    ".mov", ".mp4", ".mkv", ".avi", ".wmv", ".m4v", ".webm",
    ".iso", ".dmg",
    ".psd", ".sketch", ".fig",
    ".zip", ".tar", ".gz", ".7z", ".rar",
    ".raw", ".cr2", ".nef", ".arw",
}


def scan_large_media(mode: str) -> list[Finding]:
    findings: list[Finding] = []
    if mode == "conservative":
        return findings

    threshold_mb = 500
    if mode == "moderate":
        roots = [HOME / "Movies", HOME / "Downloads", HOME / "Desktop"]
    elif mode == "thorough":
        roots = [HOME / "Movies", HOME / "Downloads", HOME / "Desktop",
                 HOME / "Documents", HOME / "Pictures"]
    else:  # deep
        roots = [HOME]
        threshold_mb = 1024  # 1 GB threshold in deep — otherwise too noisy

    for root in roots:
        if not root.exists() or is_protected(root):
            continue
        for p in find_large_files(root, threshold_mb,
                                  exclude_under=[HOME / "Library"]):
            try:
                size = p.stat().st_size
                mtime = p.stat().st_mtime
                ext = p.suffix.lower()
                findings.append(Finding(
                    path=str(p), size_bytes=size,
                    category="media", subcategory=ext.lstrip(".") or "other",
                    last_modified=mtime, age_days=age_days(mtime),
                    recommendation="manual_review",
                    reason=f"Large file ({human_size(size)}). Confirm per item — never auto-delete media.",
                    is_dir=False,
                ))
            except OSError:
                continue
    return findings


# ---------------------------------------------------------------------------
# DUPLICATES — large media only, expensive
# ---------------------------------------------------------------------------

def md5_of(path: Path, chunk: int = 1024 * 1024) -> str | None:
    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            while True:
                buf = f.read(chunk)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest()
    except OSError:
        return None


def scan_duplicates(media_findings: list[Finding]) -> list[Finding]:
    """Group large media findings by size first (cheap), then hash within
    each size bucket. Only files matched at both size AND hash are dupes."""
    findings: list[Finding] = []
    if not media_findings:
        return findings

    sys.stderr.write(f"  hashing {len(media_findings)} candidates for duplicates (slow)...\n")
    by_size: dict[int, list[str]] = defaultdict(list)
    for f in media_findings:
        by_size[f.size_bytes].append(f.path)

    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_hash: dict[str, list[str]] = defaultdict(list)
        for p in paths:
            h = md5_of(Path(p))
            if h is None:
                continue
            by_hash[h].append(p)
        for h, dup_paths in by_hash.items():
            if len(dup_paths) < 2:
                continue
            for dp in dup_paths[1:]:  # keep first, mark rest as removable
                findings.append(Finding(
                    path=dp, size_bytes=size,
                    category="duplicate", subcategory="exact duplicate",
                    last_modified=last_modified(Path(dp)),
                    age_days=age_days(last_modified(Path(dp))),
                    recommendation="review",
                    reason=f"Exact duplicate of {dup_paths[0]} (same MD5).",
                    is_dir=False,
                ))
    return findings


# ---------------------------------------------------------------------------
# ORCHESTRATION
# ---------------------------------------------------------------------------

def run_scan(mode: str, include_duplicates: bool) -> ScanReport:
    start = time.time()
    report = ScanReport(mode=mode, started_at=start, duration_seconds=0.0,
                        total_recoverable_bytes=0)

    min_size_for = {
        "conservative": 100 * 1024 * 1024,
        "moderate":      50 * 1024 * 1024,
        "thorough":      10 * 1024 * 1024,
        "deep":          10 * 1024 * 1024,
    }
    min_size = min_size_for[mode]
    deep = mode in ("thorough", "deep")

    sys.stderr.write("[1/5] Developer junk (walking full home tree)...\n")
    report.findings.extend(scan_dev_junk(min_size, deep=deep))

    sys.stderr.write("[2/5] Downloads / Desktop / Trash...\n")
    report.findings.extend(scan_downloads_desktop_trash())

    sys.stderr.write("[3/5] App caches & logs...\n")
    report.findings.extend(scan_app_caches_logs(min_size))

    sys.stderr.write("[4/5] macOS 'System' storage hunt (iOS backups, Mail, Adobe, etc.)...\n")
    report.findings.extend(scan_system_hunt(min_size))

    sys.stderr.write("[5/5] Large media files...\n")
    media = scan_large_media(mode)
    report.findings.extend(media)

    if include_duplicates or mode == "deep":
        sys.stderr.write("[+] Duplicate detection...\n")
        report.findings.extend(scan_duplicates(media))

    # Safety pass
    safe: list[Finding] = []
    seen_paths: set[str] = set()
    for f in report.findings:
        if f.path in seen_paths and f.recommendation != "info":
            continue
        seen_paths.add(f.path)

        if f.recommendation == "info":
            safe.append(f)
            continue

        p = Path(f.path)
        if is_protected(p):
            report.warnings.append(f"Dropped protected path from results: {f.path}")
            continue

        # User-content downgrade (except dev junk inside Documents)
        if is_user_content(p) and f.category not in ("dev",):
            f.recommendation = "manual_review"

        # Recency downgrade
        if f.age_days < 30 and f.recommendation == "safe":
            f.recommendation = "review"
            f.reason += f" (recent — modified {f.age_days:.0f} days ago)"

        safe.append(f)
    report.findings = safe

    # Sort: actionable items by size desc, then 'info' notes at the end
    actionable = [f for f in report.findings if f.recommendation != "info"]
    infos = [f for f in report.findings if f.recommendation == "info"]
    actionable.sort(key=lambda f: f.size_bytes, reverse=True)
    report.findings = actionable + infos

    report.total_recoverable_bytes = sum(
        f.size_bytes for f in report.findings if f.recommendation != "info"
    )

    by_cat: dict[str, dict] = {}
    for f in report.findings:
        if f.recommendation == "info":
            continue
        c = by_cat.setdefault(f.category, {"count": 0, "bytes": 0})
        c["count"] += 1
        c["bytes"] += f.size_bytes
    for c, d in by_cat.items():
        d["human"] = human_size(d["bytes"])
    report.summary_by_category = by_cat

    if mode == "deep":
        report.notes.append(
            "Deep mode also surfaces the macOS 'System' storage hunt: iOS device "
            "backups, iOS firmware downloads, Mail attachment downloads, Messages "
            "attachments, Adobe media cache, sandboxed container caches, crash logs, "
            "etc. These are where the opaque 'System' GB in About This Mac usually live."
        )

    report.duration_seconds = round(time.time() - start, 2)
    return report


def main():
    ap = argparse.ArgumentParser(description="Scan a Mac for recoverable disk space.")
    ap.add_argument("--mode", choices=["conservative", "moderate", "thorough", "deep"],
                    default="deep")
    ap.add_argument("--output", default="/tmp/mac-disk-cleanup-scan.json")
    ap.add_argument("--include-duplicates", action="store_true",
                    help="(thorough only) detect duplicate large media files via MD5. "
                         "Deep mode enables this by default.")
    args = ap.parse_args()

    report = run_scan(args.mode, args.include_duplicates)

    with open(args.output, "w") as f:
        json.dump(report.to_dict(), f, indent=2)

    print(f"\nScan complete in {report.duration_seconds}s. Results: {args.output}")
    print(f"Mode: {args.mode}")
    print(f"Total potentially recoverable: {human_size(report.total_recoverable_bytes)}")
    actionable_n = sum(1 for f in report.findings if f.recommendation != "info")
    info_n = sum(1 for f in report.findings if f.recommendation == "info")
    print(f"Findings: {actionable_n} actionable, {info_n} informational\n")
    for cat, d in sorted(report.summary_by_category.items(),
                         key=lambda kv: kv[1]["bytes"], reverse=True):
        print(f"  {cat:12s}  {d['human']:>10s}   ({d['count']} items)")
    if report.notes:
        print()
        for n in report.notes:
            print(f"NOTE: {n}")


if __name__ == "__main__":
    main()
