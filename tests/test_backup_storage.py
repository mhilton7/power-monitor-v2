"""Exercise staging cleanup against disposable files, never NAS backup data."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_backup_staging_is_installed_and_runs_before_scheduled_writes() -> None:
    entrypoint = (ROOT / "backup/entrypoint.sh").read_text(encoding="utf-8")
    dockerfile = (ROOT / "backup/Dockerfile").read_text(encoding="utf-8")
    assert "backup/storage.sh" in dockerfile
    source = entrypoint.index("source /opt/powermeter/storage.sh")
    initialization = entrypoint.index("\nschedule_initialize\n")
    lock = entrypoint.index("if acquire_backup_lock; then")
    cleanup = entrypoint.index('cleanup_backup_staging "$staging_mode"')
    scheduled_work = entrypoint.index("    schedule_cycle\n")
    release = entrypoint.index("    release_backup_lock\n")
    assert source < initialization < lock < cleanup < scheduled_work < release


class StorageHarness:
    def __init__(self, directory: Path, image: str | None) -> None:
        self.directory = directory
        self.image = image
        self.target = "/fixture" if image else str(directory)
        scripts = directory / "scripts"
        scripts.mkdir()
        for name in ("common.sh", "lock.sh", "storage.sh"):
            (scripts / name).write_text(
                (ROOT / "backup" / name).read_text(encoding="utf-8"),
                encoding="utf-8",
                newline="\n",
            )

    def run(self, body: str, **environment: str) -> subprocess.CompletedProcess[str]:
        # The Docker variant keeps all disposable files on a container-local
        # tmpfs. This also tests real Linux links/ownership from a Windows host.
        workspace_parent = "/tmp" if self.image else self.target  # noqa: S108 -- private mktemp directory
        script = f'''set -Eeuo pipefail
workspace="$(mktemp -d "{workspace_parent}/pm-storage-probe.XXXXXX")"
export PM_BACKUP_DIR="$workspace/backups"
mkdir -p "$PM_BACKUP_DIR/archives" "$PM_BACKUP_DIR/status"
source "{self.target}/scripts/common.sh"
source "{self.target}/scripts/lock.sh"
source "{self.target}/scripts/storage.sh"
old_stamp="$(date -u -d '3 days ago' +%Y%m%dT%H%M%SZ)"
old_archive="powermeter-$old_stamp-0123456789ab.dump.gpg"
old_file="$ARCHIVE_DIR/.$old_archive.partial"
make_old() {{ printf 'synthetic-stage' > "$1"; touch -d '3 days ago' -- "$1"; }}
{body}
'''
        if self.image:
            command = [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=16m",  # noqa: S108 -- isolated container tmpfs
                "--entrypoint=bash",
                "--mount",
                f"type=bind,source={self.directory},target=/fixture,readonly",
            ]
            for key, value in environment.items():
                command += ["--env", f"{key}={value}"]
            command += [self.image, "-c", script]
        else:
            command = ["bash", "-c", script]
        return subprocess.run(  # noqa: S603 -- controlled disposable fixture, no external input
            command,
            env={**os.environ, **environment},
            text=True,
            capture_output=True,
            timeout=45,
        )


@pytest.fixture
def storage(request: pytest.FixtureRequest) -> StorageHarness:
    image = os.environ.get("PM_BACKUP_TEST_IMAGE")
    if image:
        assert re.fullmatch(r"(?:[^\s]+@)?sha256:[0-9a-f]{64}", image), "use a pinned test image"
    elif os.name == "nt" or any(shutil.which(name) is None for name in ("bash", "jq", "flock")):
        pytest.skip("requires Linux bash/jq/flock or PM_BACKUP_TEST_IMAGE pinned Docker image")
    return StorageHarness(request.getfixturevalue("tmp_path"), image)


def report(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_backup_staging_removes_only_old_unpublished_generated_files(
    storage: StorageHarness,
) -> None:
    result = storage.run(r"""
for suffix in '' .sha256 .manifest.json; do
  make_old "$ARCHIVE_DIR/.$old_archive$suffix.partial"
