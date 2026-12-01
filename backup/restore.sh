#!/usr/bin/env bash
set -Eeuo pipefail
source /opt/powermeter/common.sh
source /opt/powermeter/lock.sh
acquire_backup_lock

usage() {
  printf 'Usage: restore.sh --archive PATH [--test-isolated | --target-database NAME --confirm RESTORE-NAME]\n' >&2
}

archive=""
mode=""
target_database=""
confirmation=""
while (($#)); do
  case "$1" in
    --archive) archive="${2:-}"; shift 2 ;;
    --test-isolated) mode="test"; shift ;;
    --target-database) target_database="${2:-}"; shift 2 ;;
    --confirm) confirmation="${2:-}"; shift 2 ;;
    *) usage; exit 64 ;;
  esac
done

database_env
gpg_env
require_file "$archive"
archive="$(realpath -e -- "$archive")"
readonly archive_directory="$(realpath -e -- "$ARCHIVE_DIR")"
[[ "$archive" == "$archive_directory"/* ]] || {
  printf 'archive must resolve inside %s\n' "$ARCHIVE_DIR" >&2
  exit 65
}
readonly archive_name="$(basename "$archive")"
[[ "$archive_name" =~ ^powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.dump\.gpg$ ]] || {
  printf 'archive filename is not a PowerMeter V2 backup artifact\n' >&2
  exit 65
}
readonly checksum_path="${archive}.sha256"
readonly manifest_path="${archive}.manifest.json"
require_file "$checksum_path"
require_file "$manifest_path"

readonly run_id="restore-$(date -u +'%Y%m%dT%H%M%SZ')-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
readonly started_at="$(json_now)"
temporary_dir="$(mktemp -d "${TMP_ROOT}/pm-restore.${run_id}.XXXXXX")"
readonly temporary_dir
readonly hash_pipe="${temporary_dir}/plaintext-hash.pipe"
readonly hash_path="${temporary_dir}/plaintext.sha256"
hash_pid=""

cleanup() {
  if [[ -n "$hash_pid" ]]; then
    kill "$hash_pid" 2>/dev/null || true
    wait "$hash_pid" 2>/dev/null || true
  fi
  rm -rf -- "$temporary_dir"
}
trap cleanup EXIT

failure() {
  local exit_code="${1:-$?}"
  local error_code="${2:-RESTORE_VERIFICATION_FAILED}"
  trap - ERR
  if [[ "$mode" == "test" ]]; then
    status_write "last-restore-test-attempt" "$(jq -cn \
      --arg format "$BACKUP_FORMAT_VERSION" --arg run_id "$run_id" \
      --arg started_at "$started_at" --arg completed_at "$(json_now)" \
      --arg state "failed" --arg error_code "$error_code" \
      --argjson exit_code "$exit_code" \
      '{format:$format,run_id:$run_id,started_at:$started_at,completed_at:$completed_at,state:$state,error_code:$error_code,exit_code:$exit_code}')"
  fi
  exit "$exit_code"
}
trap failure ERR
trap 'failure 130' INT
trap 'failure 143' TERM

restore_command() {
  psql --host "$PM_DATABASE_HOST" --port "$PM_DATABASE_PORT" \
    --username "$PM_RESTORE_DATABASE_USER" --dbname "$maintenance_db" \
    --set=ON_ERROR_STOP=1 --tuples-only --no-align --command "$1"
}

clear_interrupted_test() {
  local previous started state now
  [[ -e "$restore_checkpoint" || -L "$restore_checkpoint" ]] || return 0
  [[ -f "$restore_checkpoint" && ! -L "$restore_checkpoint" && -O "$restore_checkpoint" ]] || return 65
  previous="$(jq -er --arg db "$PM_DATABASE_NAME" --arg host "$PM_DATABASE_HOST" \
    --arg port "$PM_DATABASE_PORT" --arg user "$PM_RESTORE_DATABASE_USER" \
    'select(.format == "pm-restore-test/1.0.0" and .source_database == $db and
      .database_host == $host and .database_port == $port and .restore_user == $user) | .target_database' \
    "$restore_checkpoint")" || return 65
  [[ "$previous" =~ ^pm_restore_test_restore_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{12}$ &&
     "$previous" != "$PM_DATABASE_NAME" && "$previous" != "$maintenance_db" ]] || return 65
  started="$(jq -er '.started_epoch | tostring' "$restore_checkpoint")" || return 65
  [[ "$started" =~ ^[1-9][0-9]{8,11}$ ]] || return 65
  now="$(date +%s)" || return 65
  (( now >= started )) || return 65
  state="$(restore_command "SELECT CASE WHEN pg_get_userbyid(datdba) <> current_user THEN 'foreign'
    WHEN EXISTS (SELECT FROM pg_stat_activity WHERE datid = pg_database.oid) THEN 'busy'
    ELSE 'owned' END FROM pg_database WHERE datname = '$previous'")" || return 65
  if [[ -n "$state" ]]; then
    [[ "$state" == owned ]] && (( now - started > 86400 )) || return 75
    printf 'interrupted restore test is eligible for cleanup: %s (%s)\n' "$previous" "$restore_cleanup_mode" >&2
    [[ "$restore_cleanup_mode" == apply ]] || return 75
    # No FORCE: a new connection, prepared transaction, or slot can prevent
    # deletion. The checkpoint remains intact on failure for another review.
    restore_command "DROP DATABASE \"${previous}\"" >/dev/null || return 75
  fi
  rm -- "$restore_checkpoint" || return "$?"
}

drop_test_database() {
  restore_command "DROP DATABASE IF EXISTS \"${target_database}\"" >/dev/null &&
    rm -- "$restore_checkpoint"
}

catalog_stream() {
  local result=0
  pg_restore --list >/dev/null || result=$?
  # The catalog reader can stop at the TOC. Consume the complete stream so the
  # SHA-256 consumer and GPG's final integrity check cannot validate a prefix.
  cat >/dev/null || return $?
  return "$result"
}

read -r declared_sha256 declared_name extra < "$checksum_path"
[[ -z "${extra:-}" && "$declared_sha256" =~ ^[0-9a-f]{64}$ && "$declared_name" == "$archive_name" ]]
archive_sha256="$(sha256_file "$archive")"
readonly archive_sha256
[[ "$archive_sha256" == "$declared_sha256" ]]
jq -e --arg format "$BACKUP_FORMAT_VERSION" --arg archive "$archive_name" \
  --arg encrypted_sha256 "$archive_sha256" --arg database "$PM_DATABASE_NAME" \
  '.format == $format and .archive == $archive and .encrypted_sha256 == $encrypted_sha256 and .database == $database and (.plaintext_sha256 | test("^[0-9a-f]{64}$")) and (.migration_revision | type == "string" and length > 0) and (.public_table_count | type == "number" and . > 0)' \
  "$manifest_path" >/dev/null
mkfifo "$hash_pipe"
sha256sum < "$hash_pipe" > "$hash_path" &
hash_pid=$!
pipeline_status=0
gpg --batch --quiet --pinentry-mode loopback \
  --passphrase-file "$PM_BACKUP_ENCRYPTION_KEY_FILE" \
  --decrypt "$archive" |
  tee "$hash_pipe" |
  catalog_stream || pipeline_status=$?
if (( pipeline_status != 0 )); then
  kill "$hash_pid" 2>/dev/null || true
fi
wait "$hash_pid" || pipeline_status=$?
hash_pid=""
(( pipeline_status == 0 )) || failure "$pipeline_status"
read -r plaintext_sha256 _ < "$hash_path"
expected_plaintext_sha256="$(jq -er '.plaintext_sha256' "$manifest_path")"
readonly expected_plaintext_sha256
[[ "$plaintext_sha256" == "$expected_plaintext_sha256" ]]

if [[ "$mode" == "test" ]]; then
  target_database="pm_restore_test_${run_id//[^a-zA-Z0-9]/_}"
elif [[ -n "$target_database" && "$confirmation" == "RESTORE-${target_database}" ]]; then
  [[ "$target_database" =~ ^[a-z][a-z0-9_]{2,62}$ ]] || {
    printf 'target database must match ^[a-z][a-z0-9_]{2,62}$\n' >&2
    exit 64
  }
  [[ "$target_database" != "$PM_DATABASE_NAME" ]] || {
    printf 'in-place production restore is refused; use a new database and cut over after validation\n' >&2
    exit 66
  }
else
  usage
  exit 64
fi

readonly maintenance_db="${PM_MAINTENANCE_DATABASE:-postgres}"
readonly restore_checkpoint="${STATUS_DIR}/active-restore-test.json"
readonly restore_cleanup_mode="${PM_RESTORE_TEST_CLEANUP_MODE:-dry-run}"
if [[ "$mode" == "test" ]]; then
  [[ "$restore_cleanup_mode" == dry-run || "$restore_cleanup_mode" == apply ]] || failure 65
  readonly database_budget="${PM_RESTORE_TEST_DATABASE_BUDGET_BYTES:-0}"
  [[ "$database_budget" =~ ^(0|[1-9][0-9]{0,14})$ ]] || failure 65
  if (( database_budget > 0 )); then
    mapfile -t connection_args < <(pg_args)
    source_bytes="$(psql "${connection_args[@]}" --set=ON_ERROR_STOP=1 --tuples-only --no-align \
      --command 'SELECT pg_database_size(current_database())')"
    [[ "$source_bytes" =~ ^[0-9]{1,18}$ ]] || failure 65
    if (( source_bytes > database_budget )); then
      printf 'restore test deferred: source database is %s bytes, exceeding configured limit %s bytes\n' \
        "$source_bytes" "$database_budget" >&2
      failure 75 RESTORE_TEST_CAPACITY_LIMIT
    fi
  fi
fi
restore_database_env
if [[ "$mode" == "test" ]]; then
  clear_interrupted_test || failure "$?" RESTORE_TEST_CLEANUP_REQUIRED
  existing="$(restore_command "SELECT 1 FROM pg_database WHERE datname = '$target_database'")"
  [[ -z "$existing" ]] || failure 65
  status_write "active-restore-test" "$(jq -cn --arg source "$PM_DATABASE_NAME" \
    --arg host "$PM_DATABASE_HOST" --arg port "$PM_DATABASE_PORT" --arg user "$PM_RESTORE_DATABASE_USER" \
    --arg target "$target_database" --argjson started "$(date +%s)" \
    '{format:"pm-restore-test/1.0.0",source_database:$source,database_host:$host,database_port:$port,
      restore_user:$user,target_database:$target,started_epoch:$started}')"
fi
restore_command "CREATE DATABASE \"${target_database}\" TEMPLATE template0"
if [[ "$mode" == "test" ]]; then
  trap 'drop_test_database || true; cleanup' EXIT
fi

restore_stream() {
  local result=0
  # Parallel restore requires a seekable plaintext file. Serial stdin restore
  # retains exit-on-error without holding the database dump in bounded tmpfs.
  pg_restore --host "$PM_DATABASE_HOST" --port "$PM_DATABASE_PORT" \
    --username "$PM_RESTORE_DATABASE_USER" \
    --dbname "$target_database" --exit-on-error --no-owner --no-privileges || result=$?
  cat >/dev/null || return $?
  return "$result"
}

# Decrypt a second time only after the complete archive passed the checks above.
# Hash this actual restored stream too, rather than relying on a prior read of a
# file that could have changed between verification and the database restore.
sha256sum < "$hash_pipe" > "$hash_path" &
hash_pid=$!
pipeline_status=0
gpg --batch --quiet --pinentry-mode loopback \
  --passphrase-file "$PM_BACKUP_ENCRYPTION_KEY_FILE" \
  --decrypt "$archive" |
  tee "$hash_pipe" |
  restore_stream || pipeline_status=$?
if (( pipeline_status != 0 )); then
  kill "$hash_pid" 2>/dev/null || true
fi
wait "$hash_pid" || pipeline_status=$?
hash_pid=""
(( pipeline_status == 0 )) || failure "$pipeline_status"
read -r restored_sha256 _ < "$hash_path"
[[ "$restored_sha256" == "$expected_plaintext_sha256" ]]

readonly table_count="$(psql --host "$PM_DATABASE_HOST" --port "$PM_DATABASE_PORT" \
  --username "$PM_RESTORE_DATABASE_USER" --dbname "$target_database" --tuples-only --no-align \
  --set=ON_ERROR_STOP=1 --command "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")"
(( table_count > 0 ))
readonly database_version="$(psql --host "$PM_DATABASE_HOST" --port "$PM_DATABASE_PORT" \
  --username "$PM_RESTORE_DATABASE_USER" --dbname "$target_database" --tuples-only --no-align \
  --set=ON_ERROR_STOP=1 --command 'SHOW server_version')"
readonly migration_revision="$(psql --host "$PM_DATABASE_HOST" --port "$PM_DATABASE_PORT" \
  --username "$PM_RESTORE_DATABASE_USER" --dbname "$target_database" --tuples-only --no-align \
  --set=ON_ERROR_STOP=1 --command 'SELECT version_num FROM alembic_version LIMIT 1')"
[[ "$migration_revision" == "$(jq -er '.migration_revision' "$manifest_path")" ]]
(( table_count == $(jq -er '.public_table_count' "$manifest_path") ))
readonly archive_bytes="$(stat -c %s "$archive")"

readonly success_payload="$(jq -cn \
  --arg format "$BACKUP_FORMAT_VERSION" --arg run_id "$run_id" \
  --arg started_at "$started_at" --arg completed_at "$(json_now)" \
  --arg state "verified" --arg archive "$(basename "$archive")" \
  --arg restore_database "$target_database" --arg sha256 "$archive_sha256" \
  --arg database_version "$database_version" --arg migration_revision "$migration_revision" \
  --argjson byte_count "$archive_bytes" \
  --argjson public_table_count "$table_count" \
  '{format:$format,run_id:$run_id,started_at:$started_at,completed_at:$completed_at,state:$state,archive:$archive,restore_database:$restore_database,sha256:$sha256,byte_count:$byte_count,database_version:$database_version,migration_revision:$migration_revision,public_table_count:$public_table_count,verification_checks:["ciphertext checksum matched","OpenPGP decrypt succeeded","plaintext hash matched manifest","pg_restore completed with exit-on-error","restored schema query returned tables"]}')"

if [[ "$mode" == "test" ]]; then
  drop_test_database || failure "$?" RESTORE_TEST_CLEANUP_REQUIRED
  trap cleanup EXIT
  status_write "last-restore-test-attempt" "$success_payload"
  status_write "last-successful-restore-test" "$success_payload"
fi
printf '%s\n' "$success_payload"
