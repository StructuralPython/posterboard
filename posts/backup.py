"""
Backups of the SQLite database and uploaded media to bunny.net storage, with rclone.

Every pass takes a consistent snapshot with SQLite's online backup API (safe
while the app writes), and uploads it only if it changed since the last upload.
Media files are copied (never deleted remotely). Once a day the snapshot is also
kept under ``daily/`` so a bad change can be rolled back.

Remote layout under ``POSTERBOARD_BACKUP_REMOTE`` (e.g. ``bunny:posterboard-linkedin``):

    posterboard.sqlite3
    daily/2026-11-22.sqlite3
    media/uploads/...
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.utils import timezone

log = logging.getLogger("posts.backup")

DB_NAME = "posterboard.sqlite3"
STATUS_NAME = "status.json"
# The loop backs up every 5 minutes; no success for this long means it isn't working.
STALE_AFTER = timedelta(minutes=15)


class RcloneError(subprocess.CalledProcessError):
    """A failed rclone command, with rclone's own message in str()."""

    def __str__(self) -> str:
        lines = [line for line in (self.stderr or "").splitlines() if line.strip()]
        detail = lines[-1] if lines else f"exit status {self.returncode}"
        return f"rclone {self.cmd[1]} failed: {detail}"


class BackupUnreachable(RuntimeError):
    """The backup remote is set but can't be read: wrong key, endpoint or zone."""


def remote() -> str:
    return os.environ.get("POSTERBOARD_BACKUP_REMOTE", "").rstrip("/")


def rclone(*args: str) -> str:
    command = ["rclone", *args]
    log.debug("%s", " ".join(command))
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode:
        raise RcloneError(result.returncode, command, result.stdout, result.stderr)
    return result.stdout


def snapshot(db_path: Path, target: Path) -> Path:
    """A consistent copy of the live database."""
    target.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(db_path)
    try:
        copy = sqlite3.connect(target)
        try:
            source.backup(copy)
        finally:
            copy.close()
    finally:
        source.close()
    return target


def _digest(path: Path) -> str:
    """A digest of the database's contents (its SQL dump), not its bytes: SQLite's
    file header changes on every copy even when no row has."""
    con = sqlite3.connect(path)
    try:
        h = hashlib.sha256()
        for line in con.iterdump():
            h.update(line.encode())
        return h.hexdigest()
    finally:
        con.close()


def backup_once(state_dir: Path | None = None) -> bool:
    """Upload the database (if it changed) and new media. Returns True if the database was uploaded."""
    dest = remote()
    if not dest:
        log.warning("POSTERBOARD_BACKUP_REMOTE is not set; skipping backup.")
        return False
    db_path = Path(settings.DATABASES["default"]["NAME"])
    state_dir = state_dir or Path(settings.DATA_DIR) / ".backup"
    snap = snapshot(db_path, state_dir / DB_NAME)
    digest = _digest(snap)
    marker = state_dir / "last-upload.sha256"
    uploaded = False
    if not marker.exists() or marker.read_text().strip() != digest:
        rclone("copyto", str(snap), f"{dest}/{DB_NAME}")
        marker.write_text(digest)
        uploaded = True
        log.info("Database backed up.")
    daily_marker = state_dir / "last-daily"
    today = timezone.localdate().isoformat()
    if not daily_marker.exists() or daily_marker.read_text().strip() != today:
        rclone("copyto", str(snap), f"{dest}/daily/{today}.sqlite3")
        daily_marker.write_text(today)
    media = Path(settings.MEDIA_ROOT)
    if media.exists() and any(media.iterdir()):
        rclone("copy", str(media), f"{dest}/media")
    return uploaded


def _state_dir() -> Path:
    return Path(settings.DATA_DIR) / ".backup"


def run_backup(state_dir: Path | None = None) -> None:
    """One backup pass for the loop: never raises, records the outcome for the dashboard."""
    state_dir = state_dir or _state_dir()
    status = read_status(state_dir)
    now = timezone.now().isoformat()
    try:
        backup_once(state_dir)
    except Exception as exc:
        log.exception("Backup failed; retrying next time")
        status.update(last_error=str(exc), last_error_at=now)
    else:
        if not remote():
            return
        status.update(last_success=now, last_error="", last_error_at="")
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / STATUS_NAME).write_text(json.dumps(status))


def read_status(state_dir: Path | None = None) -> dict:
    path = (state_dir or _state_dir()) / STATUS_NAME
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def backup_health(state_dir: Path | None = None) -> dict:
    """
    The backups' state for the dashboard: "off" (no remote set), "ok",
    "failing" (the last attempt failed) or "stale" (no success lately, e.g.
    the loop isn't running). 'error' is the last failure; 'last_success' a datetime or None.
    """
    if not remote():
        return {"state": "off", "error": "", "last_success": None}
    status = read_status(state_dir)
    last = status.get("last_success")
    last = datetime.fromisoformat(last) if last else None
    if status.get("last_error"):
        state = "failing"
    elif last is None or timezone.now() - last > STALE_AFTER:
        state = "stale"
    else:
        state = "ok"
    return {"state": state, "error": status.get("last_error", ""), "last_success": last}


def restore_if_missing() -> bool:
    """
    On a fresh container, fetch the database and media from the backup. True if restored.

    Raises BackupUnreachable if the remote can't be listed (a wrong key, say):
    starting with an empty database then would hide that nothing is backed up.
    """
    dest = remote()
    db_path = Path(settings.DATABASES["default"]["NAME"])
    if not dest or (db_path.exists() and db_path.stat().st_size > 0):
        return False
    try:
        listing = rclone("lsf", "--max-depth", "1", dest).split()
    except subprocess.CalledProcessError as exc:
        raise BackupUnreachable(
            f"Can't read the backup at {dest} ({exc}). Check "
            "RCLONE_CONFIG_BUNNY_SECRET_ACCESS_KEY (the storage zone's password). Not "
            "starting with an empty database, which would hide that nothing is backed up."
        ) from exc
    if DB_NAME not in listing:
        log.info("No backup yet; starting with a new database.")
        return False
    db_path.parent.mkdir(parents=True, exist_ok=True)
    rclone("copyto", f"{dest}/{DB_NAME}", str(db_path))
    try:
        rclone("copy", f"{dest}/media", str(settings.MEDIA_ROOT))
    except subprocess.CalledProcessError as exc:
        if not _not_found(exc):
            raise
    log.info("Restored the database and media from %s.", dest)
    return True


def _not_found(exc: subprocess.CalledProcessError) -> bool:
    # rclone exits 3 for a missing directory and 4 for a missing file.
    return exc.returncode in (3, 4) or "not found" in (exc.stderr or "").lower()
