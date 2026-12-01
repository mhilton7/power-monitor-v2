#!/usr/bin/env bash
set -Eeuo pipefail
source /opt/powermeter/common.sh
source /opt/powermeter/lock.sh
source /opt/powermeter/storage.sh
acquire_backup_lock

database_env
gpg_env
mkdir -p "$ARCHIVE_DIR" "$STATUS_DIR"

readonly run_id="$(date -u +'%Y%m%dT%H%M%SZ')-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
readonly started_at="$(json_now)"
temporary_dir="$(mktemp -d "${TMP_ROOT}/pm-backup.${run_id}.XXXXXX")"
readonly temporary_dir
readonly dump_hash_pipe="${temporary_dir}/dump-hash.pipe"
readonly dump_hash_path="${temporary_dir}/dump.sha256"
readonly verify_hash_pipe="${temporary_dir}/verify-hash.pipe"
readonly verify_hash_path="${temporary_dir}/verify.sha256"
readonly encrypted_name="powermeter-${run_id}.dump.gpg"
readonly encrypted_path="${ARCHIVE_DIR}/${encrypted_name}"
readonly checksum_path="${encrypted_path}.sha256"
readonly manifest_path="${encrypted_path}.manifest.json"
readonly partial_encrypted_path="${ARCHIVE_DIR}/.${encrypted_name}.partial"
readonly partial_checksum_path="${ARCHIVE_DIR}/.${encrypted_name}.sha256.partial"
readonly partial_manifest_path="${ARCHIVE_DIR}/.${encrypted_name}.manifest.json.partial"
archive_published=0
hash_pid=""

cleanup() {
  if [[ -n "$hash_pid" ]]; then
    kill "$hash_pid" 2>/dev/null || true
    wait "$hash_pid" 2>/dev/null || true
  fi
  rm -f -- "$partial_encrypted_path" "$partial_checksum_path" "$partial_manifest_path"
  if (( archive_published == 0 )); then
    rm -f -- "$encrypted_path" "$checksum_path" "$manifest_path"
  fi
  rm -rf -- "$temporary_dir"
}
trap cleanup EXIT

failure() {
  local exit_code="${1:-$?}"
  local error_code="${2:-BACKUP_PIPELINE_FAILED}"
  trap - ERR
  rm -f -- "$partial_encrypted_path" "$partial_checksum_path" "$partial_manifest_path"
  if (( archive_published == 0 )); then
    rm -f -- "$encrypted_path" "$checksum_path" "$manifest_path"
  fi
  status_write "last-backup-attempt" "$(jq -cn \
    --arg format "$BACKUP_FORMAT_VERSION" \
    --arg run_id "$run_id" \
    --arg started_at "$started_at" \
    --arg completed_at "$(json_now)" \
    --arg state "failed" \
    --arg error_code "$error_code" \
    --argjson exit_code "$exit_code" \
    '{format:$format,run_id:$run_id,started_at:$started_at,completed_at:$completed_at,state:$state,error_code:$error_code,exit_code:$exit_code}')"
  exit "$exit_code"
}
trap failure ERR
trap 'failure 130' INT
trap 'failure 143' TERM

# A custom archive's table of contents is at its start. pg_restore --list may
# finish before EOF, so drain the same descriptor afterwards: otherwise tee can
# receive SIGPIPE and the hash/GPG integrity checks would see only a prefix.
catalog_stream() {
  local result=0
  pg_restore --list >/dev/null || result=$?
  cat >/dev/null || return $?
  return "$result"
}

mapfile -t connection_args < <(pg_args)
database_version="$(psql "${connection_args[@]}" --tuples-only --no-align --command 'SHOW server_version')"
migration_revision="$(psql "${connection_args[@]}" --tuples-only --no-align --command 'SELECT version_num FROM alembic_version LIMIT 1')"
public_table_count="$(psql "${connection_args[@]}" --tuples-only --no-align \
  --command "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")"
readonly database_version migration_revision public_table_count
(( public_table_count > 0 ))
readonly retention_days="${PM_BACKUP_RETENTION_DAYS:-35}"
[[ "$retention_days" =~ ^[1-9][0-9]{0,3}$ ]] && (( retention_days <= 3650 )) || failure 65
archive_limit_kib="$(archive_output_limit_kib)" || failure "$?" BACKUP_CAPACITY_LIMIT
previous_archive=""
if [[ -f "$STATUS_DIR/last-successful-backup.json" ]]; then
  previous_archive="$(jq -er '.archive | strings' "$STATUS_DIR/last-successful-backup.json")"
fi
# Never materialize the plaintext dump in /tmp: production /tmp is a bounded
# tmpfs charged to the container's memory limit. Hash the exact pg_dump bytes as
# they flow into encryption. Explicitly wait for the hash consumer; process
# substitutions alone would silently discard its exit status.
mkfifo "$dump_hash_pipe" "$verify_hash_pipe"
sha256sum < "$dump_hash_pipe" > "$dump_hash_path" &
hash_pid=$!
pipeline_status=0
pg_dump "${connection_args[@]}" --format=custom --compress=9 --no-owner --no-privileges |
  tee "$dump_hash_pipe" |
  (ulimit -f "$archive_limit_kib" && exec gpg --batch --yes --pinentry-mode loopback \
  --passphrase-file "$PM_BACKUP_ENCRYPTION_KEY_FILE" \
  --symmetric --cipher-algo AES256 --s2k-digest-algo SHA512 --s2k-count 65011712 \
  --output "$partial_encrypted_path") || pipeline_status=$?
