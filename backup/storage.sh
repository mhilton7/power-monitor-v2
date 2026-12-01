#!/usr/bin/env bash
archive_available_bytes() {
  local available
  available="$(df -B1 --output=avail -- "$ARCHIVE_DIR" | tail -n 1 | tr -d '[:space:]')" || return 65
  [[ "$available" =~ ^[0-9]{1,18}$ ]] || return 65
  printf '%s\n' "$available"
}

publish_archive_storage() {
  local available sizes archive_bytes staging_bytes sampled_at payload
  local archive='powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.dump\.gpg(\.sha256|\.manifest\.json)?'
  available="$(archive_available_bytes)" || return 65
  sizes="$(find "$ARCHIVE_DIR" -regextype posix-extended -maxdepth 1 -type f \
    -regex ".*/($archive|\.$archive\.partial)" -printf '%s %f\n' |
    awk '$2 ~ /^\./ {staging += $1; next} {archives += $1} END {printf "%.0f %.0f\n", archives, staging}')" || return 65
  read -r archive_bytes staging_bytes <<< "$sizes" || return 65
  sampled_at="$(json_now)" || return 65
  payload="$(jq -cn --arg sampled "$sampled_at" --argjson available "$available" \
    --argjson archives "$archive_bytes" --argjson staging "$staging_bytes" \
    '{format:"pm-backup-storage/1.0.0",sampled_at:$sampled,archive_bytes:$archives,
      staging_bytes:$staging,available_bytes:$available}')" || return 65
  status_write archive-storage "$payload"
}

# The backup mount may have its own quota. Measure it directly and leave a
# reserve for publication/status and recovery. This says nothing about PGDATA.
archive_output_limit_kib() {
  local reserve="${PM_BACKUP_MIN_FREE_BYTES:-67108864}"
  local budget="${PM_BACKUP_ARCHIVE_BUDGET_BYTES:-0}"
  local available used limit previous=0
  local success="${STATUS_DIR}/last-successful-backup.json"
  [[ "$reserve" =~ ^[1-9][0-9]{6,14}$ && "$budget" =~ ^(0|[1-9][0-9]{0,14})$ ]] || return 65
  available="$(archive_available_bytes)" || return 65
  limit=$(( available - reserve - 65536 ))
  if (( budget > 0 )); then
    used="$(du --apparent-size --summarize --block-size=1 -- "$ARCHIVE_DIR" | cut -f 1)" || return 65
    [[ "$used" =~ ^[0-9]{1,18}$ ]] || return 65
    if (( budget - used - 65536 < limit )); then
      limit=$(( budget - used - 65536 ))
    fi
  fi
  if [[ -f "$success" && ! -L "$success" ]]; then
    previous="$(jq -er '.byte_count // 0 | tostring' "$success")" || return 65
    [[ "$previous" =~ ^(0|[1-9][0-9]{0,14})$ ]] || return 65
  fi
  if (( limit < 1048576 || limit / 1024 * 1024 < previous )); then
    printf 'backup capacity conflict: next archive allowance %s bytes, previous backup %s bytes, free reserve %s bytes\n' \
      "$limit" "$previous" "$reserve" >&2
    return 75
  fi
  printf '%s\n' "$(( limit / 1024 ))"
}

# The configured age policy only applies to complete generated backup sets.
# Preserve the current and independently restore-verified recovery points.
expire_completed_backups() {
  local days="$1" previous="$2" newest="$3" restored="" file name suffix
  local restore_status="${STATUS_DIR}/last-successful-restore-test.json"
  if [[ -e "$restore_status" || -L "$restore_status" ]]; then
    [[ -f "$restore_status" && ! -L "$restore_status" ]] || return 65
    restored="$(jq -er '.archive | strings' "$restore_status")" || return 65
    [[ "$restored" =~ ^powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.dump\.gpg$ ]] || return 65
  fi
  while IFS= read -r -d '' file; do
    name="${file##*/}"
    [[ "$name" =~ ^powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.dump\.gpg$ ]] || continue
    [[ "$name" != "$previous" && "$name" != "$newest" && "$name" != "$restored" ]] || continue
    for suffix in '' .sha256 .manifest.json; do
      [[ -f "$file$suffix" && ! -L "$file$suffix" && -O "$file$suffix" &&
         "$(stat -c %h -- "$file$suffix")" == 1 ]] || continue 2
    done
    jq -e --arg archive "$name" --arg format "$BACKUP_FORMAT_VERSION" \
      '.format == $format and .archive == $archive' "$file.manifest.json" >/dev/null || continue
    rm -- "$file" "$file.sha256" "$file.manifest.json" || return "$?"
  done < <(find "$ARCHIVE_DIR" -maxdepth 1 -type f -name 'powermeter-*.dump.gpg' -mtime "+${days}" -print0)
}

