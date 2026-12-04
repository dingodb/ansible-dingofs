#!/usr/bin/env bash
#
# Controller side: ask ansible to run the collector on every worker and pull the
# results, build collect-<DATE>.md,
# and notify a WeChat Work group (markdown_v2) ONLY for services whose error
# content changed since the last successful notification.
#
# Usage: dingo-error-report.sh [--date YYYYMMDD] [--dry-run] [--test]
# Env  : ANSIBLE_LIMIT=<host/pattern>  restrict the run (e.g. hd02-gpu1-0040) - for testing
#   --dry-run  fetch + render, print messages, don't send, don't update state
#   --test     send a test message and exit
#
set -uo pipefail

ENV_FILE=${ENV_FILE:-/root/dingofs/script/cron/dingo-error-report.env}
# shellcheck disable=SC1090
[[ -r $ENV_FILE ]] && source "$ENV_FILE"

ANSIBLE_DIR=${ANSIBLE_DIR:-/root/dingofs/ansible-dingofs}
INVENTORY=${INVENTORY:-$ANSIBLE_DIR/inventory/hosts-inspect.py}
ANSIBLE_LIMIT=${ANSIBLE_LIMIT:-}
LOCAL_ROOT=${LOCAL_ROOT:-/root/dingofs/monitor}
WECHAT_KEY=${WECHAT_KEY:?WECHAT_KEY not set (see $ENV_FILE)}
WECHAT_URL="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=${WECHAT_KEY}"
PARALLEL=${PARALLEL:-8}
NOTIFY_LINES=${NOTIFY_LINES:-5}     # newest N lines per service shown in the message
NOTIFY_LINE_LEN=${NOTIFY_LINE_LEN:-220}
CHUNK_BYTES=${CHUNK_BYTES:-3500}    # WeCom markdown_v2 limit is 4096 bytes
KEEP_DAYS=${KEEP_DAYS:-7}

DATE=$(date +%Y%m%d); DRY=0; TEST=0
DATETIME=$(date '+%Y%m%d %H:%M')
while (($#)); do
  case $1 in
    --date) DATE=$2; shift ;;
    --dry-run) DRY=1 ;;
    --test) TEST=1 ;;
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac; shift
done
[[ $DATE =~ ^[0-9]{8}$ ]] || { echo "bad date" >&2; exit 2; }

log() { echo "$(date '+%F %T') [report] $*" >&2; }

# ---------------------------------------------------------------- send
send_md() {   # $1 = markdown text
  local payload resp
  payload=$(jq -n --arg c "$1" '{msgtype:"markdown_v2",markdown_v2:{content:$c}}')
  if ((DRY)); then echo "-----[dry-run message, $(printf %s "$1" | wc -c) bytes]-----"; echo "$1"; return 0; fi
  resp=$(curl -sS -m 15 -H 'Content-Type: application/json' -d "$payload" "$WECHAT_URL") || { log "curl failed"; return 1; }
  [[ $(jq -r '.errcode // -1' <<<"$resp") == 0 ]] && return 0
  log "wechat error: $resp"; return 1
}

if ((TEST)); then
  send_md "## DingoFS 错误日志监控 · 测试消息
