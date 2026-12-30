#!/bin/bash
# Restore the n8n database from a bucket backup (pg_dumpall). Runs on the VM.
# Steps and warnings: Runbook.md §7.2.
#
#   sudo bash restore_n8n_db.sh load backup-<stamp>.sql.gz
#       Restores into a separate database. n8n keeps running and the live
#       database is not touched. Any SQL error stops it.
#   sudo bash restore_n8n_db.sh swap <n8n version>
#       Puts the restored database in place of the live one, which is kept as
#       n8n_before_restore. Refuses if the n8n container has another version:
#       n8n 2 would upgrade an n8n 1 database.
#   sudo bash restore_n8n_db.sh cancel
#       Gives up after load: deletes the restored database, nothing else.
#   sudo bash restore_n8n_db.sh clean
#       Deletes n8n_before_restore, when the restored database works.
set -euo pipefail

PG=n8n-postgres-1
N8N=n8n-n8n-1
# The daily backup skips every database named n8n_* (startup_cos.sh).
LOADING=n8n_loading
RESTORED=n8n_restored
PREVIOUS=n8n_before_restore

die() { echo "ERROR: $*" >&2; exit 1; }

# -X: no psqlrc. ON_ERROR_STOP: without it psql goes on after an error and
# exits 0, so a half-restored database looks like a good one.
sql() { docker exec -i -e PGOPTIONS=--client-min-messages=warning "$PG" psql -X -q -v ON_ERROR_STOP=1 -U n8n "$@"; }

exists() {
  local found
  found=$(sql -d postgres -Atc "SELECT count(*) FROM pg_database WHERE datname = '$1'") \
    || die "cannot read the list of databases"
  [ "$found" = "1" ]
}

# startup_cos.sh runs in this unit and starts n8n. It is a oneshot unit:
# "activating" means that it is running right now.
check_startup() {
  if [ "$(systemctl is-active cloud-final.service || true)" = "activating" ]; then
    die "the VM startup (cloud-final.service) is still running; wait until it ends and try again"
  fi
}

load_failed() {
  sql -d postgres -c "DROP DATABASE IF EXISTS $LOADING" || true
  die "$1; the live database is unchanged"
}

load() {
  local file="$1"
  gzip -t "$file" || die "$file is damaged"
  gunzip -c "$file" | tail -n 5 | grep -c 'PostgreSQL database cluster dump complete' >/dev/null \
    || die "$file is not a complete pg_dumpall file"
  if exists "$RESTORED"; then
    die "another backup is already loaded: run swap to use it, or cancel to delete it"
  fi
  if exists "$PREVIOUS"; then
    die "$PREVIOUS is still there from an earlier restore; if you do not need it, run clean first"
  fi

  sql -d postgres -c "DROP DATABASE IF EXISTS $LOADING" -c "CREATE DATABASE $LOADING TEMPLATE template0"
  # Only the n8n part of the dump: roles are skipped, so an old password does
  # not come back. Data rows cannot look like "\connect": COPY doubles every
  # backslash.
  gunzip -c "$file" \
    | awk '/^\\connect / { in_db = ($2 == "n8n"); next } in_db' \
    | sql -d "$LOADING" >/dev/null || load_failed "restore failed"
  sql -d "$LOADING" -c 'SELECT name, active FROM workflow_entity ORDER BY name' \
    -c 'SELECT count(*) AS credentials FROM credentials_entity' \
    || load_failed "the backup has no n8n tables"
  # The final name marks a complete restore: swap accepts nothing else.
  sql -d postgres -c "ALTER DATABASE $LOADING RENAME TO $RESTORED"
  echo "Restored into $RESTORED; the live database is unchanged."
  echo "Check the list above, then run swap (or cancel, to give up)."
}

swap() {
  local version="$1" running
  # The label comes from the n8n image itself. The image tag is only a name that
  # the deploy gives, from a separate variable.
  running=$(docker inspect -f '{{index .Config.Labels "org.opencontainers.image.version"}}' "$N8N")
  [ "$running" = "$version" ] \
    || die "the n8n container runs version '$running', not '$version'; nothing was changed"

  if exists "$RESTORED"; then
    if exists "$PREVIOUS"; then
      die "$PREVIOUS is still there from an earlier restore; nothing was changed"
    fi
    docker stop "$N8N" >/dev/null
    # One -c is one transaction: both names change, or none. The health
    # sidecar also connects to this database, so its connections are closed.
    sql -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'n8n';
      ALTER DATABASE n8n RENAME TO $PREVIOUS; ALTER DATABASE $RESTORED RENAME TO n8n" >/dev/null \
      || die "swap failed: the live database is unchanged, n8n is stopped; run swap again"
  elif exists "$PREVIOUS"; then
    echo "The databases are already swapped; starting n8n."
  else
    die "no complete restore found: run load first"
  fi
  docker start "$N8N" >/dev/null || die "the databases are swapped, but n8n did not start; run swap again"
  echo "Done. n8n is starting on the restored database (about 4 minutes)."
  echo "The previous database is kept as $PREVIOUS. Run clean when all works."
}

cancel() {
  sql -d postgres -c "DROP DATABASE IF EXISTS $LOADING" -c "DROP DATABASE IF EXISTS $RESTORED"
  echo "The loaded backup is deleted; the live database is unchanged."
}

clean() {
  sql -d postgres -c "DROP DATABASE IF EXISTS $PREVIOUS"
  echo "$PREVIOUS is deleted."
}

# One restore or backup at a time: n8n-backup.sh takes the same lock.
exec 9>"${RESTORE_LOCK:-/run/n8n-db.lock}"
flock -n 9 || die "another restore or a backup is running; try again later"

case "${1:-}:$#" in
  load:2) check_startup; load "$2" ;;
  swap:2) check_startup; swap "$2" ;;
  cancel:1) cancel ;;
  clean:1) clean ;;
  *) sed -n '2,15p' "$0"; exit 2 ;;
esac
