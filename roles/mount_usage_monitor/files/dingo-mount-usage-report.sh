#!/usr/bin/env bash
#
# Controller side: run dingofs_mount_usage_check.sh on the selected nodes in
# parallel (via playbooks/mount_usage_collect.yml), render a report and send it to
# a WeChat Work group (markdown_v2).
#
# Usage: dingo-mount-usage-report.sh [--hosts PATTERN] [--paths /a,/b] [--strict]
#                                    [--dry-run] [--test]
#   --hosts    ansible pattern of nodes to check (default: $MOUNT_USAGE_HOSTS)
#   --paths    comma separated mount points (default: `mount_usage_paths` from inventory)
#   --dry-run  run + render, print the messages, don't send
#   --test     send a test message and exit
# Env file ($ENV_FILE) keys: WECHAT_KEY ANSIBLE_DIR INVENTORY LOCAL_ROOT
#   MOUNT_USAGE_HOSTS MOUNT_USAGE_PATHS MOUNT_USAGE_STRICT NOTIFY_MODE(always|problems)
#
set -uo pipefail

ENV_FILE=${ENV_FILE:-/root/dingofs/script/cron/dingo-mount-usage-report.env}
# shellcheck disable=SC1090
[[ -r $ENV_FILE ]] && source "$ENV_FILE"

ANSIBLE_DIR=${ANSIBLE_DIR:-/root/dingofs/ansible-dingofs}
INVENTORY=${INVENTORY:-$ANSIBLE_DIR/inventory/hosts-inspect.py}
LOCAL_ROOT=${LOCAL_ROOT:-/root/dingofs/mount-usage}
MOUNT_USAGE_HOSTS=${MOUNT_USAGE_HOSTS:-client_servers}
MOUNT_USAGE_PATHS=${MOUNT_USAGE_PATHS:-}
MOUNT_USAGE_STRICT=${MOUNT_USAGE_STRICT:-0}
NOTIFY_MODE=${NOTIFY_MODE:-always}
WECHAT_KEY=${WECHAT_KEY:?WECHAT_KEY not set (see $ENV_FILE)}
WECHAT_URL="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=${WECHAT_KEY}"
NOTIFY_LINES=${NOTIFY_LINES:-8}       # newest N checker lines per non-IDLE mount
NOTIFY_LINE_LEN=${NOTIFY_LINE_LEN:-200}
CHUNK_BYTES=${CHUNK_BYTES:-3500}      # WeCom markdown_v2 limit is 4096 bytes
KEEP_DAYS=${KEEP_DAYS:-7}
TIMEOUT=${TIMEOUT:-900}

DRY=0; TEST=0
while (($#)); do
  case $1 in
    --hosts) MOUNT_USAGE_HOSTS=$2; shift ;;
    --paths) MOUNT_USAGE_PATHS=$2; shift ;;
    --strict) MOUNT_USAGE_STRICT=1 ;;
    --dry-run) DRY=1 ;;
    --test) TEST=1 ;;
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac; shift
done

log() { echo "$(date '+%F %T') [mount-usage] $*" >&2; }

send_md() {   # $1 = markdown text
  local payload resp
  payload=$(jq -n --arg c "$1" '{msgtype:"markdown_v2",markdown_v2:{content:$c}}')
  if ((DRY)); then echo "-----[dry-run message, $(printf %s "$1" | wc -c) bytes]-----"; echo "$1"; return 0; fi
  resp=$(curl -sS -m 15 -H 'Content-Type: application/json' -d "$payload" "$WECHAT_URL") || { log "curl failed"; return 1; }
  [[ $(jq -r '.errcode // -1' <<<"$resp") == 0 ]] && return 0
  log "wechat error: $resp"; return 1
}

if ((TEST)); then
  send_md "## DingoFS 挂载使用检查 · 测试消息
