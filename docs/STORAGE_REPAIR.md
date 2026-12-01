# PowerMeter V2 storage repair

## Deployment evidence

The signed RC31 baseline is commit
`6f1903860a4af0b333bb0f2bcd244b1f5cad90f0`. Its published assets pin PostgreSQL
17.10 and Alembic `20260829_0020`. The measurements below use disposable
PostgreSQL databases and synthetic records. Confirm the installed image,
database revision, quotas, allocated space, WAL, snapshots, and backup sizes
in the target TrueNAS installation before projecting its growth or cleanup.

## Causes and measurements

Full logical backups repackage the accumulated database. The backup scheduling
work now persists cadence and coordinates concurrent invocations. The storage
repair adds streaming bounds, headroom checks, verified-copy protection, status
reporting, and explicit dry-run handling for abandoned staging and test restores.

The largest reproduced source of avoidable PostgreSQL growth was
`worker/app/jobs.py::update_rollups` in the original revision. Every completed pass
reinserted provenance and rewrote its rollups for up to 40 days of unchanged input.
The replacement in `worker/app/rollups.py` consumes durable, coalesced dirty hours and
a bounded rebuild cursor. It compares full source identity and the algorithm before
allocating a provenance row. Completeness uses observed duration across supported
History intervals. Source updates and dirty events commit together. A concurrent
correction leaves its new queue revision pending. The bounded operator rebuild can
reprocess whole UTC hours for one device over up to 40 days.

`run_jobs` also inserted a database success event per home on every successful pass.
The worker uses its latest health status and hourly operational summaries. Errors
and recovery transitions remain observable. `calculate_billing_estimates` created
immutable revisions when the clock moved a minute with identical price evidence.
One reusable selection per scope now carries live data completeness and scope end.
New input, assignment, rate, coverage corrections, fixed charges, and billing-cycle
changes can still produce immutable revisions and exact money.

The existing derived History deletion omitted historical interval costs and could
fail an entire worker transaction. It now runs in a separate worker-lease transaction
with a 250-row ceiling, a 500 ms lock wait, 3 s statement limit, and 6 s total work
limit. The worker retries in five minutes. An interval must end strictly before the
configured home cutoff and have a last receipt older than 24 hours. Eligibility is
limited to finalized stateless derivatives. Any current or historical cost, pending
dirty hour, or rebuild coverage protects it. Raw samples and billing evidence retain
their existing policy. Missing receipt time also protects the interval. Old derived
deletions already allowed by the home's policy continue at the bounded rate.

### Repeatable before and after

The same Docker-pinned PostgreSQL 17.10, worker role, one synthetic home, two devices,
34,560 five-second sample rows, 2,880 minute rows, 48 populated hours, four warmup passes
and 100 unchanged work passes were used for both revisions. The fixture supplies one
energy-bearing interval per hour and intentionally leaves pricing out of this run.
Run elapsed time excludes the scheduler sleep. WAL is the local cluster's insert LSN
delta, which includes PostgreSQL housekeeping. Allocated relation bytes are page
measurements with indexes reported separately.

| Metric over 100 unchanged passes | rc.31 source | Repaired |
| --- | ---: | ---: |
| Calculation runs inserted | 4,800 | 0 |
| Rollup rows updated | 4,800 | 0 |
| Worker success rows inserted | 100 | 0 |
| Calculation-run heap and index allocation increase | 835,584 B | 0 B |
| Rollup heap and index allocation increase | 24,576 B | 0 B |
| Success-log heap and index allocation increase | 40,960 B | 0 B |
| Whole-database allocation change | +942,080 B | −103,588 B |
| Cluster WAL generated | 3,227,832 B | 531,736 B |
| Median completed pass | 239 ms | 137 ms |

The repaired measurement included 8 KiB auxiliary allocation on each seeded source
relation and unrelated database page-size movement. It performed zero inserts or
updates on those tables. Treat the database size decrease as local housekeeping
variance.

The separate priced fixture used 12 initial intervals, one full-account device and
400 passes at a 15-second cadence across 100 distinct minutes. Clock-only estimate
inserts fell from 100 to zero, and associated cost-run inserts fell from 100 to zero.
The repaired database reused one selection row with 100 HOT updates. The three
affected billing relations grew 122,880 B before and zero bytes after. WAL was
180,360 B before and 13,960 B after. Three subsequently priced new intervals still
produced three estimate revisions and six cost-run records on both versions.

