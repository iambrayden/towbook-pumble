#!/usr/bin/env bash
# Runs as root from ridgeline-update.service. The dashboard only drops a one-word request
# file ("check" or "update"); the commands below are fixed and cannot be changed from the web.
#   ridgeline-update check | update | init
set -uo pipefail

CONF=${RIDGELINE_UPDATE_CONF:-/etc/ridgeline-dispatch/update.conf}
REQUEST=${RIDGELINE_UPDATE_REQUEST:-/var/lib/ridgeline-dispatch/update-request}
OUT=${RIDGELINE_UPDATE_OUT:-/var/lib/ridgeline-update}
LOG="$OUT/update.log"

write_status() {
  python3 - "$OUT" "$SRC_DIR" "$1" "$2" <<'PY'
import json, os, shutil, subprocess, sys, time
out, src, state, message = sys.argv[1:5]

def git(*args):
    r = subprocess.run(["git", "-C", src, *args], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""

path = os.path.join(out, "status.json")
try:
    with open(path) as f:
        prev = json.load(f)
except Exception:
    prev = {}
now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
data = {
    "state": state, "message": message, "at": now,
    "commit": git("rev-parse", "--short", "HEAD"),
    "subject": git("log", "-1", "--format=%s"),
    "committed": git("log", "-1", "--format=%cI"),
    "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
    "checked_at": now if state in ("checked", "updated") else prev.get("checked_at"),
    "updated_at": now if state == "updated" else prev.get("updated_at"),
    "pending": [],
}
if git("rev-parse", "--short", "@{u}"):
    for line in git("log", "--format=%h%x09%cI%x09%s", "HEAD..@{u}").splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            data["pending"].append({"commit": parts[0], "date": parts[1], "subject": parts[2]})
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(data, f)
os.chmod(tmp, 0o640)
try:
    shutil.chown(tmp, group="ridgeline")
except (LookupError, PermissionError):
    pass
os.replace(tmp, path)
PY
}

main() {
  local action="${1:-}"
  if [[ -z "$action" ]]; then
    action=$(head -c 16 "$REQUEST" 2>/dev/null | tr -cd 'a-z')
    rm -f "$REQUEST"
  fi
  install -d -o root -g ridgeline -m 750 "$OUT"
  if [[ ! -f "$CONF" ]]; then
    echo "Missing $CONF. Run ./deploy/install.sh once by hand." >&2
    exit 1
  fi
  SRC_DIR=$(sed -n 's/^SRC_DIR=//p' "$CONF" | head -n1)
  if [[ -z "$SRC_DIR" ]] || ! git -C "$SRC_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    SRC_DIR=${SRC_DIR:-/nonexistent}
    write_status failed "The source folder is not a git checkout, so it cannot be updated from the dashboard."
    exit 1
  fi

  case "$action" in
    init)
      write_status checked "Update service installed."
      ;;
    check)
      write_status checking "Checking GitHub for updates"
      if git -C "$SRC_DIR" fetch --quiet origin >"$LOG.tmp" 2>&1; then
        write_status checked "Checked GitHub."
      else
        write_status failed "Could not reach GitHub. See the log below."
      fi
      mv -f "$LOG.tmp" "$LOG"; chgrp ridgeline "$LOG"; chmod 640 "$LOG"
      ;;
    update)
      write_status updating "Installing the update. The dashboard restarts near the end."
      : >"$LOG.tmp"; chgrp ridgeline "$LOG.tmp"; chmod 640 "$LOG.tmp"; mv -f "$LOG.tmp" "$LOG"
      local flags=()
      [[ -d /opt/ridgeline-dispatch/browsers ]] && flags+=(--browser)
      {
        echo "== $(date '+%Y-%m-%d %H:%M:%S') git pull"
        cd "$SRC_DIR" && git pull --ff-only && {
          echo "== $(date '+%Y-%m-%d %H:%M:%S') ./deploy/install.sh ${flags[*]}"
          RIDGELINE_UPDATING=1 ./deploy/install.sh "${flags[@]}" </dev/null
        }
      } >>"$LOG" 2>&1
      local rc=$?
      if (( rc == 0 )); then
        echo "== $(date '+%Y-%m-%d %H:%M:%S') done" >>"$LOG"
        write_status updated "Update installed."
      else
        echo "== $(date '+%Y-%m-%d %H:%M:%S') failed with exit code $rc" >>"$LOG"
        write_status failed "The update failed (exit code $rc). See the log below."
      fi
      ;;
    *)
      exit 0
      ;;
  esac
}

main "$@"; exit $?
