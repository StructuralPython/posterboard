import sqlite3
import subprocess

import pytest

from posts import backup
from posts.models import Post

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def calls(monkeypatch, settings, tmp_path):
    db = tmp_path / "live.sqlite3"
    con = sqlite3.connect(db)
    con.execute("create table t (x)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", db)
    monkeypatch.setenv("POSTERBOARD_BACKUP_REMOTE", "bunny:pb")
    recorded = []

    def rclone(*args):
        recorded.append(args)
        return "posterboard.sqlite3\ndaily/\nmedia/\n" if args[0] == "lsf" else ""

    monkeypatch.setattr(backup, "rclone", rclone)
    return recorded


def test_snapshot_is_a_working_copy(tmp_path):
    src = tmp_path / "a.sqlite3"
    con = sqlite3.connect(src)
    con.execute("create table t (x)")
    con.execute("insert into t values (42)")
    con.commit()
    copy = backup.snapshot(src, tmp_path / "out" / "b.sqlite3")
    assert sqlite3.connect(copy).execute("select x from t").fetchone() == (42,)


def test_backup_uploads_only_when_changed(calls, tmp_path, settings):
    state = tmp_path / "state"
    assert backup.backup_once(state)
    db_uploads = [c for c in calls if c[-1] == "bunny:pb/posterboard.sqlite3"]
    daily = [c for c in calls if "/daily/" in c[-1]]
    assert len(db_uploads) == 1 and len(daily) == 1
    calls.clear()
    assert not backup.backup_once(state)  # unchanged: nothing uploaded
    assert calls == []


def test_media_is_copied_never_synced(calls, tmp_path, media_root):
    (media_root / "uploads").mkdir()
    (media_root / "uploads" / "a.png").write_bytes(b"1")
    backup.backup_once(tmp_path / "state")
    assert ("copy", str(media_root), "bunny:pb/media") in calls


def test_no_remote_means_no_backup(calls, monkeypatch, tmp_path):
    monkeypatch.delenv("POSTERBOARD_BACKUP_REMOTE")
    assert not backup.backup_once(tmp_path / "state")
    assert calls == []


def test_restore_only_when_the_database_is_missing(calls, settings, tmp_path, monkeypatch):
    assert not backup.restore_if_missing()  # the database exists
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", tmp_path / "fresh" / "db.sqlite3")
    assert backup.restore_if_missing()
    assert calls[0] == ("lsf", "--max-depth", "1", "bunny:pb")
    assert calls[1] == ("copyto", "bunny:pb/posterboard.sqlite3", str(tmp_path / "fresh" / "db.sqlite3"))


def test_restore_with_no_backup_yet_starts_fresh(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("POSTERBOARD_BACKUP_REMOTE", "bunny:pb")
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", tmp_path / "db.sqlite3")

    calls = []

    def empty_zone(*args):
        calls.append(args)
        return ""  # the zone is reachable and empty

    monkeypatch.setattr(backup, "rclone", empty_zone)
    assert not backup.restore_if_missing()
    assert [c[0] for c in calls] == ["lsf"]


def test_restore_refuses_an_unreachable_backup(settings, tmp_path, monkeypatch):
    # A wrong key: starting fresh would hide that nothing is being backed up.
    monkeypatch.setenv("POSTERBOARD_BACKUP_REMOTE", "bunny:pb")
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", tmp_path / "db.sqlite3")

    def forbidden(*args):
        raise backup.RcloneError(1, ["rclone", *args], "", "NOTICE: Failed to lsf: 403 SignatureDoesNotMatch\n")

    monkeypatch.setattr(backup, "rclone", forbidden)
    with pytest.raises(backup.BackupUnreachable, match="SignatureDoesNotMatch"):
        backup.restore_if_missing()


def test_the_restore_command_stops_the_container_when_unreachable(settings, tmp_path, monkeypatch):
    from django.core.management import CommandError, call_command

    monkeypatch.setenv("POSTERBOARD_BACKUP_REMOTE", "bunny:pb")
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", tmp_path / "db.sqlite3")

    def forbidden(*args):
        raise backup.RcloneError(1, ["rclone", *args], "", "403 Forbidden")

    monkeypatch.setattr(backup, "rclone", forbidden)
    with pytest.raises(CommandError, match="SECRET_ACCESS_KEY"):
        call_command("restore")


def test_rclone_errors_carry_rclones_message():
    exc = backup.RcloneError(1, ["rclone", "copyto", "a", "b"], "", "ERROR : x\nNOTICE: Failed to copyto: 403 Forbidden\n")
    assert str(exc) == "rclone copyto failed: NOTICE: Failed to copyto: 403 Forbidden"


def test_backup_status_is_recorded(calls, tmp_path, monkeypatch):
    state = tmp_path / "state"
    assert backup.backup_health(state)["state"] == "stale"  # never backed up
    backup.run_backup(state)
    assert backup.backup_health(state)["state"] == "ok"

    def broken(*args):
        raise backup.RcloneError(1, ["rclone", *args], "", "403 Forbidden")

    monkeypatch.setattr(backup, "rclone", broken)
    (tmp_path / "live.sqlite3").unlink()  # force a change so an upload is attempted
    con = sqlite3.connect(tmp_path / "live.sqlite3")
    con.execute("create table u (y)")
    con.commit()
    con.close()
    backup.run_backup(state)
    health = backup.backup_health(state)
    assert health["state"] == "failing"
    assert "403 Forbidden" in health["error"]
    assert health["last_success"] is not None


def test_backup_status_goes_stale(calls, tmp_path):
    from datetime import timedelta

    from django.utils import timezone

    state = tmp_path / "state"
    state.mkdir()
    old = (timezone.now() - timedelta(minutes=20)).isoformat()
    (state / backup.STATUS_NAME).write_text(f'{{"last_success": "{old}"}}')
    assert backup.backup_health(state)["state"] == "stale"


def test_no_remote_means_backups_off(monkeypatch, tmp_path):
    monkeypatch.delenv("POSTERBOARD_BACKUP_REMOTE", raising=False)
    assert backup.backup_health(tmp_path)["state"] == "off"


def test_an_empty_database_file_counts_as_missing(calls, settings, tmp_path, monkeypatch):
    # Opening a connection (e.g. Django's start-up checks) creates an empty file.
    empty = tmp_path / "empty.sqlite3"
    empty.touch()
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", empty)
    assert backup.restore_if_missing()


def test_restore_without_media_in_the_backup(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("POSTERBOARD_BACKUP_REMOTE", "bunny:pb")
    monkeypatch.setitem(settings.DATABASES["default"], "NAME", tmp_path / "db.sqlite3")

    def rclone(*args):
        if args[0] == "lsf":
            return "posterboard.sqlite3\n"
        if args[-1] == str(settings.MEDIA_ROOT):
            raise subprocess.CalledProcessError(3, args, stderr="directory not found")
        return ""

    monkeypatch.setattr(backup, "rclone", rclone)
    assert backup.restore_if_missing()


def test_the_image_backs_up_to_the_s3_storage_zone():
    dockerfile = open("Dockerfile").read()
    assert "POSTERBOARD_BACKUP_REMOTE=bunny:posterboard-linkedin" in dockerfile
    assert "RCLONE_CONFIG_BUNNY_TYPE=s3" in dockerfile
    assert "RCLONE_CONFIG_BUNNY_ACCESS_KEY_ID=posterboard-linkedin" in dockerfile
    assert "RCLONE_CONFIG_BUNNY_ENDPOINT=https://de-s3.storage.bunnycdn.com" in dockerfile