> 来自 \`$(hostname)\` · $(date '+%F %T')
通道正常。"; exit $?
fi

mkdir -p "$LOCAL_ROOT"
exec 9>"$LOCAL_ROOT/.report.lock"
flock -n 9 || { log "another run in progress, skip"; exit 0; }
RUN=$(mktemp -d); trap 'rm -rf "$RUN"' EXIT
cd "$ANSIBLE_DIR" || { log "ANSIBLE_DIR not found: $ANSIBLE_DIR"; exit 1; }

# ---------------------------------------------------------------- node list
mapfile -t HOSTS < <(ansible "$MOUNT_USAGE_HOSTS" -i "$INVENTORY" --list-hosts 2>/dev/null | tail -n +2 | tr -d ' ')
((${#HOSTS[@]})) || { log "no hosts match '$MOUNT_USAGE_HOSTS'"; exit 1; }

# ---------------------------------------------------------------- parallel check via ansible
EXTRA=(-e "target_hosts=$MOUNT_USAGE_HOSTS" -e "mu_status_dir=$RUN")
if [[ -n $MOUNT_USAGE_PATHS ]]; then
  EXTRA+=(-e "$(jq -cn --arg p "$MOUNT_USAGE_PATHS" '{mount_usage_paths: ($p | split(",") | map(select(length>0)))}')")
fi
[[ $MOUNT_USAGE_STRICT == 1 ]] && EXTRA+=(-e "mount_usage_strict=true")

ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_NOCOLOR=1 timeout "$TIMEOUT" \
  ansible-playbook -i "$INVENTORY" playbooks/mount_usage_collect.yml "${EXTRA[@]}" > "$RUN/ansible.log" 2>&1
rc=$?
log "ansible-playbook rc=$rc for ${#HOSTS[@]} host(s) [$MOUNT_USAGE_HOSTS]"
cp -f "$RUN/ansible.log" "$LOCAL_ROOT/ansible-last.log" 2>/dev/null

# ---------------------------------------------------------------- classify
# rc 0 IDLE, 1 BUSY, anything else (2 error/unknown, 124 timeout, ...) ERROR
n_idle=0; n_busy=0; n_err=0; n_fail=0; n_nomount=0
IDLE_LINES=(); SECTIONS=()
for host in "${HOSTS[@]}"; do
  f="$RUN/$host.json"
  if ! jq -e . "$f" >/dev/null 2>&1; then
    n_fail=$((n_fail+1))
    why=$(grep -F -m1 "[$host]" "$RUN/ansible.log" | tr '\n' ' ' | cut -c1-200)
    [[ -n $why ]] || why=$(grep -v '^\s*$' "$RUN/ansible.log" | tail -n 1 | cut -c1-200)
    SECTIONS+=("### ⚠️ $host
> 无法执行检查: ${why:-no result from ansible}")
    continue
  fi
  cnt=$(jq '.results | length' "$f")
  if ((cnt == 0)); then n_nomount=$((n_nomount+1)); continue; fi
  idle_paths=()
  for ((i = 0; i < cnt; i++)); do
    IFS=$'\t' read -r path code < <(jq -r ".results[$i] | [.path, .rc] | @tsv" "$f")
    case $code in
      0) n_idle=$((n_idle+1)); idle_paths+=("$path"); continue ;;
      1) n_busy=$((n_busy+1)); continue ;;   # BUSY: counted, not reported in the message
      *) n_err=$((n_err+1));  icon="🟠"; label="ERROR(rc=$code)" ;;
    esac
    body=$(jq -r ".results[$i].output" "$f" | grep -v '^\s*$' | tail -n "$NOTIFY_LINES" | cut -c1-"$NOTIFY_LINE_LEN" | tr -d '`')
    SECTIONS+=("### $icon $host · $path · $label
\`\`\`
$body
\`\`\`")
  done
  ((${#idle_paths[@]})) && IDLE_LINES+=("- $host: $(IFS=,; echo "${idle_paths[*]}" | sed 's/,/, /g')")
done

# ---------------------------------------------------------------- full report on disk
STAMP=$(date +%Y%m%d-%H%M)
REPORT="$LOCAL_ROOT/report-$STAMP.md"
{
  echo "# DingoFS mount usage · $(date '+%F %T') · hosts: $MOUNT_USAGE_HOSTS"
  echo "idle=$n_idle busy=$n_busy error=$n_err failed_hosts=$n_fail no_mount_configured=$n_nomount"
  for host in "${HOSTS[@]}"; do
    echo; echo "## $host"
    [[ -s $RUN/$host.json ]] && jq -r '.results[] | "### \(.path)  rc=\(.rc)\n```\n\(.output)\n```"' "$RUN/$host.json" 2>/dev/null
  done
} > "$REPORT"
log "wrote $REPORT"

# ---------------------------------------------------------------- notify
problems=$((n_err + n_fail))   # BUSY is not a problem for this report
# Nothing idle -> nothing actionable, don't bother the group (still logged + saved on disk)
if ((n_idle == 0)); then
  log "no idle mount (busy=$n_busy error=$n_err failed_hosts=$n_fail), not notifying"; exit 0
fi
if [[ $NOTIFY_MODE == problems && $problems -eq 0 ]]; then log "all idle, nothing to notify"; exit 0; fi

if ((problems)); then lamp="🔴"; else lamp="🟢"; fi
HEAD="## $lamp DingoFS 挂载使用检查 · $(date '+%Y%m%d %H:%M')
> 节点 ${#HOSTS[@]} · 空闲挂载 $n_idle · ERROR $n_err · 节点失败 $n_fail$( ((n_nomount)) && echo " · 未配置挂载点 $n_nomount")
> 详情: \`$(hostname):$REPORT\`"
if ((${#IDLE_LINES[@]})); then
  IDLE_SECS=(); per=25   # lines per section, keeps each piece well under the message limit
  for ((i = 0; i < ${#IDLE_LINES[@]}; i += per)); do
    t="### 🟢 空闲节点 (${#IDLE_LINES[@]})"; ((i)) && t+=" · 续"
    IDLE_SECS+=("$t
$(printf '%s\n' "${IDLE_LINES[@]:i:per}")")
  done
  SECTIONS=("${IDLE_SECS[@]}" ${SECTIONS[@]+"${SECTIONS[@]}"})
fi

chunk="$HEAD"; ok=1
flush() {
  if ! send_md "$chunk"; then ok=0; log "send failed"; fi
  chunk="$HEAD"; sleep 1     # stay far below 20 msg/min webhook limit
}
for sec in ${SECTIONS[@]+"${SECTIONS[@]}"}; do
  ((${#sec} > CHUNK_BYTES - 400)) && sec="${sec:0:CHUNK_BYTES-450}"$'\n```\n_(truncated)_'
  if (( $(printf '%s\n\n%s' "$chunk" "$sec" | wc -c) > CHUNK_BYTES )); then flush; fi
  chunk+=$'\n\n'"$sec"
done
flush

# ---------------------------------------------------------------- housekeeping
find "$LOCAL_ROOT" -maxdepth 1 -name 'report-*.md' -mtime +"$KEEP_DAYS" -delete 2>/dev/null
((ok)) && exit 0 || exit 1
