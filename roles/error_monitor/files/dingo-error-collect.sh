#!/usr/bin/env bash
#
# Worker side: collect today's ERROR lines of selected DingoFS services.
#
# Output (atomic, idempotent):
#   $OUT_ROOT/<YYYYMMDD>/<service>.ERROR   last MAX_LINES error lines of that day
#   $OUT_ROOT/<YYYYMMDD>/md5sum.txt        standard `md5sum` format (verify with md5sum -c)
#
# Usage: dingo-error-collect.sh [YYYYMMDD]      (default: today)
#
set -uo pipefail

CONF=${CONF:-/root/dingofs/script/cron/dingo-error-services.conf}
OUT_ROOT=${OUT_ROOT:-/mnt/disk1/dingofs/monitor}
MAX_LINES=${MAX_LINES:-20}      # keep the newest N error lines per service
MAX_LEN=${MAX_LEN:-400}         # truncate every line to N chars (some lines are huge)
KEEP_DAYS=${KEEP_DAYS:-7}

DATE=${1:-$(date +%Y%m%d)}
[[ $DATE =~ ^[0-9]{8}$ ]] || { echo "bad date: $DATE" >&2; exit 2; }
[[ -r $CONF ]] || { echo "config not readable: $CONF" >&2; exit 2; }

log() { echo "$(date '+%F %T') [collect] $*"; }

mkdir -p "$OUT_ROOT" || exit 1
exec 9>"$OUT_ROOT/.collect.lock"
flock -n 9 || { log "another run in progress, skip"; exit 0; }

DAY_DIR="$OUT_ROOT/$DATE"
mkdir -p "$DAY_DIR" || exit 1

# Log files that may hold errors of $DATE:
#  - whatever *.ERROR symlinks currently point to (may have been created days ago
#    and still receive today's lines)
#  - files rotated today (*.error.log.<DATE>-*)
collect_files() {
  local dir=$1 f
  shopt -s nullglob
  for f in "$dir"/*.ERROR; do readlink -f "$f"; done
  for f in "$dir"/*.error.log."$DATE"-*; do echo "$f"; done
  shopt -u nullglob
}

while IFS=: read -r service logdir; do
  service=${service//[[:space:]]/}; logdir=${logdir//[[:space:]]/}
  [[ -z $service || $service == \#* ]] && continue
  name=${service%.service}
  target="$DAY_DIR/$name.ERROR"

  if [[ ! -d $logdir ]]; then log "WARN $name: log dir missing: $logdir"; continue; fi

  mapfile -t files < <(collect_files "$logdir" | sort -u)
  if ((${#files[@]} == 0)); then rm -f "$target"; continue; fi

  tmp=$(mktemp "$DAY_DIR/.$name.XXXXXX")
  # -a: logs may contain binary bytes.  Only lines of $DATE ("E20261204 hh:mm:ss ...").
  grep -a -h "^E${DATE} " "${files[@]}" 2>/dev/null | sort -s -k1,2 \
    | tail -n "$MAX_LINES" | cut -c1-"$MAX_LEN" > "$tmp"

  if [[ -s $tmp ]]; then
    chmod 644 "$tmp"; mv -f "$tmp" "$target"
  else
    rm -f "$tmp" "$target"      # no error today
  fi
done < "$CONF"

# md5sum.txt (written last, atomically) -> consumer can trust a file only if hash matches
shopt -s nullglob
errfiles=("$DAY_DIR"/*.ERROR)
shopt -u nullglob
tmp=$(mktemp "$DAY_DIR/.md5.XXXXXX")
if ((${#errfiles[@]})); then
  (cd "$DAY_DIR" && md5sum -- *.ERROR) > "$tmp"
else
  : > "$tmp"
fi
chmod 644 "$tmp"; mv -f "$tmp" "$DAY_DIR/md5sum.txt"
log "done $DATE: ${#errfiles[@]} service(s) with errors"

# housekeeping: only dirs named exactly YYYYMMDD
find "$OUT_ROOT" -maxdepth 1 -type d -name '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]' \
  -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null
exit 0
