# Backups and restore

The backup service streams a PostgreSQL custom-format logical dump through SHA-256 hashing and OpenPGP AES-256/SHA-512 encryption with a file-mounted passphrase. Only ciphertext, its SHA-256 file, and its JSON manifest are persisted. Verification streams decrypted bytes through an independently checked hash and `pg_restore --list`; the complete stream is consumed so both the OpenPGP integrity check and plaintext hash must succeed before status becomes `verified`. Plaintext dumps are not materialized in the memory-backed `/tmp` directory. The encrypted archive is published last by an atomic same-dataset rename, so an interrupted write cannot appear under a complete archive filename.

On the configured weekly interval, the service selects the archive named in verified backup evidence, binds its exact filename/hash to the manifest, checks ciphertext and plaintext hashes, creates a fresh isolated test database, streams a serial restore with `--exit-on-error`, requires the restored stream hash, migration revision, and public-table count to equal the source manifest, and drops the test database. File existence never constitutes restore verification.

Machine-readable files in `/mnt/Apps/PowerMeterV2/backups/status` are:

- `last-backup-attempt.json`
- `last-successful-backup.json`
- `last-restore-test-attempt.json`
- `last-successful-restore-test.json`
- `archive-storage.json` with logical archive and staging bytes and free space
  visible on the archive mount, sampled at startup, hourly, and after backup

The API mounts that directory read-only and distinguishes unavailable, invalid,
failed, and verified evidence. The UI/operations check compares verified
timestamps with the configured schedule before treating evidence as current.
Backup and restore-test failures generate debounced alerts.

## Normal no-shell verification

The backup service creates an initial verified encrypted backup and isolated
restore evidence and then follows its configured schedule. In authenticated
**Settings > Backups & restore**, require both the latest successful backup and
latest successful isolated restore test to be recent for that schedule. For the
complete machine-readable evidence, open
`https://power-monitor.home.arpa:8443/api/v1/backups/status` in that same
authenticated browser session and save the response securely. Record the run
IDs, UTC timestamps, archive SHA-256, migration revision, and restored table
count. A file in the archive dataset is not, by itself, a verified backup.

Use the TrueNAS Apps UI to inspect the backup workload's typed logs and health.
Normal creation and verification do not require SSH, System Shell,
`docker exec`, or a container console. Do not open an Apps container shell as
root to run backup scripts: that can create archive/status files the configured
backup identity (`568:568`) cannot manage.

An operator-directed recovery is a separate, reviewed incident procedure. It
must restore into a new isolated database, require an explicit target-name
confirmation, validate that database, and use the release-specific cutover in
`deploy/truenas/ROLLBACK.md`. In-place restore over the production database is
refused. Do not repoint or hand-edit signed production YAML.

Keep the encryption key offline; loss makes archives unrecoverable. Ordinary
backups contain database configuration/audit metadata but no raw secret files.
Original customer bill PDFs and full OCR text are never persisted, so they
cannot enter a backup. TrueNAS encrypted snapshots/replication are
complementary, not a substitute.

Default logical retention is 35 days and is configurable. Never delete the only known-good archive during an incident.

## Restart and storage safeguards

Backup and isolated-restore cadence use separate persisted successful-evidence
timestamps. A process restart does not by itself request another full dump or
another weekly restore. Before either operation starts, its checkpoint is
atomically written to `scheduler-backup.json` or `scheduler-restore-test.json` in
the status directory. An unsuccessful or interrupted operation cannot bypass
the retry delay by restarting: retries wait the shorter of one hour and that
operation's configured interval. Invalid or future-dated scheduling evidence
fails closed rather than causing immediate repeated backups.

Scheduled and manual backup/restore operations share an exclusive kernel file
lock. The lock releases when its last holder exits, including after a forced
termination. Do not remove or replace `.backup-writer.lock` while any backup or
restore process is running.

While holding this lock, the scheduler checks abandoned hidden staging files
on startup and at most once an hour. The default `PM_BACKUP_STAGING_CLEANUP_MODE`
is `dry-run`. The backup service logs eligible file counts and logical bytes
when there is anything to review. A separately approved deployment can set
`PM_BACKUP_STAGING_CLEANUP_MODE=apply` to recheck and remove eligible files.
Cleanup is separate from completed-archive retention and does not depend on
a successful new dump. Only exact generated
`.powermeter-<UTC timestamp>-<12 hex characters>.dump.gpg[.sha256|.manifest.json].partial`
names are eligible. Both the filename timestamp and modification time must be
older than 24 hours; regular-file identity, ownership, link count, published
counterparts, and status references are checked. Symlinks, hard links, unknown
files, recent files, and protected recovery artifacts are preserved. Malformed
protection evidence aborts cleanup. `PM_BACKUP_STAGING_MIN_AGE_SECONDS` can
lengthen this grace period, but cannot shorten it below 86400 seconds.