done
make_old "$ARCHIVE_DIR/$old_archive"
make_old "$ARCHIVE_DIR/$old_archive.sha256"
make_old "$ARCHIVE_DIR/$old_archive.manifest.json"
# A different run has no published collision and is the only removable group.
orphan="${old_archive/0123456789ab/0123456789ac}"
for suffix in '' .sha256 .manifest.json; do make_old "$ARCHIVE_DIR/.$orphan$suffix.partial"; done
cleanup_backup_staging apply
for suffix in '' .sha256 .manifest.json; do
  [[ -f "$ARCHIVE_DIR/$old_archive$suffix" && -f "$ARCHIVE_DIR/.$old_archive$suffix.partial" ]]
  [[ ! -e "$ARCHIVE_DIR/.$orphan$suffix.partial" ]]
done
""")
    evidence = report(result)
    assert evidence == {
        "event": "backup_staging_cleanup",
        "mode": "apply",
        "scanned": 9,
        "preserved": 6,
        "eligible_files": 3,
        "eligible_bytes": 45,
        "removed_files": 3,
        "removed_bytes": 45,
        "minimum_age_seconds": 86400,
    }


def test_backup_staging_dry_run_reports_without_removing(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
cleanup_backup_staging dry-run
[[ -f "$old_file" ]]
""")
    evidence = report(result)
    assert evidence["mode"] == "dry-run"
    assert evidence["eligible_files"] == 1
    assert evidence["eligible_bytes"] == 15
    assert evidence["removed_files"] == 0


def test_backup_storage_sample_excludes_unowned_names_and_subdirectories(
    storage: StorageHarness,
) -> None:
    result = storage.run(r"""
make_old "$ARCHIVE_DIR/$old_archive"
make_old "$ARCHIVE_DIR/$old_archive.sha256"
make_old "$old_file"
make_old "$ARCHIVE_DIR/unrelated.dump.gpg"
mkdir "$ARCHIVE_DIR/operator"
make_old "$ARCHIVE_DIR/operator/$old_archive"
publish_archive_storage
cat "$STATUS_DIR/archive-storage.json"
""")
    evidence = report(result)
    assert evidence["format"] == "pm-backup-storage/1.0.0"
    assert evidence["archive_bytes"] == 30
    assert evidence["staging_bytes"] == 15
    assert evidence["available_bytes"] > 0


def test_backup_status_preserves_previous_file_on_short_write(storage: StorageHarness) -> None:
    result = storage.run(r"""
status_write probe '{"state":"verified"}'
printf() { builtin printf 'partial-write'; return 1; }
if status_write probe '{"state":"running"}'; then exit 99; fi
[[ "$(cat "$STATUS_DIR/probe.json")" == '{"state":"verified"}' ]]
[[ -z "$(find "$STATUS_DIR" -name '.probe.*' -print -quit)" ]]
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_archive_age_policy_preserves_verified_recovery_points(storage: StorageHarness) -> None:
    result = storage.run(r"""
previous="${old_archive/0123456789ab/0123456789ac}"
restored="${old_archive/0123456789ab/0123456789ad}"
newest="${old_archive/0123456789ab/0123456789ae}"
for name in "$old_archive" "$previous" "$restored" "$newest"; do
  make_old "$ARCHIVE_DIR/$name"
  make_old "$ARCHIVE_DIR/$name.sha256"
  jq -cn --arg format "$BACKUP_FORMAT_VERSION" --arg name "$name" \
    '{format:$format,archive:$name}' > "$ARCHIVE_DIR/$name.manifest.json"
done
make_old "$ARCHIVE_DIR/operator-recovery.dump.gpg"
status_write last-successful-restore-test "$(jq -cn --arg name "$restored" '{archive:$name}')"
acquire_backup_lock
expire_completed_backups 1 "$previous" "$newest"
[[ ! -e "$ARCHIVE_DIR/$old_archive" && ! -e "$ARCHIVE_DIR/$old_archive.sha256" ]]
[[ -f "$ARCHIVE_DIR/$previous" && -f "$ARCHIVE_DIR/$restored" && -f "$ARCHIVE_DIR/$newest" ]]
[[ -f "$ARCHIVE_DIR/operator-recovery.dump.gpg" ]]
""")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("suffix", ["", ".sha256", ".manifest.json"])
def test_backup_staging_preserves_any_published_collision(
    storage: StorageHarness,
    suffix: str,
) -> None:
    result = storage.run(
        r"""
make_old "$old_file"
make_old "$ARCHIVE_DIR/$old_archive$TEST_SUFFIX"
cleanup_backup_staging apply
[[ -f "$old_file" && -f "$ARCHIVE_DIR/$old_archive$TEST_SUFFIX" ]]
""",
        TEST_SUFFIX=suffix,
    )
    assert report(result)["removed_files"] == 0


@pytest.mark.parametrize(
    "case", ["recent_mtime", "recent_name", "future_mtime", "future_name", "invalid_date"]
)
def test_backup_staging_preserves_recent_or_invalid_timestamps(
    storage: StorageHarness,
    case: str,
) -> None:
    result = storage.run(
        r"""
case "$TEST_CASE" in
  recent_name) old_archive="powermeter-$(date -u +%Y%m%dT%H%M%SZ)-0123456789ab.dump.gpg" ;;
  future_name)
    old_archive="powermeter-$(date -u -d tomorrow +%Y%m%dT%H%M%SZ)-0123456789ab.dump.gpg" ;;
  invalid_date) old_archive="powermeter-20260230T000000Z-0123456789ab.dump.gpg" ;;