# Reclaim only abandoned, unpublished staging files. Completed archives and their
# retention policy are deliberately outside this helper's authority.
backup_staging_error() {
  printf 'backup staging cleanup refused: %s\n' "$1" >&2
  return 65
}

cleanup_backup_staging() {
  local mode="$1"
  local minimum_age="${PM_BACKUP_STAGING_MIN_AGE_SECONDS:-86400}"
  local now_epoch running_uid canonical_root canonical_archive canonical_status
  local file reference manifest name archive stamp created_epoch identity status_size
  local device inode links owner bytes modified changed scan_fd scan_pid
  local scanned=0 preserved=0 removed=0 removed_bytes=0 index
  local archive_pattern='^powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.dump\.gpg$'
  local staging_pattern='^\.(powermeter-([0-9]{8}T[0-9]{6}Z)-[0-9a-f]{12}\.dump\.gpg)(\.sha256|\.manifest\.json)?\.partial$'
  local -a paths=() candidates=() identities=() sizes=()
  local -A protected=()
  [[ "$mode" == apply || "$mode" == dry-run ]] || return 64

  # A typo must never turn the grace period into immediate deletion. A complete
  # day is the minimum even when an operator chooses a longer grace period.
  [[ "$minimum_age" =~ ^[1-9][0-9]{4,7}$ ]] &&
    (( minimum_age >= 86400 && minimum_age <= 31536000 )) || {
      backup_staging_error "minimum age must be 86400..31536000 seconds"; return 65;
    }
  now_epoch="$(date -u +%s)" || return 65
  [[ "$now_epoch" =~ ^[1-9][0-9]{8,11}$ ]] || {
    backup_staging_error "invalid current timestamp"; return 65;
  }
  running_uid="$(id -u)" || return 65
  [[ "$running_uid" =~ ^[0-9]{1,10}$ ]] || return 65
  [[ "$BACKUP_DIR" == /* && "$BACKUP_DIR" != / && -d "$BACKUP_DIR" &&
     "$ARCHIVE_DIR" == "$BACKUP_DIR/archives" &&
     "$STATUS_DIR" == "$BACKUP_DIR/status" ]] || {
    backup_staging_error "unexpected backup directory layout"; return 65;
  }
  canonical_root="$(realpath -e -- "$BACKUP_DIR")" || return 65
  canonical_archive="$(realpath -e -- "$ARCHIVE_DIR")" || return 65
  canonical_status="$(realpath -e -- "$STATUS_DIR")" || return 65
  [[ "$canonical_root" == "$BACKUP_DIR" &&
     "$canonical_archive" == "$ARCHIVE_DIR" && -d "$ARCHIVE_DIR" &&
     "$canonical_status" == "$STATUS_DIR" && -d "$STATUS_DIR" ]] || {
    backup_staging_error "directory aliases or symlinks are not allowed"; return 65;
  }
  # The same kernel lock is held by scheduled and manual backup/restore work.
  # Reacquiring an inherited descriptor retains the caller's exclusive lock.
  acquire_backup_lock || return "$?"

  # Validate every protection record before deleting anything. Failed/running
  # attempts legitimately have no archive, but malformed references are unsafe.
  for name in last-successful-backup last-backup-attempt \
              last-successful-restore-test last-restore-test-attempt; do
    file="$STATUS_DIR/$name.json"
    [[ -e "$file" || -L "$file" ]] || continue
    [[ -f "$file" && ! -L "$file" ]] || {
      backup_staging_error "status is not a regular non-symlink file"; return 65;
    }
    status_size="$(stat -c %s -- "$file")" || return 65
    [[ "$status_size" =~ ^[0-9]{1,5}$ ]] && (( status_size <= 65536 )) || {
        backup_staging_error "status size is invalid"; return 65;
      }
    jq -e --arg archive_pattern "$archive_pattern" \
      'type == "object" and .format == "pm-backup/1.0.0" and
       (.state == "verified" or .state == "failed" or .state == "running") and
       (.state != "verified" or has("archive")) and
       ((has("archive") | not) or
        (.archive | type == "string" and test($archive_pattern))) and
       ((has("manifest") | not) or
        (.manifest | type == "string" and test("^powermeter-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\\.dump\\.gpg\\.manifest\\.json$")))' \
      "$file" >/dev/null || {
        backup_staging_error "status protection evidence is invalid"; return 65;
      }
    if [[ "$name" == last-successful-* ]]; then
      jq -e '.state == "verified" and has("archive")' "$file" >/dev/null || {
        backup_staging_error "successful status lacks an archive"; return 65;
      }
    fi
    reference="$(jq -r '.archive // ""' "$file")" || return 65
    manifest="$(jq -r '.manifest // ""' "$file")" || return 65
    [[ -z "$reference" ]] || protected["$reference"]=1
    [[ -z "$manifest" ]] || protected["${manifest%.manifest.json}"]=1
  done

  # NUL-delimited traversal is bounded to this one directory, does not follow
  # symlinks, and explicitly waits for find rather than hiding its exit status.
  exec {scan_fd}< <(find "$ARCHIVE_DIR" -mindepth 1 -maxdepth 1 -print0)
  scan_pid="$!"
  mapfile -d '' -t paths <&"$scan_fd"
  exec {scan_fd}<&-
  wait "$scan_pid" || { backup_staging_error "archive inventory failed"; return 65; }

  for file in "${paths[@]}"; do
    scanned=$((scanned + 1))
    name="${file##*/}"
    [[ "$file" == "$ARCHIVE_DIR/$name" ]] || {
      backup_staging_error "inventory path escaped the archive directory"; return 65;
    }
    if [[ ! "$name" =~ $staging_pattern ]]; then
      preserved=$((preserved + 1)); continue
    fi
    archive="${BASH_REMATCH[1]}"
    stamp="${BASH_REMATCH[2]}"
    if [[ ! -f "$file" || -L "$file" || -n "${protected[$archive]:-}" ||
          -e "$ARCHIVE_DIR/$archive" || -L "$ARCHIVE_DIR/$archive" ||
          -e "$ARCHIVE_DIR/$archive.sha256" || -L "$ARCHIVE_DIR/$archive.sha256" ||
          -e "$ARCHIVE_DIR/$archive.manifest.json" || -L "$ARCHIVE_DIR/$archive.manifest.json" ]]; then
      preserved=$((preserved + 1)); continue
    fi
    created_epoch="$(date -u -d "${stamp:0:4}-${stamp:4:2}-${stamp:6:2} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}Z" +%s 2>/dev/null)" || {
      preserved=$((preserved + 1)); continue;
    }
    if [[ ! "$created_epoch" =~ ^[0-9]{1,12}$ ]] ||
       [[ "$(date -u -d "@$created_epoch" +%Y%m%dT%H%M%SZ)" != "$stamp" ]]; then
      preserved=$((preserved + 1)); continue
    fi
    identity="$(stat -c '%d:%i:%h:%u:%s:%Y:%Z' -- "$file")" || return 65
    IFS=: read -r device inode links owner bytes modified changed <<< "$identity"
    if [[ "$links" != 1 || "$owner" != "$running_uid" ||
          ! "$bytes" =~ ^[0-9]{1,15}$ || ! "$modified" =~ ^[0-9]{1,12}$ ]] ||
       (( created_epoch > now_epoch || modified > now_epoch ||
          now_epoch - created_epoch <= minimum_age || now_epoch - modified <= minimum_age )); then
      preserved=$((preserved + 1)); continue
    fi
    candidates+=("$file")
    identities+=("$identity")
    sizes+=("$bytes")
  done

  [[ "$(realpath -e -- "$ARCHIVE_DIR")" == "$canonical_archive" ]] || {
    backup_staging_error "archive directory changed during cleanup"; return 65;
  }
  for index in "${!candidates[@]}"; do
    file="${candidates[$index]}"
    # Legitimate writers are excluded by flock; reject unexpected replacements
    # as well. Never recurse or follow a link, even if the inventory was valid.
    [[ -f "$file" && ! -L "$file" &&
       "$(stat -c '%d:%i:%h:%u:%s:%Y:%Z' -- "$file")" == "${identities[$index]}" ]] || {
      backup_staging_error "staging file changed during cleanup"; return 65;
    }
    if [[ "$mode" == apply ]]; then rm -- "$file" || return "$?"; fi
    removed=$((removed + 1))
    removed_bytes=$((removed_bytes + sizes[index]))
  done
  jq -cn --arg mode "$mode" --argjson scanned "$scanned" --argjson preserved "$preserved" \
    --argjson removed "$removed" --argjson removed_bytes "$removed_bytes" \
    --argjson minimum_age_seconds "$minimum_age" \
    '{event:"backup_staging_cleanup",mode:$mode,scanned:$scanned,preserved:$preserved,
      eligible_files:$removed,eligible_bytes:$removed_bytes,
      removed_files:(if $mode == "apply" then $removed else 0 end),
      removed_bytes:(if $mode == "apply" then $removed_bytes else 0 end),
      minimum_age_seconds:$minimum_age_seconds}'
}
