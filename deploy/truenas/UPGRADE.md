# Upgrade PowerMeter V2 on TrueNAS

> This UI-only flow is prepared for the complete signed v0.1.0-rc.32 release
> asset set. Public rc.31 and earlier releases retain their attached
> procedures. Never mix release asset sets.

For a release at migration `20261130_0023`, use the accompanying
`STORAGE_REPAIR.md` for storage measurements, recovery headroom and dry runs.
Revisions 0021 through 0023 add rollup tracking, the live billing projection,
and a rollup provenance index. They do not purge accumulated database rows at
upgrade time.

Upgrade by replacing the complete verified YAML in the TrueNAS app editor.
Never edit one image tag/digest, accept a generic image-update suggestion, use
`latest`, or combine assets from two releases.

## Before the maintenance window

1. On Windows, download the new release into a new empty directory and perform
   the exact SHA256SUMS and GitHub-attestation verification in `INSTALLATION.md`.
2. Read its release notes, migration/security/deployment reports, firmware
   compatibility, and hardware-certification status. Require the declared
   `pm-protocol/1.0.0` and `pm-telemetry/2.0.0` pairing.
3. Retain the complete previous release, including its generated YAML,
   manifest, image digests, checksum set, and operator guides.
4. In PowerMeter **System health**, require a recent verified encrypted backup
   and isolated restore result. Preserve the backup key offline.
5. In the TrueNAS UI, create and retain a recursive, encrypted snapshot of
   `Apps/PowerMeterV2` named with the old version and UTC time. A snapshot
   supplements rather than replaces the verified logical backup.

The coordinated rc.32 release uses Alembic head `20261130_0023`. Public rc.31
used `20260829_0020`. Revision 0020 adds per-user alert-notification dismissal view
state without deleting shared alert evidence. Revision 0019 adds Settings-owned utility and billing-estimate
configuration without changing accepted telemetry, immutable History, or rate
provenance. Revision 0018 adds official-rate catalog evidence and explicit
firmware/deployment lifecycle state while preserving all prior telemetry,
History, rate, artifact, and OTA evidence. Revision 0017 adds independently accepted stateless telemetry,
server-owned current History buckets, server-managed cadence and retention,
per-sensor cutover and cumulative-energy gap evidence, billing adjustments, and
an explicit Main service billing-source designation. Revision 0016 generalizes
verified circuits into named service branches and safely designates an eligible
existing verified aggregate as Main service/home total. Revision 0015 retains structured SCE thresholds and
per-sensor OTA batches while preserving and linking every legacy deployment. No existing
home, sensor, reading, rate, release, deployment, or command is deleted. Upgrades from rc.5 or
earlier still traverse the additive fail-closed revisions. The 0008 preflight can
stop when existing immutable ingestion evidence conflicts, including a raw
reading whose sequence was also recorded as permanent loss or overlapping
permanent-loss ranges for one device. It never deletes, merges, or rewrites
that evidence automatically. It also stops if a legacy database row references
a retained original bill document; the new runtime forbids all persistent
original-bill storage, including encrypted storage, and does not silently
delete an operator's legacy file. Complete and verify the backup and snapshot
above before applying rc.26. If either preflight stops, leave the prior datasets
intact and preserve the exact failure for reviewed recovery; do not edit
evidence or delete a referenced file merely to make the migration pass.

Revision 0011 also stops before changing data if it finds duplicate natural
rate-plan identities, invalid or overlapping assignments, or inconsistent
candidate-review lifecycle evidence. On PostgreSQL it takes write locks before
those preflights and holds them through guard installation. Do not merge plans,
rewrite review provenance, or trim assignment ranges merely to continue; keep
the prior release intact and use a reviewed recovery decision.

Revision 0014 preserves immutable source revisions and published-rate
provenance while allowing an explicit administrator deletion of only an
unreviewed or rejected candidate working record. A protected review or shared
home reference stops deletion; never bypass the guard to perform cleanup.

Revision 0015 backfills each historical firmware deployment into an explicit
`legacy` batch before making that relationship required. Its downgrade removes
only the additive batch and threshold fields and preserves the original
deployment identity, state, progress, evidence, and timestamps.

Revision 0016 adds branch descriptions, purpose, explicit home-total and
non-overlap confirmation, membership timestamps, and audit evidence. It does
not rewrite immutable readings, rate versions, or firmware evidence. A home
total must contain at least two eligible sensors from the same home and cannot
silently absorb a revoked or cross-home device.

Revision 0017 does not rewrite or delete legacy readings, accepted History,
rate versions, users, firmware releases, deployments, or audit evidence. Its
downgrade refuses to run after stateless samples, stateless History, or cutover
records exist, because removing those tables would destroy accepted evidence.
Rollback therefore requires a separately verified pre-upgrade restore rather
than an in-place down migration.

Unchanged secrets are not restaged and the secrets dataset is not reshared.
Never rotate a database/application/TLS value merely to upgrade. If a future
release explicitly requires coordinated new inputs, its release-specific guide
must provide a reviewed UI/SMB procedure and compatibility evidence.

An rc.3 installation can also have a legacy `bill-rate-source-artifacts`
dataset. Rc.5, rc.6, rc.8, rc.9, rc.10, rc.11, rc.12, and rc.13 do not mount or write it, and the upgrade never deletes it.
Leave it unmounted and unshared; do not export or decrypt its contents. Its
separate retention or deletion requires an explicit operator decision outside
this upgrade rather than an automated migration.

## Apply through the TrueNAS UI

1. Schedule downtime and stop `powermeter-v2` under **Apps > Installed**.
2. Choose **Edit**, replace the entire **Custom Config** with the complete new
   digest-pinned YAML, and save. Start the app if the UI leaves it stopped.
3. Watch **Workloads/Logs**. The new image's `initialize` service must validate
   all existing inputs, atomically install its two embedded configuration
   assets, repair/verify ACLs, and exit 0. PostgreSQL must then become healthy;
   `migrate` must exit 0; the six runtime services must become healthy.
4. Stop on any initializer or migration failure. Preserve the logs and prior
   datasets; do not repeatedly redeploy, broaden permissions, or bypass a gate.

Because the initializer image/digest changes with the release, Compose creates
the new one-shot service for the upgrade. Routine runtime restarts do not rerun
it. Its operations are content-preserving for secrets and idempotent for exact
configuration/metadata.

## Prove the upgraded instance

Using the browser, Windows PowerShell HTTPS checks, PowerMeter UI, and TrueNAS
app UI, require:

- strict TLS chain and `power-monitor.home.arpa` hostname verification;
- `/healthz`, liveness, readiness, database, and PDF sandbox readiness;
- owner login and permission isolation;
- authenticated stateless PZEM telemetry, independently accepted later
  samples, server-owned History, SSE, and idempotent duplicate retry;
- unchanged historical cost provenance and current rate fixture;
- command delivery, firmware inventory, and redacted diagnostics;
- successful restarts of each long-running service without rerunning the
  initializer; and
- a new verified encrypted backup and isolated restore result.

Record old/new tags, revisions, image digests, migration revisions, snapshot,
backup/restore run IDs, UTC time, and operator. A server upgrade does not
authorize firmware OTA unless the signed manifests explicitly coordinate it.