The application log burst test wrote the same 32,000 lines with a test policy of
512 KiB and three archives. Retained bytes fell from 6,464,000 to 1,746,290 and the
largest file fell from 6,464,000 to 524,190 bytes. A real backup test streamed and
restored a 64 MiB incompressible PostgreSQL fixture with a 16 MiB tmpfs and a 256 MiB
container memory cap. The restored fingerprint matched and the temporary test
database disappeared.

Reproduce the unpriced comparison in two freshly migrated local databases with
`pm_storage_*` names, the production role split, and the pinned PostgreSQL image.
Set `PM_DATABASE_URL` to the local `pm_migrator` connection for migration, and then to
the corresponding `pm_worker` connection for measurement. Run the old migration from
the detached checkout and the new migration from the working checkout.

```powershell
git worktree add --detach <baseline-folder> 6f1903860a4af0b333bb0f2bcd244b1f5cad90f0
python -m alembic -c backend/alembic.ini upgrade head
python scripts/measure_storage_growth.py --source <baseline-folder> --passes 100
python scripts/measure_storage_growth.py --source . --passes 100
```

Use a dedicated idle lab cluster for the WAL comparison. The script requires an
empty migrated database, a loopback host and the worker role. Run PostgreSQL
regressions with `PM_REQUIRE_POSTGRES_TESTS=1` and the explicitly scoped disposable test
API and migrator URLs, as in CI.

### Verification commands

```sh
python -m pytest -q --tb=short
python -m pytest -q backend/tests/test_storage_maintenance.py backend/tests/test_hourly_rollups.py tests/test_release_tools.py
python -m pytest -q tests/test_backup_schedule.py tests/test_backup_storage.py tests/test_backup_streaming.py
bash tests/test_backup_streaming_integration.sh
python -m ruff check backend worker tests scripts deploy/truenas/initialize_host.py
python -m ruff format --check backend/app backend/tests worker tests scripts deploy/truenas/initialize_host.py
python -m mypy backend worker
python scripts/validate_release.py --root <clean-source-copy>
git diff --check
```

The storage-repair source before the RC32 release-identity bump passed 499
PostgreSQL tests with 93 skips on Windows. The Linux backup
suite separately passed 86 tests, including Windows skips. The frontend lint,
typecheck, production build and 134 unit tests passed. The selected browser suite
passed 33 across Chromium, Firefox and WebKit with 12 conditional skips. API,
frontend and backup images built locally. Read-only API and worker containers
became ready against the migrated disposable PostgreSQL, and the worker published
its storage sample. The GitHub-hosted release smoke and production checks require
the separately signed release.

## Ongoing storage budget

These decimal GB estimates use the repaired fixture's allocated heap and indexes,
per continuously reporting device. They exclude ZFS compression, snapshots, WAL,
backups, rates, audit evidence, and filesystem overhead. For a different cadence,
use measured bytes per row × accepted records per day × days × devices.

| Category | Policy and exceptions | Lab projection or bound |
| --- | --- | --- |
| Authenticated stateless samples | Keep all. Five-second fixture, 619 B/sample including indexes. Replay and correction evidence remains intact. | 10.70 MB/day, 0.321 GB/30 days, 3.91 GB/year/device |
| Stateless derived History | Existing home setting, typically 365 days at one-minute buckets. Bounded cleanup excludes protected and late-received rows. Historically priced rows can accumulate. | 0.78 MB/day, 0.023 GB/30 days, 0.284 GB/year/device at 540 B/row |
| Rollup provenance and summaries | New input revisions and rebuilds only. Explicit cleanup targets old unreferenced `rollup-v1` runs. | Depends on finalized intervals per hour and true changes. Zero writes for 100 unchanged passes. |
| Billing and interval cost evidence | Preserve immutable revisions. Live clock-only updates reuse one selection row per scope. | Up to about 0.65 GB/year/scope for one genuine estimate/run pair every minute at the small fixture's allocated cost, plus actual interval cost records. |
| Database operational logs | Idle success inserts stopped. Explicit seven-day minimum age for the old exact success signature. Other audit and error evidence remains. | Zero routine cycle-success rows. |
| File and container logs | New API/worker files up to 10 MiB each and 14 archives per service, max 90 days. Runtime 10 MiB × 5 per service. Existing gateway access rotation 25 MiB, 360 archives and 90 days. | Up to 300 MiB for new API and worker files and about 50 MiB/runtime container. Legacy files remain available for review. |
| Backups and restore work | Preserve current 35-day age default, prior verified archive and latest isolated-restore archive. Daily schedule. Bounded headroom, optional archive and restore byte budgets. | Typically budget for roughly 36 full archives, protected exceptions, one new archive, and separate PostgreSQL restore/WAL headroom. |