Completed backups continue to use the configured `PM_BACKUP_RETENTION_DAYS`
(35 by default). Retention runs after the new archive and successful evidence
are published. It retains the preceding verified backup and the archive most
recently verified by isolated restore even if they exceed the age setting.
At daily cadence, budget for about 36 archives plus those protected copies
and enough room for the next archive. Failed runs do not expire recovery points.

`PM_BACKUP_MIN_FREE_BYTES` defaults to 64 MiB on the archive mount. The
encrypted output has a file-size ceiling based on the mount's available bytes
minus this reserve and a 64 KiB allowance for metadata. If configured,
`PM_BACKUP_ARCHIVE_BUDGET_BYTES` also limits the sum of existing archive-dir
logical bytes and the next archive. Zero leaves that optional cap unset.
The preflight requires room for at least the last successful archive size,
with a 1 MiB minimum. A refused preflight or a stream that reaches its limit
reports `BACKUP_CAPACITY_LIMIT` and preserves successful evidence. The cap
does not expire additional archives. If the next archive and protected copies
cannot fit, move verified recovery points to an independently budgeted backup
destination and review the configured retention or destination before retrying.

An isolated restore writes `active-restore-test.json` before creating its
generated test database. It verifies and drops that database before publishing
success. After interruption, a later test checks the exact checkpoint name,
source database and endpoint, restore-role ownership, age over 24 hours, and
lack of active connections. `PM_RESTORE_TEST_CLEANUP_MODE=dry-run` reports an
eligible target and leaves it in place. After reviewing that exact target, an
approved `apply` run rechecks and drops it without forcing disconnections.
Databases without a matching checkpoint, including manually retained recovery
targets, require separate review. `PM_RESTORE_TEST_DATABASE_BUDGET_BYTES` can
defer an isolated restore when `pg_database_size` of the source exceeds a
configured maximum. Zero leaves this optional threshold unset. Estimate the
threshold from PostgreSQL's own dataset headroom with allowance for restored
tables, indexes and WAL. The backup mount's free-space check covers only
archive writes.

ZFS snapshots can continue to reference deleted staging files. Inspect both
dataset data and snapshot usage when measuring reclamation. Staging cleanup
authority is limited to eligible files as described above.

## Service logs

API and worker application files rotate at UTC midnight or 10 MiB by default.
`PM_LOG_ARCHIVE_COUNT` keeps at most 14 new archives per service and
`PM_LOG_RETENTION_DAYS` limits their age to 90 days. The two services' active
and rotated files total up to 300 MiB with these settings. A legacy daily
archive or oversized previous active file remains available for review. To
inventory these, match only `power-meter-v2-api.jsonl.YYYY-MM-DD`,
`power-meter-v2-worker.jsonl.YYYY-MM-DD`, and the equivalent
`.jsonl.legacy.YYYYMMDDTHHMMSSffffffZ` names in the actual application log mount
and list their bytes and modification times before deciding on removal. The
same directory can contain the worker's pending-cost cursor. Keep it in place.

Compose limits stdout/stderr to five 10 MiB JSON files per container after a
release recreates the containers. This covers default PostgreSQL stderr and
gateway runtime messages. The gateway access file has its existing Caddy
settings of 25 MiB per rotation, up to 360 archives and 90 days. Inspect the
deployed Caddyfile and logging drivers before projecting those categories.
The Docker runtime log mount can account against a different dataset than
application-file logs. A host-specific PostgreSQL `logging_collector` override
would produce a separate filesystem category and must be measured separately.

Regression coverage is in `tests/test_backup_streaming.py`,
`tests/test_backup_schedule.py`, and `tests/test_backup_storage.py`. The opt-in
`tests/test_backup_streaming_integration.sh` uses isolated containers and
synthetic data to verify real encryption and restore with a small tmpfs/memory
limit. It never mounts the production database or backup dataset. Do not treat
mock-command tests or syntax checks as evidence of a successful production
restore.

## Local candidate evidence

Before publication on 2026-08-14, backup run
`20260814T034111Z-55e55c1d6d34` produced
`powermeter-20260814T034111Z-55e55c1d6d34.dump.gpg` (23,469 bytes; ciphertext
SHA-256 `24969e1a3e0321ae7253ab4f79b8bb90371d1a595a730b3676e8994a01bf2ca3`).
The image healthcheck passed. Automatic isolated restore run
`restore-20260814T034126Z-bd8d053787f1` verified PostgreSQL 17.10, migration
`20260813_0007`, 57 public tables, and five checks, then removed the temporary
database.

Operator-style restore run `restore-20260814T034411Z-4feedd8b8ab7` restored
the same archive into `pm_restore_manual_test`; a direct query recovered seeded
row `00000000-0000-0000-0000-000000000001 | Backup evidence home`. The test
database was dropped, zero `pm_restore_%` databases remained, and the exact
disposable Compose project, containers, three volumes, and network were removed.
This is local disposable evidence, not a target-TrueNAS backup/restore result.