> 来自 \`$(hostname)\` · $(date '+%F %T')
通道正常。"; exit $?
fi

mkdir -p "$LOCAL_ROOT/.state/$DATE"
exec 9>"$LOCAL_ROOT/.report.lock"
flock -n 9 || { log "another run in progress, skip"; exit 0; }

RUN=$(mktemp -d); trap 'rm -rf "$RUN"' EXIT
LIMIT_ARGS=(); [[ -n $ANSIBLE_LIMIT ]] && LIMIT_ARGS=(-l "$ANSIBLE_LIMIT")

# ---------------------------------------------------------------- worker list + collection via ansible
cd "$ANSIBLE_DIR" || { log "ANSIBLE_DIR not found: $ANSIBLE_DIR"; exit 1; }
mapfile -t HOSTS < <(ansible all -i "$INVENTORY" "${LIMIT_ARGS[@]}" --list-hosts 2>/dev/null | tail -n +2 | tr -d ' ')
((${#HOSTS[@]})) || { log "ansible returned no hosts"; exit 1; }

ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_NOCOLOR=1 timeout 900 \
  ansible-playbook -i "$INVENTORY" playbooks/error_monitor_collect.yml "${LIMIT_ARGS[@]}" \
  -e "em_date=$DATE" -e "em_status_dir=$RUN" -e "em_local_root=$LOCAL_ROOT" > "$RUN/ansible.log" 2>&1
rc=$?
log "ansible-playbook rc=$rc for ${#HOSTS[@]} host(s)"
# keep the last ansible output for troubleshooting (cron redirects only our own log lines)
cp -f "$RUN/ansible.log" "$LOCAL_ROOT/ansible-last.log" 2>/dev/null
if ((rc != 0)); then
  log "ansible failed, last output (full log: $LOCAL_ROOT/ansible-last.log):"
  grep -v '^\s*$' "$RUN/ansible.log" | tail -n 5 | cut -c1-300 | sed 's/^/    /' >&2
fi

# A host that did not reach the final task is a failure; explain with its ansible message
for host in "${HOSTS[@]}"; do
  [[ -e $RUN/$host.ok ]] && continue
  grep -F -m1 "[$host]" "$RUN/ansible.log" | tr '\n' ' ' | cut -c1-300 > "$RUN/$host.fail"
  # no per-host line (e.g. playbook not found / inventory error): show ansible's last message
  [[ -s $RUN/$host.fail ]] || grep -v '^\s*$' "$RUN/ansible.log" | tail -n 1 | cut -c1-300 > "$RUN/$host.fail"
  [[ -s $RUN/$host.fail ]] || echo "no result from ansible" > "$RUN/$host.fail"
done

# ---------------------------------------------------------------- render + diff
COLLECT="$LOCAL_ROOT/collect-$DATE.md"
{
  echo "<!-- generated $(date '+%F %T') by $(hostname) -->"
  for host in "${HOSTS[@]}"; do
    echo "# $host"
    if [[ -e $RUN/$host.fail ]]; then echo "_fetch failed: $(cat "$RUN/$host.fail")_"; echo; continue; fi
    shopt -s nullglob; fs=("$LOCAL_ROOT/$host/$DATE"/*.ERROR); shopt -u nullglob
    ((${#fs[@]})) || echo "_no errors today_"
    for f in "${fs[@]}"; do
      echo "## $(basename "$f" .ERROR)"; echo '```'; cat "$f"; echo '```'; echo
    done
  done
} > "$COLLECT.tmp" && mv -f "$COLLECT.tmp" "$COLLECT"
log "wrote $COLLECT"

# Sections to notify:  parallel arrays (text / state-file / new-value)
S_TXT=(); S_FILE=(); S_VAL=()
add_section() { S_TXT+=("$1"); S_FILE+=("$2"); S_VAL+=("$3"); }

for host in "${HOSTS[@]}"; do
  st="$LOCAL_ROOT/.state/$DATE/$host"; mkdir -p "$st"
  # --- fetch failure: notify once per outage, re-arm when it recovers
  if [[ -e $RUN/$host.fail ]]; then
    if [[ ! -e $st/_fetch_failed ]]; then
      add_section "### ⚠️ $host
> 无法从该节点收集错误日志: $(tr '\n' ' ' < "$RUN/$host.fail" | cut -c1-200)" "$st/_fetch_failed" "1"
    fi
    continue
  fi
  rm -f "$st/_fetch_failed"

  dir="$LOCAL_ROOT/$host/$DATE"
  shopt -s nullglob; fs=("$dir"/*.ERROR); shopt -u nullglob
  for f in "${fs[@]}"; do
    name=$(basename "$f" .ERROR)
    actual=$(md5sum < "$f" | awk '{print $1}')
    expected=$(awk -v n="$name.ERROR" '$2==n {print $1}' "$dir/md5sum.txt" 2>/dev/null)
    if [[ $actual != "$expected" ]]; then
      log "WARN $host/$name: md5 mismatch vs worker md5sum.txt (partial transfer?), retry next run"; continue
    fi
    [[ -e $st/$name.md5 && $(cat "$st/$name.md5") == "$actual" ]] && continue   # unchanged
    first="changed"; [[ -e $st/$name.md5 ]] || first="new"
    body=$(tail -n "$NOTIFY_LINES" "$f" | cut -c1-"$NOTIFY_LINE_LEN" | tr -d '`')
    add_section "### 🔴 $host · $name
> $first
\`\`\`
$body
\`\`\`" "$st/$name.md5" "$actual"
  done
done

if ((${#S_TXT[@]} == 0)); then log "no change, nothing to notify"; fi

# ---------------------------------------------------------------- chunked send, commit state only on success
HEAD="## DingoFS 错误日志 · $DATETIME
> 详情: \`$(hostname):$COLLECT\`"
chunk="$HEAD"; pend=()
flush() {
  ((${#pend[@]})) || return 0
  if send_md "$chunk"; then
    if ((!DRY)); then for i in "${pend[@]}"; do printf '%s' "${S_VAL[i]}" > "${S_FILE[i]}"; done; fi
    log "notified ${#pend[@]} section(s)"
  else
    log "send failed, state not updated -> will retry next run"
  fi
  chunk="$HEAD"; pend=(); sleep 1     # stay far below 20 msg/min webhook limit
}
for i in "${!S_TXT[@]}"; do
  sec=${S_TXT[i]}
  ((${#sec} > CHUNK_BYTES - 200)) && sec="${sec:0:CHUNK_BYTES-250}"$'\n```\n_(truncated)_'
  if (( $(printf '%s\n\n%s' "$chunk" "$sec" | wc -c) > CHUNK_BYTES )); then flush; fi
  chunk+=$'\n\n'"$sec"; pend+=("$i")
done
flush

# ---------------------------------------------------------------- housekeeping
for d in "$LOCAL_ROOT"/*/ "$LOCAL_ROOT/.state"/; do
  find "$d" -maxdepth 1 -type d -name '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]' -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null
done
find "$LOCAL_ROOT" -maxdepth 1 -name 'collect-*.md' -mtime +"$KEEP_DAYS" -delete 2>/dev/null
exit 0
