#!/usr/bin/env bash
# Disposable PostgreSQL + genuine OpenPGP regression test. No production mounts,
# secrets, databases, ports, networks, or application containers are accessed.
# Usage: bash tests/test_backup_streaming_integration.sh sha256:LOCAL_IMAGE_ID
# Optional: PM_STREAM_BASELINE_IMAGE=ghcr.io/...@sha256:DIGEST reproduces the old
# plaintext tmpfs failure in a separate disposable output volume first.
set -Eeuo pipefail

readonly backup_image="${1:?supply the already built repaired backup image ID or digest}"
readonly postgres_image='postgres:17.10-alpine3.23@sha256:8189a1f6e40904781fc9e2612687877791d21679866db58b1de996b31fc312e4'
readonly baseline_image="${PM_STREAM_BASELINE_IMAGE:-}"
image_is_pinned() {
  [[ "$1" =~ ^sha256:[0-9a-f]{64}$ || "$1" =~ ^[a-z0-9./_-]+@sha256:[0-9a-f]{64}$ ]]
}
image_is_pinned "$backup_image"
[[ -z "$baseline_image" ]] || image_is_pinned "$baseline_image"
docker image inspect "$backup_image" "$postgres_image" >/dev/null
[[ -z "$baseline_image" ]] || docker image inspect "$baseline_image" >/dev/null

readonly identifier="pm-stream-$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
[[ "$identifier" =~ ^pm-stream-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$ ]]
evidence_dir="$(mktemp -d "${PM_STREAM_TEST_OUTPUT_ROOT:-/tmp}/${identifier}.XXXXXX")"
readonly evidence_dir
readonly secret_path="${evidence_dir}/synthetic-test-key"
readonly network="${identifier}-network"
readonly postgres="${identifier}-postgres"
readonly database_volume="${identifier}-database"
readonly backup_volume="${identifier}-backups"
readonly baseline_volume="${identifier}-baseline"
containers=()
volumes=()
network_created=0

