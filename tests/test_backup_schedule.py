from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_790_928_000
ARCHIVE = "powermeter-20261001T000000Z-0123456789ab.dump.gpg"


class ScheduleHarness:
    def __init__(self, directory: Path, image: str | None) -> None:
        self.directory = directory
        self.image = image
        self.target = "/fixture" if image else str(directory)
        self.backups = directory / "backups"
        (self.backups / "archives").mkdir(parents=True)
        (self.backups / "status").mkdir()
        self.scripts = directory / "scripts"
        self.scripts.mkdir()
        for name in ("common.sh", "schedule.sh", "lock.sh", "healthcheck.sh"):
            source = (ROOT / "backup" / name).read_text(encoding="utf-8")
            source = source.replace("/opt/powermeter", f"{self.target}/scripts")
            (self.scripts / name).write_text(source, encoding="utf-8", newline="\n")
        stub = r"""#!/usr/bin/env bash
set -Eeuo pipefail
source "__TARGET__/scripts/common.sh"
source "__TARGET__/scripts/lock.sh"
acquire_backup_lock
operation=backup
[[ "$0" != *restore.sh ]] || operation=restore-test
printf '%s\n' "$operation" >> "$BACKUP_DIR/calls"
if [[ "${TEST_KILL:-}" == "$operation" ]]; then kill -KILL "$PPID"; exit 137; fi
if [[ "${TEST_FAIL:-}" == "$operation" ]]; then exit 42; fi
archive="powermeter-20261001T000000Z-0123456789ab.dump.gpg"
touch "$ARCHIVE_DIR/$archive"
payload="$(jq -cn --arg at "$(json_now)" --arg archive "$archive" \
 '{format:"pm-backup/1.0.0",state:"verified",run_id:"test-run",archive:$archive,
 completed_at:$at,sha256:("a"*64),verification_checks:["a","b","c","d","e"]}')"
status_write "last-successful-$operation" "$payload"
status_write "last-$operation-attempt" "$payload"
""".replace("__TARGET__", self.target)
        for name in ("backup.sh", "restore.sh"):
            path = self.scripts / name
            path.write_text(stub, encoding="utf-8", newline="\n")
            path.chmod(0o755)

    def write_status(self, operation: str, age: int = 0) -> None:
        import datetime

        at = datetime.datetime.fromtimestamp(NOW - age, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        evidence = {
            "format": "pm-backup/1.0.0",
            "state": "verified",
            "run_id": "previous-run",
            "archive": ARCHIVE,
            "sha256": "a" * 64,
            "completed_at": at,
            "verification_checks": ["a", "b", "c", "d", "e"],
        }
        for prefix in ("last-successful", "last"):
            suffix = "" if prefix == "last-successful" else "-attempt"
            path = self.backups / "status" / f"{prefix}-{operation}{suffix}.json"
            path.write_text(json.dumps(evidence), encoding="utf-8")
        (self.backups / "archives" / ARCHIVE).touch()

    def run(
        self, script: str = "schedule_cycle", **environment: str
    ) -> subprocess.CompletedProcess:
        environment = {
            "PM_BACKUP_DIR": f"{self.target}/backups",
            "TEST_NOW": str(NOW),
            **environment,
        }
        # Override only the clock, not jq/date parsing or production scheduling.
        shell = f'''set -Eeuo pipefail
date() {{
  if [[ "$*" == +%s ]]; then printf '%s\\n' "$TEST_NOW";
  elif [[ "$*" == "-u +%Y-%m-%dT%H:%M:%SZ" ]]; then
    command date -u -d "@$TEST_NOW" +'%Y-%m-%dT%H:%M:%SZ';
  else command date "$@"; fi
}}
export -f date
source "{self.target}/scripts/common.sh"
source "{self.target}/scripts/lock.sh"
source "{self.target}/scripts/schedule.sh"
schedule_initialize
acquire_backup_lock
{script}
'''
        if self.image:
            command = [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--entrypoint=bash",
                "--mount",
                f"type=bind,source={self.directory},target=/fixture",
            ]
            for key, value in environment.items():
                command += ["--env", f"{key}={value}"]
            command += [self.image, "-c", shell]
        else:
            command = ["bash", "-c", shell]
        return subprocess.run(  # noqa: S603 -- fixed local fixture scripts, never user input
            command, env={**os.environ, **environment}, text=True, capture_output=True, timeout=40
        )

    def calls(self) -> list[str]:
        path = self.backups / "calls"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def schedule(tmp_path: Path) -> ScheduleHarness:
    image = os.environ.get("PM_BACKUP_TEST_IMAGE")
    if image:
        assert re.fullmatch(r"(?:[^\s]+@)?sha256:[0-9a-f]{64}", image), "use a pinned test image"
    elif os.name == "nt" or any(shutil.which(name) is None for name in ("bash", "jq", "flock")):
        pytest.skip(
            "requires Linux bash/jq/flock or PM_BACKUP_TEST_IMAGE pinned local Docker image"
        )
    return ScheduleHarness(tmp_path, image)


def assert_ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, result.stdout + result.stderr


def test_backup_schedule_persists_success_across_restarts(schedule: ScheduleHarness) -> None:
    assert_ok(schedule.run())
    assert schedule.calls() == ["backup", "restore-test"]
    assert_ok(schedule.run())
    assert_ok(schedule.run(TEST_NOW=str(NOW + 300)))
    assert schedule.calls() == ["backup", "restore-test"]


def test_backup_schedule_keeps_independent_restore_cadence(schedule: ScheduleHarness) -> None:
    schedule.write_status("backup", age=60)
    schedule.write_status("restore-test", age=604801)
    assert_ok(schedule.run())
    assert schedule.calls() == ["restore-test"]


def test_backup_schedule_keeps_weekly_restore_after_next_daily_backup(
    schedule: ScheduleHarness,
) -> None:
    schedule.write_status("backup", age=86401)
    schedule.write_status("restore-test", age=86401)
    assert_ok(schedule.run())
    assert schedule.calls() == ["backup"]


@pytest.mark.parametrize("operation", ["backup", "restore-test"])
def test_backup_schedule_persists_failure_backoff(
    schedule: ScheduleHarness, operation: str
) -> None:
    if operation == "restore-test":
        schedule.write_status("backup")
    assert_ok(schedule.run(TEST_FAIL=operation))
    assert schedule.calls() == [operation]
    assert_ok(schedule.run(TEST_NOW=str(NOW + 60)))
    assert schedule.calls() == [operation]
    assert_ok(schedule.run(TEST_NOW=str(NOW + 3601)))
    assert schedule.calls().count(operation) == 2


def test_backup_schedule_sigkill_cannot_skip_persisted_backoff(schedule: ScheduleHarness) -> None:
    result = schedule.run(TEST_KILL="backup")
    assert result.returncode in (-9, 137), result.stderr
    checkpoint = json.loads((schedule.backups / "status/scheduler-backup.json").read_text())
    assert checkpoint["last_started_epoch"] == NOW
    assert_ok(schedule.run())
    assert schedule.calls() == ["backup"]
    attempt = json.loads((schedule.backups / "status/last-backup-attempt.json").read_text())
    assert attempt["state"] == "running"
    result = schedule.run(f'bash "{schedule.target}/scripts/healthcheck.sh"')
    assert result.returncode != 0


@pytest.mark.parametrize("mutation", ["invalid_json", "future", "fractional", "wrong_operation"])
def test_backup_schedule_rejects_invalid_checkpoint(
    schedule: ScheduleHarness, mutation: str
) -> None:
    payload = {
        "format": "pm-backup-scheduler/1.0.0",
        "operation": "backup",
        "last_started_epoch": NOW,
    }
    if mutation == "future":
        payload["last_started_epoch"] = NOW + 1
    elif mutation == "fractional":
        payload["last_started_epoch"] = NOW - 0.5
    elif mutation == "wrong_operation":
        payload["operation"] = "restore-test"
    path = schedule.backups / "status/scheduler-backup.json"
    path.write_text("{" if mutation == "invalid_json" else json.dumps(payload), encoding="utf-8")
    result = schedule.run()
    assert result.returncode == 65, result.stderr
    assert schedule.calls() == []
    evidence = json.loads((schedule.backups / "status/last-backup-attempt.json").read_text())
    assert evidence["state"] == "failed"


@pytest.mark.parametrize("mutation", ["future", "bad_hash", "traversal", "malformed"])
def test_backup_schedule_rejects_invalid_success_evidence(
    schedule: ScheduleHarness, mutation: str
) -> None:
    schedule.write_status("backup", age=-1 if mutation == "future" else 0)
    path = schedule.backups / "status/last-successful-backup.json"
    value = json.loads(path.read_text())
    if mutation == "bad_hash":
        value["sha256"] = "invalid"
    elif mutation == "traversal":
        value["archive"] = "../elsewhere.dump.gpg"
    path.write_text("{}" if mutation == "malformed" else json.dumps(value), encoding="utf-8")
    assert schedule.run().returncode == 65
    assert schedule.calls() == []


def test_backup_schedule_large_inventory_uses_verified_archive(schedule: ScheduleHarness) -> None:
    schedule.write_status("backup", age=60)
    for number in range(2000):
        (schedule.backups / "archives" / f"powermeter-unverified-{number:05d}.dump.gpg").touch()
    assert_ok(schedule.run())
    assert schedule.calls() == ["restore-test"]


def test_backup_schedule_lock_allows_inheritance_but_not_second_writer(
    schedule: ScheduleHarness,
) -> None:
    child = f'''source "{schedule.target}/scripts/common.sh"
source "{schedule.target}/scripts/lock.sh"
acquire_backup_lock'''
    script = f"""bash -c '{child}'
if bash -c 'unset PM_BACKUP_LOCK_FD; {child}'; then
  exit 99
else
  [[ $? == 75 ]]
fi
release_backup_lock
acquire_backup_lock
"""
    assert_ok(schedule.run(script))


@pytest.mark.parametrize("descriptor", ["unexpected", "999", "1", "1; exit 0"])
def test_backup_schedule_ignores_untrusted_lock_descriptor(
    schedule: ScheduleHarness, descriptor: str
) -> None:
    assert_ok(schedule.run(PM_BACKUP_LOCK_FD=descriptor))
    assert schedule.calls() == ["backup", "restore-test"]


def test_backup_schedule_lock_rejects_non_regular_target(schedule: ScheduleHarness) -> None:
    (schedule.backups / ".backup-writer.lock").mkdir()
    result = schedule.run()
    assert result.returncode == 65
    assert schedule.calls() == []
