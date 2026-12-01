#!/usr/bin/env bash
set -Eeuo pipefail
source /opt/powermeter/common.sh
source /opt/powermeter/lock.sh
source /opt/powermeter/schedule.sh
source /opt/powermeter/storage.sh

schedule_initialize
next_staging_scan=0
staging_mode="${PM_BACKUP_STAGING_CLEANUP_MODE:-dry-run}"
[[ "$staging_mode" == dry-run || "$staging_mode" == apply ]] || schedule_invalid "staging cleanup mode"
while true; do
  if acquire_backup_lock; then
    if (( SECONDS >= next_staging_scan )); then
      next_staging_scan=$(( SECONDS + 3600 ))
      if staging_result="$(cleanup_backup_staging "$staging_mode")" &&
         jq -e '.eligible_files > 0' <<< "$staging_result" >/dev/null; then
        printf '%s\n' "$staging_result"
      fi
      publish_archive_storage || printf 'backup archive usage is unavailable\n' >&2
    fi
    schedule_cycle
    release_backup_lock
  else
    lock_result="$?"
    # A manual backup/restore or another scheduler owns the same dataset.
    (( lock_result == 75 )) || schedule_invalid "backup dataset lock"
  fi
  sleep 60 &
  wait $!
done