cleanup() {
  local result=$?
  trap - EXIT
  # Names are freshly generated, and ownership labels are rechecked before any
  # destructive cleanup. No production name, host path, or volume is accepted.
  local item
  for item in "${containers[@]}"; do
    if [[ "$(docker inspect --format '{{index .Config.Labels "pm.streaming-test"}}' "$item" 2>/dev/null)" == "$identifier" ]]; then
      docker rm --force "$item" >/dev/null || true
    fi
  done
  for item in "${volumes[@]}"; do
    if [[ "$(docker volume inspect --format '{{index .Labels "pm.streaming-test"}}' "$item" 2>/dev/null)" == "$identifier" ]]; then
      docker volume rm "$item" >/dev/null || true
    fi
  done
  if (( network_created )); then
    if [[ "$(docker network inspect --format '{{index .Labels "pm.streaming-test"}}' "$network" 2>/dev/null)" == "$identifier" ]]; then
      docker network rm "$network" >/dev/null || true
    fi
  fi
  rm -f -- "$secret_path"
  printf 'Evidence retained at: %s\n' "$evidence_dir"
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

umask 077
od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$secret_path"
# The ephemeral key is shared only with these isolated test containers. Their
# unprivileged UID 568 must be able to read its bind-mounted file.
chmod 0444 "$secret_path"
docker network create --internal --label "pm.streaming-test=$identifier" "$network" >/dev/null
network_created=1
for volume in "$database_volume" "$backup_volume" "$baseline_volume"; do
  docker volume create --label "pm.streaming-test=$identifier" "$volume" >/dev/null
  volumes+=("$volume")
done
containers+=("$postgres")
docker run --detach --name "$postgres" --label "pm.streaming-test=$identifier" \
  --network "$network" --memory=512m --memory-swap=512m \
  --mount "type=volume,source=$database_volume,target=/var/lib/postgresql/data" \
  --mount "type=bind,source=$secret_path,target=/run/secrets/test-key,readonly" \
  --env POSTGRES_DB=pm_stream_test --env POSTGRES_PASSWORD_FILE=/run/secrets/test-key \
  "$postgres_image" > "$evidence_dir/postgres-container-id.txt"
ready=0
for ((attempt=0; attempt<60; attempt++)); do
  if docker exec "$postgres" pg_isready -U postgres -d pm_stream_test >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
(( ready ))

# Synthetic incompressible payload, deliberately not sensor readings or a copy
# of the production DB. 65,536 * 1,024 bytes = 64 MiB, four times the tmpfs cap.
docker exec --interactive "$postgres" psql -X -v ON_ERROR_STOP=1 -U postgres -d pm_stream_test \
  > "$evidence_dir/fixture.log" <<'SQL'
CREATE TABLE alembic_version(version_num varchar(80) NOT NULL);
INSERT INTO alembic_version VALUES ('synthetic-streaming-regression');
CREATE TABLE stream_payload(id integer PRIMARY KEY, payload bytea NOT NULL);
INSERT INTO stream_payload
SELECT row_id, decode(string_agg(md5(row_id::text || ':' || block_id::text || ':' || random()::text), '' ORDER BY block_id), 'hex')
FROM generate_series(1, 65536) AS row_id
CROSS JOIN generate_series(1, 64) AS block_id
GROUP BY row_id;
SQL
readonly fingerprint_sql="SELECT count(*), sum(octet_length(payload)), md5(string_agg(md5(payload::text), '' ORDER BY id)) FROM stream_payload"
source_fingerprint="$(docker exec "$postgres" psql -XAt -v ON_ERROR_STOP=1 -U postgres -d pm_stream_test -c "$fingerprint_sql")"
[[ "$source_fingerprint" =~ ^65536\|67108864\|[0-9a-f]{32}$ ]]
printf '%s\n' "$source_fingerprint" > "$evidence_dir/source-fingerprint.txt"

runtime_args=(
  --label "pm.streaming-test=$identifier"
  --network "$network" --memory=256m --memory-swap=256m
  --tmpfs /tmp:rw,nosuid,nodev,size=16m,uid=568,gid=568,mode=1770
  --mount "type=bind,source=$secret_path,target=/run/secrets/test-key,readonly"
  --env "PM_DATABASE_HOST=$postgres" --env PM_DATABASE_PORT=5432
  --env PM_DATABASE_NAME=pm_stream_test --env PM_DATABASE_USER=postgres
  --env PM_DATABASE_PASSWORD_FILE=/run/secrets/test-key
  --env PM_RESTORE_DATABASE_USER=postgres
  --env PM_RESTORE_DATABASE_PASSWORD_FILE=/run/secrets/test-key
  --env PM_BACKUP_ENCRYPTION_KEY_FILE=/run/secrets/test-key
  --entrypoint /bin/bash
)
run_probe() {
  local name="$1" image="$2" volume="$3" script="$4"
  local result=0
  containers+=("$name")
  docker run --name "$name" "${runtime_args[@]}" \
    --mount "type=volume,source=$volume,target=/backups" "$image" -c "$script" \
    > "$evidence_dir/${name##"$identifier"-}.log" 2>&1 || result=$?
  docker inspect --format '{{json .State}}' "$name" > "$evidence_dir/${name##"$identifier"-}-state.json"
  return "$result"
}
if [[ -n "$baseline_image" ]]; then
  if run_probe "$identifier-baseline" "$baseline_image" "$baseline_volume" '/opt/powermeter/backup.sh'; then
    printf 'baseline unexpectedly succeeded under the intentionally small tmpfs cap\n' >&2
    exit 1
  fi
  grep -q 'No space left on device' "$evidence_dir/baseline.log"
fi

run_probe "$identifier-backup" "$backup_image" "$backup_volume" '
set -Eeuo pipefail
/opt/powermeter/backup.sh
archive="$(jq -er .archive /backups/status/last-successful-backup.json)"
bytes="$(stat -c %s "/backups/archives/$archive")"
(( bytes > 16777216 ))
printf "PM_STREAM_ARCHIVE_BYTES=%s\n" "$bytes"
printf "PM_STREAM_MEMORY_PEAK_BYTES=%s\n" "$(cat /sys/fs/cgroup/memory.peak)"
df -B1 /tmp
test -z "$(find /tmp -type f -name "*.dump" -print -quit)"
'
run_probe "$identifier-restore" "$backup_image" "$backup_volume" '
set -Eeuo pipefail
archive="$(jq -er .archive /backups/status/last-successful-backup.json)"
/opt/powermeter/restore.sh --archive "/backups/archives/$archive" --target-database restored_stream_test --confirm RESTORE-restored_stream_test
printf "PM_STREAM_MEMORY_PEAK_BYTES=%s\n" "$(cat /sys/fs/cgroup/memory.peak)"
df -B1 /tmp
'
restored_fingerprint="$(docker exec "$postgres" psql -XAt -v ON_ERROR_STOP=1 -U postgres -d restored_stream_test -c "$fingerprint_sql")"
[[ "$restored_fingerprint" == "$source_fingerprint" ]]
printf '%s\n' "$restored_fingerprint" > "$evidence_dir/restored-fingerprint.txt"
run_probe "$identifier-isolated-restore" "$backup_image" "$backup_volume" '
set -Eeuo pipefail
archive="$(jq -er .archive /backups/status/last-successful-backup.json)"
/opt/powermeter/restore.sh --archive "/backups/archives/$archive" --test-isolated
jq -e ".state == \"verified\"" /backups/status/last-successful-restore-test.json
printf "PM_STREAM_MEMORY_PEAK_BYTES=%s\n" "$(cat /sys/fs/cgroup/memory.peak)"
'
remaining_tests="$(docker exec "$postgres" psql -XAt -v ON_ERROR_STOP=1 -U postgres -d postgres -c "SELECT count(*) FROM pg_database WHERE datname LIKE 'pm_restore_test_%'")"
[[ "$remaining_tests" == 0 ]]
printf '{"status":"passed","fixture_bytes":67108864,"tmpfs_limit_bytes":16777216,"memory_limit_bytes":268435456,"fingerprint_matched":true,"isolated_restore_cleaned":true}\n' \
  | tee "$evidence_dir/result.json"
