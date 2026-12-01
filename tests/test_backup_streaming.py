"""Execute backup scripts with deterministic stream/failure probes, not production data.

The fake database/GPG commands deliberately exercise streams larger than pipe
buffers, catalog readers that stop before EOF, and errors after full output.
The release deployment smoke separately tests PostgreSQL and actual encryption.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

COMMAND_PROBE = r"""#!/usr/bin/env python3
import hashlib
import os
import pathlib
import signal
import shutil
import sys

name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
failure = os.environ.get("PM_TEST_FAILURE", "")
workspace = pathlib.Path(os.environ["PM_TEST_WORKSPACE"])

def increment(counter):
    path = workspace / counter
    value = int(path.read_text()) + 1 if path.exists() else 1
    path.write_text(str(value))
    return value

def copy(source, destination):
    shutil.copyfileobj(source, destination, length=32768)
    destination.flush()

if name == "psql":
    command = args[args.index("--command") + 1]
    with (workspace / "sql.log").open("a") as log:
        log.write(command + "\n")
    if command.startswith("SHOW"):
        print("17.10")
    elif "version_num" in command:
        print("test-revision")
    elif "count(*)" in command:
        print("2")
    elif "pg_database_size" in command:
        print(str(64 * 1024**2))
    elif command.startswith("CREATE DATABASE"):
        (workspace / "restore-db").write_text(command.split('"')[1])
    elif command.startswith("DROP DATABASE"):
        (workspace / "restore-db").unlink(missing_ok=True)
    elif "pg_get_userbyid" in command and (workspace / "restore-db").is_file():
        assert (workspace / "restore-db").read_text() in command
        print(os.environ.get("PM_TEST_RESTORE_DB_STATE", "owned"))
elif name == "pg_dump":
    assert not any(arg.startswith("--file") for arg in args), "plaintext file requested"
    with (workspace / "payload").open("rb") as source:
        copy(source, sys.stdout.buffer)
    if failure == "dump":
        sys.exit(17)
elif name == "gpg":
    assert "--passphrase-file" in args
    if "--decrypt" in args:
        assert "--output" not in args, "plaintext file requested"
        decrypt_pass = increment("decrypt-count")
        with pathlib.Path(args[-1]).open("rb") as source:
            copy(source, sys.stdout.buffer)
        if failure == "changed-restore-stream" and decrypt_pass == 3:
            sys.stdout.buffer.write(b"changed-after-validation")
        if failure == "wrong-plaintext":
            sys.stdout.buffer.write(b"wrong-plaintext")
        if failure == "decrypt" or (failure == "restore-decrypt" and decrypt_pass == 3):
            sys.exit(18)
    else:
        output = pathlib.Path(args[args.index("--output") + 1])
        with output.open("wb") as destination:
            copy(sys.stdin.buffer, destination)
        if failure == "encrypt":
            sys.exit(19)
        if failure == "terminate":
            os.kill(os.getppid(), signal.SIGTERM)
elif name == "pg_restore":
    if "--list" in args:
        # Real pg_restore catalog parsing need not consume the data section.
        assert sys.stdin.buffer.read(16), "empty archive"
        if failure == "catalog":
            sys.exit(20)
    else:
        assert "--exit-on-error" in args
        assert not any(arg.startswith("--jobs") for arg in args)
        if failure == "pause-restore":
            (workspace / "restore-paused").touch()
            signal.pause()
        digest = hashlib.sha256()
        for block in iter(lambda: sys.stdin.buffer.read(32768), b""):
            digest.update(block)
        (workspace / "restored.sha256").write_text(digest.hexdigest())
        if failure == "restore":
            sys.exit(21)
elif name == "sha256sum":
    if not args:
        hash_pass = increment("hash-count")
        if failure == "hash-early":
            sys.exit(22)
        digest = hashlib.sha256()
        for block in iter(lambda: sys.stdin.buffer.read(32768), b""):
            digest.update(block)
        print(digest.hexdigest() + "  -")
        # A complete and correct hash is not enough: its producer must succeed.
        if (failure == "hash"
            or (failure == "verify-hash" and hash_pass == 2)
            or (failure == "restore-hash" and hash_pass == 4)):
            sys.exit(22)
    else:
        os.execv(os.environ["PM_TEST_REAL_SHA256"], ["sha256sum", *args])
elif name == "tee":
    if failure == "tee":
        sys.exit(23)
    os.execv(os.environ["PM_TEST_REAL_TEE"], ["tee", *args])
else:
    raise AssertionError(name)
