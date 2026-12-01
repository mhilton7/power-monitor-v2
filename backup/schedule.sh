#!/usr/bin/env bash
# Persistent operation starts prevent a restart/OOM from starting another full
# dump immediately. Successful backup and restore evidence set separate clocks.
schedule_invalid() {
  printf 'backup scheduler state is invalid: %s\n' "$1" >&2
  status_write "last-backup-attempt" "$(jq -cn \
    --arg format "$BACKUP_FORMAT_VERSION" --arg completed_at "$(json_now)" \
    '{format:$format,run_id:"scheduler",completed_at:$completed_at,state:"failed",error_code:"BACKUP_SCHEDULER_STATE_INVALID"}')"
  exit 65
}

schedule_initialize() {
  backup_interval="${PM_BACKUP_INTERVAL_SECONDS:-86400}"
  restore_interval="${PM_RESTORE_TEST_INTERVAL_SECONDS:-604800}"
  [[ "$backup_interval" =~ ^[1-9][0-9]{2,7}$ ]] &&
    (( backup_interval >= 300 && backup_interval <= 31536000 )) || schedule_invalid "backup interval"
  [[ "$restore_interval" =~ ^[1-9][0-9]{3,7}$ ]] &&
    (( restore_interval >= 3600 && restore_interval <= 31536000 )) || schedule_invalid "restore interval"
  mkdir -p "$ARCHIVE_DIR" "$STATUS_DIR"
}

schedule_success_epoch() {
  local operation="$1" now_epoch="$2" file completed checks=4
  file="${STATUS_DIR}/last-successful-${operation}.json"
  [[ "$operation" != restore-test ]] || checks=5
  if [[ ! -e "$file" && ! -L "$file" ]]; then printf '0\n'; return; fi
  [[ -f "$file" && ! -L "$file" ]] || return 65
  jq -e --argjson checks "$checks" \
    '.format == "pm-backup/1.0.0" and .state == "verified" and
     (.run_id | type == "string" and length > 0) and
     (.sha256 | type == "string" and test("^[0-9a-f]{64}$")) and
     (.archive | type == "string" and test("^powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\\.dump\\.gpg$")) and
     (.verification_checks | type == "array" and length >= $checks) and
     (.completed_at | type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"))' \
    "$file" >/dev/null || return 65
  completed="$(date -d "$(jq -er '.completed_at' "$file")" +%s)" || return 65
  (( completed > 0 && completed <= now_epoch )) || return 65
  printf '%s\n' "$completed"
}

schedule_started_epoch() {
  local operation="$1" now_epoch="$2" file started
  file="${STATUS_DIR}/scheduler-${operation}.json"
  if [[ ! -e "$file" && ! -L "$file" ]]; then printf '0\n'; return; fi
  [[ -f "$file" && ! -L "$file" ]] || return 65
  started="$(jq -er --arg operation "$operation" --argjson now "$now_epoch" \
    'select(.format == "pm-backup-scheduler/1.0.0" and .operation == $operation and
      (.last_started_epoch | type == "number" and floor == . and . > 0 and . <= $now)) |
      .last_started_epoch' "$file")" || return 65
  printf '%s\n' "$started"
}

schedule_record_start() {
  local operation="$1" now_epoch="$2"
  status_write "scheduler-${operation}" "$(jq -cn \
    --arg operation "$operation" --argjson started "$now_epoch" \
    '{format:"pm-backup-scheduler/1.0.0",operation:$operation,last_started_epoch:$started}')"
  # Publish non-success before launching the subprocess. A SIGKILL cannot leave
  # the healthcheck showing the previous successful attempt as the current one.
  status_write "last-${operation}-attempt" "$(jq -cn \
    --arg format "$BACKUP_FORMAT_VERSION" --arg started_at "$(json_now)" \
    --arg run_id "scheduler-${operation}-${now_epoch}" \
    '{format:$format,run_id:$run_id,started_at:$started_at,state:"running"}')"
}

schedule_record_failure() {
  local operation="$1" now_epoch="$2" result="$3"
  local attempt="${STATUS_DIR}/last-${operation}-attempt.json"
  # A real backup/restore may have stored a more specific failure (for example
  # capacity pressure) after this start checkpoint. Preserve it for Settings.
  if jq -e --arg format "$BACKUP_FORMAT_VERSION" \
     '.format == $format and .state == "failed" and (.error_code | type == "string")' \
     "$attempt" >/dev/null 2>&1; then return 0; fi
  status_write "last-${operation}-attempt" "$(jq -cn \
    --arg format "$BACKUP_FORMAT_VERSION" --arg completed_at "$(json_now)" \
    --arg run_id "scheduler-${operation}-${now_epoch}" --argjson result "$result" \
    '{format:$format,run_id:$run_id,completed_at:$completed_at,state:"failed",error_code:"BACKUP_SCHEDULED_OPERATION_FAILED",exit_code:$result}')"
}

schedule_cycle() {
  local now_epoch backup_success restore_success backup_started restore_started
  local backup_retry restore_retry archive result
  now_epoch="$(date +%s)"
  backup_success="$(schedule_success_epoch backup "$now_epoch")" || schedule_invalid "backup success evidence"
  restore_success="$(schedule_success_epoch restore-test "$now_epoch")" || schedule_invalid "restore success evidence"
  backup_started="$(schedule_started_epoch backup "$now_epoch")" || schedule_invalid "backup attempt checkpoint"
  restore_started="$(schedule_started_epoch restore-test "$now_epoch")" || schedule_invalid "restore attempt checkpoint"
  backup_retry="$backup_interval"
  restore_retry="$restore_interval"
  (( backup_retry <= 3600 )) || backup_retry=3600
  (( restore_retry <= 3600 )) || restore_retry=3600

  if (( now_epoch - backup_success >= backup_interval && now_epoch - backup_started >= backup_retry )); then
    schedule_record_start backup "$now_epoch"
    if /opt/powermeter/backup.sh; then
      backup_success="$(schedule_success_epoch backup "$(date +%s)")" || schedule_invalid "new backup success evidence"
      (( backup_success >= now_epoch )) || schedule_invalid "backup exited without new verification evidence"
    else
      result="$?"
      schedule_record_failure backup "$now_epoch" "$result"
    fi
  fi

  now_epoch="$(date +%s)"
  if (( backup_success > 0 && now_epoch - restore_success >= restore_interval && now_epoch - restore_started >= restore_retry )); then
    # Use the archive that actually has verified evidence, not a directory-mtime
    # scan whose head stage can SIGPIPE under pipefail with a large inventory.
    archive="${ARCHIVE_DIR}/$(jq -er '.archive' "${STATUS_DIR}/last-successful-backup.json")"
    [[ -f "$archive" && ! -L "$archive" ]] || schedule_invalid "verified backup archive is missing"
    schedule_record_start restore-test "$now_epoch"
    if /opt/powermeter/restore.sh --archive "$archive" --test-isolated; then
      restore_success="$(schedule_success_epoch restore-test "$(date +%s)")" || schedule_invalid "new restore success evidence"
      (( restore_success >= now_epoch )) || schedule_invalid "restore exited without new verification evidence"
    else
      result="$?"
      schedule_record_failure restore-test "$now_epoch" "$result"
    fi
  fi
}