At the sampled cadence, start the input-driven estimate at about 0.34 GB/month or
4.19 GB/year per device for raw and derived rows combined. Keep a separate forecast
for changing cost evidence and backups. To reduce future backup footprint, use an
independently budgeted destination with checksum, decryption and isolated restore
verification. Raw archival requires a separate retention decision and a verified
retrieval path for exports, exact pricing, gap anchors and replay identities. An
hourly aggregate lacks the detail needed for that contract.

## Collect current TrueNAS evidence

First record release/migration identities in **PowerMeter → Settings → Diagnostics**
and the app's image tags and digests in **TrueNAS → Apps → Installed → power-meter-v2**.
Compare **Datasets → Apps → PowerMeterV2** and its children and parent. Repeat at the
same interval with unchanged settings. Record app dataset and parent limit, current
free, snapshot use and active backup status. A storage status sample identifies only
the visible mounts. TrueNAS supplies the quota and snapshot figures.

The following read-only commands are optional for a one-off investigation in the
TrueNAS shell. Use the actual verified container and dataset names, especially on a
renamed installation. Avoid a recursive walk of PostgreSQL data at peak load.

```sh
sudo docker ps --filter label=com.docker.compose.service=postgres --format '{{.Names}} {{.Image}}'
sudo docker ps --filter label=com.docker.compose.service=worker --format '{{.Names}} {{.Image}}'
pg=ix-power-meter-v2-postgres-1
worker=ix-power-meter-v2-worker-1
sudo docker inspect --format '{{range .Mounts}}{{println .Destination .Source .RW}}{{end}}{{.HostConfig.LogConfig.Type}} {{json .HostConfig.LogConfig.Config}} {{.LogPath}}' "$pg" "$worker"
sudo zfs list -p -r -o name,mountpoint,used,avail,refer,logicalused,usedbysnapshots,usedbydataset,usedbychildren,usedbyrefreservation Apps/PowerMeterV2
sudo zfs get -p -o name,property,value,source quota,refquota,reservation,refreservation Apps Apps/PowerMeterV2
sudo zpool list -p Apps
sudo du -x -B1 -d1 /mnt/Apps/PowerMeterV2/backups/archives /mnt/Apps/PowerMeterV2/logs/application /mnt/Apps/PowerMeterV2/logs/gateway
sudo docker exec -i "$pg" psql -X -w -U pm_migrator -d powermeter -v ON_ERROR_STOP=1 -P pager=off <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SET LOCAL lock_timeout = '500ms';
SELECT current_database(), current_setting('server_version'),
       pg_database_size(current_database()), pg_current_wal_insert_lsn(), now();
SELECT version_num FROM alembic_version;
SELECT s.relname, pg_relation_size(s.relid) AS heap_bytes,
       pg_total_relation_size(NULLIF(c.reltoastrelid, 0)) AS toast_bytes,
       pg_indexes_size(s.relid) AS index_bytes,
       pg_total_relation_size(s.relid) AS total_bytes,
       n_live_tup, n_dead_tup, n_tup_ins, n_tup_upd, n_tup_del, last_autovacuum, last_vacuum
FROM pg_stat_user_tables AS s JOIN pg_class AS c ON c.oid = s.relid
ORDER BY total_bytes DESC LIMIT 20;
SELECT pid, backend_type, state, age(backend_xmin), now() - xact_start AS transaction_age,
       wait_event_type, wait_event, pg_blocking_pids(pid)
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND xact_start IS NOT NULL
ORDER BY xact_start LIMIT 15;
SELECT slot_name, slot_type, active, wal_status,
       pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) AS retained_wal_bytes
FROM pg_replication_slots;
SELECT archived_count, failed_count, last_failed_time FROM pg_stat_archiver;
SHOW archive_mode;
SHOW max_wal_size;
SHOW logging_collector;
SELECT datname FROM pg_database WHERE datname LIKE 'pm_restore_test_%';
COMMIT;
SQL
```