esac
old_file="$ARCHIVE_DIR/.$old_archive.partial"
make_old "$old_file"
case "$TEST_CASE" in
  recent_mtime) touch -- "$old_file" ;;
  future_mtime) touch -d tomorrow -- "$old_file" ;;
esac
cleanup_backup_staging apply
[[ -f "$old_file" ]]
""",
        TEST_CASE=case,
    )
    assert report(result)["removed_files"] == 0


@pytest.mark.parametrize(
    "age", ["0", "1", "86399", "-1", "08", "86400x", "31536001", "999999999999999999999"]
)
def test_backup_staging_rejects_unsafe_policy_before_deleting(
    storage: StorageHarness,
    age: str,
) -> None:
    result = storage.run(
        r"""
make_old "$old_file"
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""",
        PM_BACKUP_STAGING_MIN_AGE_SECONDS=age,
    )
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_honors_longer_grace_period(storage: StorageHarness) -> None:
    result = storage.run(
        r"""
make_old "$old_file"
cleanup_backup_staging apply
[[ -f "$old_file" ]]
""",
        PM_BACKUP_STAGING_MIN_AGE_SECONDS="604800",
    )
    assert report(result)["removed_files"] == 0


def test_backup_staging_preserves_links_directories_and_unknown_names(
    storage: StorageHarness,
) -> None:
    result = storage.run(r"""
outside="$workspace/outside"
make_old "$outside"
ln -s "$outside" "$old_file"
ln "$outside" "$ARCHIVE_DIR/.${old_archive/0123456789ab/0123456789ac}.partial"
mkdir "$ARCHIVE_DIR/.${old_archive/0123456789ab/0123456789ad}.partial"
mkdir "$ARCHIVE_DIR/nested"
make_old "$ARCHIVE_DIR/nested/.$old_archive.partial"
for name in .not-an-archive.partial .powermeter-fake.dump.gpg.partial \
  "${old_archive}.partial" ".${old_archive}x.partial" $'.malicious\nname.partial'; do
  make_old "$ARCHIVE_DIR/$name"
done
cleanup_backup_staging apply
[[ -L "$old_file" && -f "$outside" && -f "$ARCHIVE_DIR/nested/.$old_archive.partial" ]]
[[ "$(stat -c %h -- "$outside")" == 2 ]]
""")
    evidence = report(result)
    assert evidence["removed_files"] == 0
    assert evidence["scanned"] == evidence["preserved"] == 9


def test_backup_staging_preserves_other_owner(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
# Simulate a different running UID; real stat ownership remains unmodified.
real_uid="$(id -u)"
id() { [[ "$*" == -u ]]; printf '%s\n' "$((real_uid + 1))"; }
cleanup_backup_staging apply
[[ -f "$old_file" ]]
""")
    assert report(result)["removed_files"] == 0


@pytest.mark.parametrize(
    "status",
    [
        "last-successful-backup",
        "last-backup-attempt",
        "last-successful-restore-test",
        "last-restore-test-attempt",
    ],
)
def test_backup_staging_protects_status_references(storage: StorageHarness, status: str) -> None:
    result = storage.run(
        r"""
make_old "$old_file"
jq -cn --arg archive "$old_archive" \
  '{format:"pm-backup/1.0.0",state:"verified",archive:$archive}' > "$STATUS_DIR/$TEST_STATUS.json"
cleanup_backup_staging apply
[[ -f "$old_file" ]]
""",
        TEST_STATUS=status,
    )
    assert report(result)["removed_files"] == 0