"""


@pytest.fixture
def stream_workspace(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    if os.name == "nt" or any(shutil.which(name) is None for name in ("bash", "jq", "flock")):
        pytest.skip("executable stream probes require Linux bash, jq, and flock")
    scripts = tmp_path / "scripts"
    commands = tmp_path / "commands"
    temporary = tmp_path / "temporary"
    for path in (scripts, commands, temporary):
        path.mkdir()
    for name in ("common.sh", "lock.sh", "storage.sh", "backup.sh", "restore.sh"):
        source = (ROOT / "backup" / name).read_text(encoding="utf-8")
        source = source.replace("/opt/powermeter/", f"{scripts}/")
        (scripts / name).write_text(source, encoding="utf-8")
    for name in ("pg_dump", "psql", "pg_restore", "gpg", "sha256sum", "tee"):
        probe = commands / name
        probe.write_text(COMMAND_PROBE, encoding="utf-8")
        probe.chmod(0o755)
    # Several MiB forces many pipe-buffer cycles without requiring a real DB.
    (tmp_path / "payload").write_bytes(bytes(range(256)) * 16384)
    (tmp_path / "secret").write_text("synthetic-stream-test-key", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{commands}:{os.environ['PATH']}",
        "TMPDIR": str(temporary),
        "PM_BACKUP_DIR": str(tmp_path / "backups"),
        "PM_DATABASE_HOST": "test.invalid",
        "PM_DATABASE_PORT": "5432",
        "PM_DATABASE_NAME": "stream_test",
        "PM_DATABASE_USER": "stream_test",
        "PM_RESTORE_DATABASE_USER": "stream_restore_test",
        "PM_DATABASE_PASSWORD_FILE": str(tmp_path / "secret"),
        "PM_RESTORE_DATABASE_PASSWORD_FILE": str(tmp_path / "secret"),
        "PM_BACKUP_ENCRYPTION_KEY_FILE": str(tmp_path / "secret"),
        "PM_TEST_WORKSPACE": str(tmp_path),
        "PM_TEST_REAL_SHA256": str(shutil.which("sha256sum")),
        "PM_TEST_REAL_TEE": str(shutil.which("tee")),
    }
    env.pop("PM_BACKUP_LOCK_FD", None)
    return tmp_path, env


def run_script(
    workspace: Path, env: dict[str, str], name: str, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["bash", str(workspace / "scripts" / name), *args],  # noqa: S607
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def archive_for(workspace: Path) -> Path:
    archives = list((workspace / "backups/archives").glob("powermeter-*.dump.gpg"))
    assert len(archives) == 1
    return archives[0]


def test_scripts_never_materialize_plaintext_dumps() -> None:
    for name in ("backup.sh", "restore.sh"):
        source = (ROOT / "backup" / name).read_text(encoding="utf-8")
        assert "database.dump" not in source
        assert "verify.dump" not in source
        assert "--decrypt --output" not in source
        assert 'wait "$hash_pid"' in source
        assert "trap 'failure 143' TERM" in source


def test_full_stream_hash_survives_early_catalog_exit(stream_workspace) -> None:
    workspace, env = stream_workspace
    result = run_script(workspace, env, "backup.sh")
    assert result.returncode == 0, result.stderr
    archive = archive_for(workspace)
    manifest = json.loads(Path(f"{archive}.manifest.json").read_text())
    expected = hashlib.sha256((workspace / "payload").read_bytes()).hexdigest()
    assert manifest["plaintext_sha256"] == expected
    assert archive.stat().st_size == (workspace / "payload").stat().st_size
    assert list((workspace / "temporary").glob("pm-backup.*")) == []
    assert list((workspace / "backups/archives").glob(".*.partial")) == []


def test_archive_budget_preserves_last_verified_backup(stream_workspace) -> None:
    workspace, env = stream_workspace
    result = run_script(workspace, env, "backup.sh")
    assert result.returncode == 0, result.stderr
    archive = archive_for(workspace)
    verified = workspace / "backups/status/last-successful-backup.json"
    evidence = verified.read_bytes()
    result = run_script(
        workspace, {**env, "PM_BACKUP_ARCHIVE_BUDGET_BYTES": "4500000"}, "backup.sh"
    )
    assert result.returncode == 75
    assert archive_for(workspace) == archive and verified.read_bytes() == evidence
    attempt = workspace / "backups/status/last-backup-attempt.json"
    assert json.loads(attempt.read_text())["error_code"] == "BACKUP_CAPACITY_LIMIT"


def test_archive_output_cannot_overrun_budget_midstream(stream_workspace) -> None:
    workspace, env = stream_workspace
    result = run_script(
        workspace, {**env, "PM_BACKUP_ARCHIVE_BUDGET_BYTES": "2100000"}, "backup.sh"
    )
    assert result.returncode != 0
    assert list((workspace / "backups/archives").iterdir()) == []
    attempt = workspace / "backups/status/last-backup-attempt.json"
    assert json.loads(attempt.read_text())["error_code"] == "BACKUP_CAPACITY_LIMIT"


def test_interrupted_restore_is_reviewed_and_retried_without_force(stream_workspace) -> None:
    workspace, env = stream_workspace
    result = run_script(workspace, env, "backup.sh")
    assert result.returncode == 0, result.stderr
    archive = archive_for(workspace)
    restore_args = ("--archive", str(archive), "--test-isolated")
    restore = subprocess.Popen(  # noqa: S603 -- fixed local fixture only
        ["bash", str(workspace / "scripts/restore.sh"), *restore_args],  # noqa: S607
        env={**env, "PM_TEST_FAILURE": "pause-restore"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not (workspace / "restore-paused").exists():
            assert restore.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
    finally:
        if restore.poll() is None:
            os.killpg(restore.pid, signal.SIGKILL)
        restore.wait(timeout=10)
    checkpoint = workspace / "backups/status/active-restore-test.json"
    value = json.loads(checkpoint.read_text())
    target = value["target_database"]
    value["started_epoch"] -= 86401
    checkpoint.write_text(json.dumps(value))
    result = run_script(workspace, env, "restore.sh", *restore_args)
    assert result.returncode == 75 and "eligible for cleanup" in result.stderr
    assert checkpoint.exists() and (workspace / "restore-db").read_text() == target
    apply = {**env, "PM_RESTORE_TEST_CLEANUP_MODE": "apply"}
    busy = run_script(
        workspace, {**apply, "PM_TEST_RESTORE_DB_STATE": "busy"}, "restore.sh", *restore_args
    )
    assert busy.returncode == 75 and checkpoint.exists()
    result = run_script(workspace, apply, "restore.sh", *restore_args)
    assert result.returncode == 0, result.stderr
    assert not checkpoint.exists() and not (workspace / "restore-db").exists()
    commands = (workspace / "sql.log").read_text()
    assert f'DROP DATABASE "{target}"' in commands
    assert "FORCE" not in commands


@pytest.mark.parametrize(
    "failure",
    [
        "dump",
        "encrypt",
        "decrypt",
        "catalog",
        "hash",
        "hash-early",
        "verify-hash",
        "tee",
        "wrong-plaintext",
        "terminate",
    ],
)
def test_backup_stream_failure_never_publishes(stream_workspace, failure: str) -> None:
    workspace, env = stream_workspace
    env["PM_TEST_FAILURE"] = failure
    result = run_script(workspace, env, "backup.sh")
    assert result.returncode != 0
    assert list((workspace / "backups/archives").iterdir()) == []
    assert list((workspace / "temporary").glob("pm-backup.*")) == []
    status = json.loads((workspace / "backups/status/last-backup-attempt.json").read_text())
    assert status["state"] == "failed"
    assert not (workspace / "backups/status/last-successful-backup.json").exists()


def test_failed_backup_preserves_previous_verified_archive(stream_workspace) -> None:
    workspace, env = stream_workspace
    assert run_script(workspace, env, "backup.sh").returncode == 0
    archive = archive_for(workspace)
    original_bytes = archive.read_bytes()
    success_path = workspace / "backups/status/last-successful-backup.json"
    original_status = success_path.read_bytes()
    env["PM_TEST_FAILURE"] = "decrypt"
    result = run_script(workspace, env, "backup.sh")
    assert result.returncode != 0
    assert archive_for(workspace) == archive
    assert archive.read_bytes() == original_bytes
    assert success_path.read_bytes() == original_status
    assert list((workspace / "backups/archives").glob(".*.partial")) == []


def test_restore_stream_verifies_actual_restored_bytes(stream_workspace) -> None:
    workspace, env = stream_workspace
    assert run_script(workspace, env, "backup.sh").returncode == 0
    archive = archive_for(workspace)
    result = run_script(workspace, env, "restore.sh", "--archive", str(archive), "--test-isolated")
    assert result.returncode == 0, result.stderr
    manifest = json.loads(Path(f"{archive}.manifest.json").read_text())
    assert (workspace / "restored.sha256").read_text() == manifest["plaintext_sha256"]
    status = json.loads(
        (workspace / "backups/status/last-successful-restore-test.json").read_text()
    )
    assert status["state"] == "verified"
    assert 'DROP DATABASE IF EXISTS "pm_restore_test_' in (workspace / "sql.log").read_text()
    assert list((workspace / "temporary").glob("pm-restore.*")) == []


@pytest.mark.parametrize(
    "failure", ["restore", "restore-decrypt", "restore-hash", "changed-restore-stream"]
)
def test_restore_stream_failures_are_not_reported_verified(stream_workspace, failure: str) -> None:
    workspace, env = stream_workspace
    assert run_script(workspace, env, "backup.sh").returncode == 0
    archive = archive_for(workspace)
    env["PM_TEST_FAILURE"] = failure
    result = run_script(workspace, env, "restore.sh", "--archive", str(archive), "--test-isolated")
    assert result.returncode != 0
    assert not (workspace / "backups/status/last-successful-restore-test.json").exists()
    status = json.loads((workspace / "backups/status/last-restore-test-attempt.json").read_text())
    assert status["state"] == "failed"
    assert 'DROP DATABASE IF EXISTS "pm_restore_test_' in (workspace / "sql.log").read_text()
    assert list((workspace / "temporary").glob("pm-restore.*")) == []