Use `du -x -B1` on the verified `pg_wal` path and on the inspected Docker log
directory if the host account has read access. Current WAL inventory is distinct
from the difference between two WAL LSN observations. An observation requiring
more permissions remains unavailable until the operator can verify it. Use
`pg_wal_lsn_diff(end_lsn, begin_lsn)` for the observed generation interval. Settings
and Diagnostics show recent worker samples, application files, archive and staging
bytes, visible mount headroom, and the last derived-history maintenance result.

`PM_STORAGE_WARNING_FREE_BYTES` and `PM_STORAGE_CRITICAL_FREE_BYTES` default to
2 GiB and 512 MiB on the visible mounts. Critical pressure pauses optional
historical rollup rebuilds and derived History maintenance. Live dirty hours,
ingestion and audit history continue through their normal paths. Backups and
isolated restores apply their own destination and PostgreSQL budget controls.

## Explicit disposable database cleanup

Run the command from the upgraded worker container using its configured connection.
Start with a verified backup and isolated recovery result on a destination with
available capacity. Retain the matching backup key, manifest, previous signed YAML,
and a pre-cleanup snapshot when the dataset has room for the changed blocks.
The command defaults to a read-only transaction and checks all incoming PostgreSQL
foreign keys for the selected table. Apply binds the dry-run token to the database,
role, server start, schema revision, category, UTC cutoff and batch size.

```sh
# Set and retain one reviewed absolute UTC cutoff at least seven days old.
cutoff=$(date -u -d '7 days ago' +%Y-%m-%dT%H:%M:%SZ)
sudo docker exec "$worker" python -m worker.app.storage_cleanup orphan-rollups --cutoff "$cutoff" --limit 250
sudo docker exec "$worker" python -m worker.app.storage_cleanup worker-success-logs --cutoff "$cutoff" --limit 250
```

- `orphan-rollups` requires `rollup-v1`, succeeded, both timestamps before
  the cutoff, both sequence fields null and no rollup reference. Current,
  invalidated but retained, in-flight, newer, and other algorithm records are
  guarded. The source review located a single rollup foreign key and no other
  consumers of superseded orphan provenance. An unexpected deployed reference
  aborts the command.
- `worker-success-logs` requires the old exact completed-cycle info signature,
  a home, no correlation/device/command/sync identifiers, details identifying a
  successful worker cycle and creation before the cutoff. Error, audit, ingestion,
  and other operational categories remain outside the allowlist.

Review identity and both counts. The protected count describes the screened
candidate class. The returned relation allocation and estimated share are rough
database estimates. If a ten-second dry-run query times out, use an earlier cutoff
or an isolated restored copy to estimate total scale. Keep the production dry run
and approval scoped to an exact category/cutoff/batch with measured headroom.

Only after separate approval, run one batch with the exact pre-reviewed arguments
and that dry-run's token. Repeat with a new review after a server restart or any
parameter change. Recheck the dry run between groups of batches and stop at the
approved total or at zero rows. Each invocation commits once, with an upper limit
of 1,000 rows and a short lock timeout. If the worker lease is active, retry later.

```sh
sudo docker exec "$worker" python -m worker.app.storage_cleanup orphan-rollups --cutoff "$cutoff" --limit 250 --apply --expect-token "$reviewed_orphan_token"
sudo docker exec "$worker" python -m worker.app.storage_cleanup worker-success-logs --cutoff "$cutoff" --limit 250 --apply --expect-token "$reviewed_log_token"
```

The disposable PostgreSQL test surfaced two eligible runs and one referenced
protected run. A held lease refused apply. A rolled-back batch left both orphans
eligible. Committed results were one, one, then zero rows. The log dry run reported
one eligible info row and one protected warning. Apply removed the info row only.