def test_backup_staging_protects_status_manifest_reference(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
jq -cn --arg manifest "$old_archive.manifest.json" \
  '{format:"pm-backup/1.0.0",state:"failed",manifest:$manifest}' \
  > "$STATUS_DIR/last-backup-attempt.json"
cleanup_backup_staging apply
[[ -f "$old_file" ]]
""")
    assert report(result)["removed_files"] == 0


@pytest.mark.parametrize(
    "case", ["json", "traversal", "wrong_format", "missing_archive", "symlink"]
)
def test_backup_staging_invalid_protection_aborts_before_deletion(
    storage: StorageHarness,
    case: str,
) -> None:
    result = storage.run(
        r"""
make_old "$old_file"
status="$STATUS_DIR/last-successful-backup.json"
case "$TEST_CASE" in
  json) printf '{' > "$status" ;;
  traversal)
    printf '%s' '{"format":"pm-backup/1.0.0","state":"verified","archive":"../../elsewhere"}' \
      > "$status" ;;
  wrong_format) printf '%s' '{"format":"unknown","state":"verified"}' > "$status" ;;
  missing_archive) printf '%s' '{"format":"pm-backup/1.0.0","state":"verified"}' > "$status" ;;
  symlink) ln -s "$old_file" "$status" ;;
esac
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""",
        TEST_CASE=case,
    )
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_refuses_symlinked_archive_directory(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
mv "$ARCHIVE_DIR" "$workspace/elsewhere"
ln -s "$workspace/elsewhere" "$ARCHIVE_DIR"
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_requires_exclusive_writer_lock(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
exec 9>>"$BACKUP_DIR/.backup-writer.lock"
flock --exclusive --nonblock 9
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 75, result.stdout + result.stderr


def test_backup_staging_reuses_inherited_exclusive_lock(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
acquire_backup_lock
cleanup_backup_staging apply
[[ ! -e "$old_file" ]]
""")
    assert report(result)["removed_files"] == 1


def test_backup_staging_inventory_failure_is_not_silently_ignored(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
find() { printf '%s\0' "$old_file"; return 23; }
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_requires_more_than_full_grace_period(storage: StorageHarness) -> None:
    result = storage.run(r"""
clock="$(command date -u +%s)"
date() {
  if [[ "$*" == '-u +%s' ]]; then printf '%s\n' "$clock";
  else command date "$@"; fi
}
old_stamp="$(date -u -d "@$((clock - 86400))" +%Y%m%dT%H%M%SZ)"
old_file="$ARCHIVE_DIR/.powermeter-$old_stamp-0123456789ab.dump.gpg.partial"
make_old "$old_file"
touch -d "@$((clock - 86400))" -- "$old_file"
cleanup_backup_staging apply
[[ -f "$old_file" ]]
""")
    assert report(result)["removed_files"] == 0


def test_backup_staging_invalid_clock_fails_closed(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
date() { printf 'invalid-clock\n'; }
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_invalid_verified_attempt_preserves_orphans(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
printf '%s' '{"format":"pm-backup/1.0.0","state":"verified"}' \
  > "$STATUS_DIR/last-backup-attempt.json"
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_rechecks_identity_before_unlink(storage: StorageHarness) -> None:
    result = storage.run(r"""
make_old "$old_file"
stat() {
  if [[ "$*" == *'%d:%i:%h:%u:%s:%Y:%Z'* ]]; then
    if [[ -f "$workspace/stat-called" ]]; then printf changed >> "$old_file";
    else touch "$workspace/stat-called"; fi
  fi
  command stat "$@"
}
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$old_file" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 65, result.stdout + result.stderr


def test_backup_staging_rejects_outside_inventory_path(storage: StorageHarness) -> None:
    result = storage.run(r"""
outside="$workspace/.$old_archive.partial"
make_old "$outside"
find() { printf '%s\0' "$outside"; }
set +e
cleanup_backup_staging apply
result=$?
[[ -f "$outside" ]] || exit 99
exit "$result"
""")
    assert result.returncode == 65, result.stdout + result.stderr
