#!/usr/bin/env bash
# Shared by the scheduler and manual backup/restore invocations. Kernel locks
# disappear after the last holder exits, including SIGKILL/container restarts.
acquire_backup_lock() {
  local lock_path="${BACKUP_DIR}/.backup-writer.lock"
  # Callers use this function in an if statement, where Bash disables errexit.
  # Propagate failures explicitly instead of accidentally continuing unlocked.
  mkdir -p "$BACKUP_DIR" || return "$?"
  [[ ! -L "$lock_path" ]] || { printf 'backup lock must not be a symlink\n' >&2; return 65; }
  [[ ! -e "$lock_path" || -f "$lock_path" ]] || {
    printf 'backup lock must be a regular file\n' >&2
    return 65
  }
  if [[ "${PM_BACKUP_LOCK_FD:-}" =~ ^[0-9]{1,3}$ ]] &&
     [[ -f "$lock_path" ]] &&
     [[ -e "/proc/$$/fd/${PM_BACKUP_LOCK_FD}" ]] &&
     [[ "$(stat -Lc '%d:%i' -- "/proc/$$/fd/${PM_BACKUP_LOCK_FD}")" == "$(stat -Lc '%d:%i' -- "$lock_path")" ]]; then
    # An inherited descriptor is not an exemption: flock must still succeed.
    flock --exclusive --nonblock --conflict-exit-code 75 "$PM_BACKUP_LOCK_FD"
  else
    exec {PM_BACKUP_LOCK_FD}>>"$lock_path" || return "$?"
    export PM_BACKUP_LOCK_FD
    if flock --exclusive --nonblock --conflict-exit-code 75 "$PM_BACKUP_LOCK_FD"; then
      return 0
    else
      local result="$?"
      release_backup_lock
      printf 'another backup or restore owns the backup dataset\n' >&2
      return "$result"
    fi
  fi
}

release_backup_lock() {
  exec {PM_BACKUP_LOCK_FD}>&-
  unset PM_BACKUP_LOCK_FD
}