if (( pipeline_status != 0 )); then
  # If tee could not even open its FIFO, the reader can still be blocked in
  # open(2). Do not wait forever for an input stream that will never arrive.
  if [[ -f "$partial_encrypted_path" ]] &&
     (( $(stat -c %s -- "$partial_encrypted_path") >= archive_limit_kib * 1024 )); then
    failure "$pipeline_status" BACKUP_CAPACITY_LIMIT
  fi
  kill "$hash_pid" 2>/dev/null || true
fi
wait "$hash_pid" || pipeline_status=$?
hash_pid=""
(( pipeline_status == 0 )) || failure "$pipeline_status"
read -r plaintext_sha256 _ < "$dump_hash_path"
[[ "$plaintext_sha256" =~ ^[0-9a-f]{64}$ ]]
readonly plaintext_sha256
chmod 0640 "$partial_encrypted_path"

encrypted_sha256="$(sha256_file "$partial_encrypted_path")"
encrypted_bytes="$(stat -c %s "$partial_encrypted_path")"
readonly encrypted_sha256 encrypted_bytes
printf '%s  %s\n' "$encrypted_sha256" "$encrypted_name" > "$partial_checksum_path"
chmod 0640 "$partial_checksum_path"

sha256sum < "$verify_hash_pipe" > "$verify_hash_path" &
hash_pid=$!
pipeline_status=0
gpg --batch --quiet --pinentry-mode loopback \
  --passphrase-file "$PM_BACKUP_ENCRYPTION_KEY_FILE" \
  --decrypt "$partial_encrypted_path" |
  tee "$verify_hash_pipe" |
  catalog_stream || pipeline_status=$?
if (( pipeline_status != 0 )); then
  kill "$hash_pid" 2>/dev/null || true
fi
wait "$hash_pid" || pipeline_status=$?
hash_pid=""
(( pipeline_status == 0 )) || failure "$pipeline_status"
read -r verified_sha256 _ < "$verify_hash_path"
[[ "$verified_sha256" == "$plaintext_sha256" ]]

jq -cn \
  --arg format "$BACKUP_FORMAT_VERSION" \
  --arg run_id "$run_id" \
  --arg created_at "$started_at" \
  --arg database "$PM_DATABASE_NAME" \
  --arg archive "$encrypted_name" \
  --arg encrypted_sha256 "$encrypted_sha256" \
  --arg plaintext_sha256 "$plaintext_sha256" \
  --arg database_version "$database_version" \
  --arg migration_revision "$migration_revision" \
  --arg encryption "OpenPGP symmetric AES-256/SHA-512" \
  --arg verification "decrypt, byte-compare, pg_restore --list" \
  --argjson encrypted_bytes "$encrypted_bytes" \
  --argjson public_table_count "$public_table_count" \
  '{format:$format,run_id:$run_id,created_at:$created_at,database:$database,archive:$archive,encrypted_sha256:$encrypted_sha256,plaintext_sha256:$plaintext_sha256,encrypted_bytes:$encrypted_bytes,database_version:$database_version,migration_revision:$migration_revision,public_table_count:$public_table_count,encryption:$encryption,verification:$verification,secrets_included:false}' \
  > "$partial_manifest_path"
chmod 0640 "$partial_manifest_path"

# Publish the archive last. A power loss before this point can leave only hidden
# staging/metadata files, never a discoverable archive falsely presented as complete.
mv -f -- "$partial_checksum_path" "$checksum_path"
mv -f -- "$partial_manifest_path" "$manifest_path"
mv -f -- "$partial_encrypted_path" "$encrypted_path"
archive_published=1

readonly success_payload="$(jq -cn \
  --arg format "$BACKUP_FORMAT_VERSION" \
  --arg run_id "$run_id" \
  --arg started_at "$started_at" \
  --arg completed_at "$(json_now)" \
  --arg state "verified" \
  --arg archive "$encrypted_name" \
  --arg manifest "$(basename "$manifest_path")" \
  --arg sha256 "$encrypted_sha256" \
  --arg database_version "$database_version" \
  --arg migration_revision "$migration_revision" \
  --argjson byte_count "$encrypted_bytes" \
  --argjson public_table_count "$public_table_count" \
  '{format:$format,run_id:$run_id,started_at:$started_at,completed_at:$completed_at,state:$state,archive:$archive,manifest:$manifest,sha256:$sha256,byte_count:$byte_count,database_version:$database_version,migration_revision:$migration_revision,public_table_count:$public_table_count,verification_checks:["pg_dump completed","pg_restore catalog parsed","OpenPGP decrypt succeeded","plaintext byte hash matched"]}')"
status_write "last-backup-attempt" "$success_payload"
status_write "last-successful-backup" "$success_payload"
if ! expire_completed_backups "$retention_days" "$previous_archive" "$encrypted_name"; then
  printf 'backup archive retention failed after publishing the verified backup\n' >&2
fi
publish_archive_storage || printf 'backup archive usage is unavailable\n' >&2

printf '%s\n' "$manifest_path"
