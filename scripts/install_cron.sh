#!/usr/bin/env bash
#
# Install the Printy API cron jobs (scripts/printy.cron) for the current user.
#
#   scripts/install_cron.sh                install / refresh the managed block
#   scripts/install_cron.sh --dry-run      print the resulting crontab, change nothing
#   scripts/install_cron.sh --remove       delete the managed block
#
# Environment:
#   PRINTY_APP_DIR   checkout to schedule       (default: the parent of this script)
#   PRINTY_PYTHON    interpreter to run         (default: <app dir>/env/bin/python)
#   PRINTY_CRON_LOG  log file                   (default: <app dir>/logs/cron.log)
#
# Only the block between the two marker comments is touched, so hand-written
# entries (backups, certbot, ...) survive. Re-running is safe and idempotent.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${PRINTY_APP_DIR:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PYTHON="${PRINTY_PYTHON:-$APP_DIR/env/bin/python}"
LOG_FILE="${PRINTY_CRON_LOG:-$APP_DIR/logs/cron.log}"
TEMPLATE="$APP_DIR/scripts/printy.cron"

BEGIN_MARK="# >>> printy crontab (managed by scripts/install_cron.sh) >>>"
END_MARK="# <<< printy crontab <<<"

MODE="install"
case "${1:-}" in
  --dry-run) MODE="dry-run" ;;
  --remove)  MODE="remove" ;;
  "")        ;;
  -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
  *) printf 'unknown option: %s\n' "$1" >&2; exit 2 ;;
esac

command -v crontab >/dev/null 2>&1 || {
  printf 'crontab is not installed; install cron (e.g. apt-get install cron) first\n' >&2
  exit 1
}

[ -d "$APP_DIR" ] || { printf 'app dir not found: %s\n' "$APP_DIR" >&2; exit 1; }
[ -f "$TEMPLATE" ] || { printf 'cron template not found: %s\n' "$TEMPLATE" >&2; exit 1; }

current="$(crontab -l 2>/dev/null || true)"

# Drop any previous managed block (marked or not, tolerate a truncated tail).
stripped="$(printf '%s\n' "$current" | awk -v b="$BEGIN_MARK" -v e="$END_MARK" '
  $0 == b { skip = 1; next }
  $0 == e { skip = 0; next }
  skip != 1 { print }
')"

if [ "$MODE" = "remove" ]; then
  if [ "$stripped" = "$current" ]; then
    printf 'no Printy cron block found; nothing to remove\n'
    exit 0
  fi
  printf '%s\n' "$stripped" | crontab -
  printf 'removed the Printy cron block\n'
  exit 0
fi

if [ ! -x "$PYTHON" ]; then
  printf 'WARNING: %s is not executable; the jobs will fail until the venv exists\n' "$PYTHON" >&2
fi

block="$BEGIN_MARK
$(sed -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__PYTHON__|$PYTHON|g" "$TEMPLATE" | grep -v '^#')
$END_MARK"

if [ -n "$stripped" ]; then
  new_crontab="$stripped
$block"
else
  new_crontab="$block"
fi

if [ "$MODE" = "dry-run" ]; then
  printf '%s\n' "$new_crontab"
  exit 0
fi

mkdir -p "$(dirname "$LOG_FILE")"
printf '%s\n' "$new_crontab" | crontab -
printf 'installed the Printy cron block\n'
printf '  app dir : %s\n' "$APP_DIR"
printf '  python  : %s\n' "$PYTHON"
printf '  log     : %s\n' "$LOG_FILE"
printf '\nActive block:\n'
printf '%s\n' "$block" | sed 's/^/  /'
printf '\nCheck it with: crontab -l\n'