The populated PostgreSQL 17.10 upgrade preserved 34,560 raw samples, 2,880 normalized
intervals, 4,992 calculation runs, 48 rollups and their aggregate energy, and 104
existing logs through head `20261130_0023`. A separate billing fixture preserved
104 existing immutable estimates and their total, then verified PostgreSQL
dump/restore with one new-format estimate and its live projection.

## PostgreSQL reuse and TrueNAS recovery

Deleted tuples and index space become reusable after normal vacuum. Check
autovacuum history, old transactions and WAL retention before considering a
manual normal vacuum. If necessary and the machine has working headroom, run a
targeted `VACUUM (ANALYZE, TRUNCATE FALSE) calculation_runs, application_logs;` as
the owner outside a transaction. Compare the same relation sizes and dataset
properties over time. Standard vacuum generally does not return filesystem
blocks. A PostgreSQL rewrite requires measured working space and an exclusive
lock. ZFS snapshots can still retain the old blocks after a rewrite or file
deletion. Plan any rewrite, snapshot change, or replication-slot change as a
separate approved operation. [PostgreSQL 17 vacuum](https://www.postgresql.org/docs/17/routine-vacuuming.html)
[PostgreSQL 17 WAL](https://www.postgresql.org/docs/17/runtime-config-wal.html)
[OpenZFS dataset properties](https://openzfs.github.io/openzfs-docs/man/master/7/zfsprops.7.html)

In the disposable populated upgrade, clearing 1,000 eligible synthetic rows in
one reviewed batch changed the count from 5,992 to 4,992. The relation remained
1,196,032 bytes after the deletion and after ordinary vacuum. No filesystem
reclamation was observed in that test.

Committed deletions require recovery from a verified pre-cleanup copy. Restore into
an isolated database, verify the exact target rows and their references, and
prepare a reviewed selective recovery or validated cutover. A code rollback alone
cannot recover rows. For an upgrade rollback, test the previous complete release
and a matching pre-upgrade copy in isolation. Preserve the live post-upgrade
database and newly accepted sensor evidence. Use the attached rollback guide for
any approved cutover.

## Upgrade through the existing release process

On Windows, download the complete signed RC32 asset set, verify `SHA256SUMS`
and attestations per `INSTALLATION.md`, and preserve the previous complete
release.
Confirm an isolated restore and available database, WAL, and backup space before
starting. Record a pre-upgrade snapshot when space permits. Use the existing SMB
staging workflow for any release files the signed guide requires. Existing secrets
and sensor firmware remain on their current workflow.

In TrueNAS, stop **power-meter-v2**, open **Edit**, and replace **Custom Config**
with the entire digest-pinned YAML from that release. Start the application.
Verify the initializer and migration exit successfully and confirm database head
`20261130_0023`. Check HTTPS readiness, sensor receipt, History/export, live pricing,
alerts, and a new verified backup and isolated restore. Confirm Settings displays
storage and compare two samples under equivalent workloads. Cleanup remains
a separately reviewed operation. Follow `UPGRADE.md` and `BACKUPS_AND_RESTORE.md`
from the same release.

## Implementation map

| Area | Main files |
| --- | --- |
| Incremental hourly rollups | `worker/app/rollups.py`, `backend/app/rollup_queue_schema.py`, revision 0021 |
| Billing projection | `worker/app/jobs.py`, `backend/app/routes/billing.py`, revision 0022 |
| Maintenance and safe cleanup | `backend/app/services/stateless_telemetry.py`, `worker/app/lease.py`, `worker/app/storage_cleanup.py`, revision 0023 |
| Operational limits and health | `backend/app/logging_config.py`, `worker/app/main.py`, `backend/app/services/storage_status.py`, `backend/app/routes/system.py`, Settings UI |
| Backup scheduling, capacity and recovery | `backup/entrypoint.sh`, `backup/backup.sh`, `backup/restore.sh`, `backup/lock.sh`, `backup/schedule.sh`, `backup/storage.sh` |
| Versioning and deployment | Compose, TrueNAS template, release renderer and CI. Exact Alpine runtime package pins were refreshed where old versions blocked the local API, frontend, gateway, and backup image builds. |
