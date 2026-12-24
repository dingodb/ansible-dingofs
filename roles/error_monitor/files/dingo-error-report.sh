#!/usr/bin/env bash
#
# Controller side: ask ansible to run the collector on every worker and pull the
# results, build collect-<DATE>.md,
# and notify a WeChat Work group (markdown_v2) ONLY for services whose error
# content changed since the last successful notification.
#
# WeCom webhook limits: 4096 bytes per message, 20 messages per minute per key.
#   - identical errors on many hosts are reported once, with the host list
#   - as many blocks as fit are packed into each message
#   - messages are paced SEND_INTERVAL seconds apart; errcode 45009 is waited out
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
CHUNK_BYTES=${CHUNK_BYTES:-4000}    # WeCom markdown_v2 limit is 4096 bytes
SEND_INTERVAL=${SEND_INTERVAL:-4}   # seconds between messages: 15/min, limit is 20/min per key
RATE_LIMIT_WAIT=${RATE_LIMIT_WAIT:-65}
RATE_LIMIT_RETRIES=${RATE_LIMIT_RETRIES:-3}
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
send_md() {   # $1 = markdown text; returns 1 = failed, 2 = still rate limited after retries
  local payload resp code try
  payload=$(jq -n --arg c "$1" '{msgtype:"markdown_v2",markdown_v2:{content:$c}}')
  if ((DRY)); then echo "-----[dry-run message, $(printf %s "$1" | wc -c) bytes]-----"; echo "$1"; return 0; fi
  for ((try = 0; ; try++)); do
    resp=$(curl -sS -m 15 -H 'Content-Type: application/json' -d "$payload" "$WECHAT_URL") || { log "curl failed"; return 1; }
    code=$(jq -r '.errcode // -1' <<<"$resp")
    [[ $code == 0 ]] && return 0
    log "wechat error: $resp"
    [[ $code == 45009 ]] || return 1
    ((try < RATE_LIMIT_RETRIES)) || return 2
    log "rate limited, retry in ${RATE_LIMIT_WAIT}s"; sleep "$RATE_LIMIT_WAIT"
  done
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
HOSTS=()
while IFS= read -r h; do HOSTS+=("$h"); done < <(
  ansible all -i "$INVENTORY" ${LIMIT_ARGS[@]+"${LIMIT_ARGS[@]}"} --list-hosts 2>/dev/null | tail -n +2 | tr -d ' ')
((${#HOSTS[@]})) || { log "ansible returned no hosts"; exit 1; }

ANSIBLE_STDOUT_CALLBACK=default ANSIBLE_NOCOLOR=1 timeout 900 \
  ansible-playbook -i "$INVENTORY" playbooks/error_monitor_collect.yml ${LIMIT_ARGS[@]+"${LIMIT_ARGS[@]}"} \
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
    for f in ${fs[@]+"${fs[@]}"}; do
      echo "## $(basename "$f" .ERROR)"; echo '```'; cat "$f"; echo '```'; echo
    done
  done
} > "$COLLECT.tmp" && mv -f "$COLLECT.tmp" "$COLLECT"
log "wrote $COLLECT"

# Records to notify, one JSON object per line: changed (host, service) or fetch failure
RECORDS="$RUN/records.jsonl"; : > "$RECORDS"

for host in "${HOSTS[@]}"; do
  st="$LOCAL_ROOT/.state/$DATE/$host"; mkdir -p "$st"
  # --- fetch failure: notify once per outage, re-arm when it recovers
  if [[ -e $RUN/$host.fail ]]; then
    if [[ ! -e $st/_fetch_failed ]]; then
      jq -cn --arg h "$host" --arg f "$st/_fetch_failed" --arg r "$(tr '\n' ' ' < "$RUN/$host.fail")" \
        '{kind:"fail", host:$h, state:$f, value:"1", reason:$r}' >> "$RECORDS"
    fi
    continue
  fi
  rm -f "$st/_fetch_failed"

  dir="$LOCAL_ROOT/$host/$DATE"
  shopt -s nullglob; fs=("$dir"/*.ERROR); shopt -u nullglob
  for f in ${fs[@]+"${fs[@]}"}; do
    name=$(basename "$f" .ERROR)
    actual=$(md5sum < "$f" | awk '{print $1}')
    expected=$(awk -v n="$name.ERROR" '$2==n {print $1}' "$dir/md5sum.txt" 2>/dev/null)
    if [[ $actual != "$expected" ]]; then
      log "WARN $host/$name: md5 mismatch vs worker md5sum.txt (partial transfer?), retry next run"; continue
    fi
    [[ -e $st/$name.md5 && $(cat "$st/$name.md5") == "$actual" ]] && continue   # unchanged
    jq -Rsc --arg s "$name" --arg h "$host" --arg f "$st/$name.md5" --arg v "$actual" \
      '{kind:"err", service:$s, host:$h, state:$f, value:$v, lines:(split("\n") | map(select(length > 0)))}' \
      "$f" >> "$RECORDS"
  done
done

# ---------------------------------------------------------------- merge + pack into messages
# Output: one JSON per message {content, states:[file], commit:[{file,value}]}.
# "commit" lists the state files whose last block is in that message.
MERGE_JQ='
def clip($n):
  if utf8bytelength <= $n then .
  else .[0:$n] | until(utf8bytelength <= $n; .[0:-([1, ((utf8bytelength - $n) / 4 | floor)] | max)])
  end;
# errors are "the same" when they differ only in time, thread id, addresses and long numbers
def signature: sub("^E[0-9]{8} [0-9:.]+ +[0-9]+ +"; "") | gsub("0x[0-9a-fA-F]+|[0-9]{5,}"; "#");
# every host must be named: split a long list on name boundaries
def hostchunks:
  reduce .[] as $h ([];
    if length > 0 and ((.[-1] + ", " + $h) | utf8bytelength) <= 1500
    then .[-1] += ", " + $h else . + [$h] end);
# drop whole lines, oldest first, until the newest ones fit
def newest($n): until(length <= 1 or (join("\n") | utf8bytelength) <= $n; .[1:]) | join("\n") | clip($n);
def block($head; $title; $lines):
  (($head + "\n\n" + $title + "\n```\n\n```") | utf8bytelength) as $used
  | $title + "\n```\n" + ($lines | map(gsub("`"; "")) | newest([$limit - $used, 0] | max)) + "\n```";
# one block, plus name-only blocks for the hosts that did not fit in it
def blocks($head; $single; $multi; $hosts; $lines):
  if ($hosts | length) == 1 then [block($head; $single; $lines)]
  else ($hosts | hostchunks) as $c
    | [block($head; $multi + "\n> " + $c[0]; $lines)] + [$c[1:][] | $multi + " (续)\n> " + .]
  end;

( [ .[] | select(.kind == "fail")
    | .host as $h
    | . + {key: (.reason | split($h) | join("*") | gsub("([0-9]{1,3}\\.){3}[0-9]{1,3}"; "*"))} ]
  | group_by(.key)
  | map((map(.host)) as $hosts
      | (map({file: .state, value})) as $states
      | blocks($head;
          "### ⚠️ \($hosts[0])\n> 无法从该节点收集错误日志";
          "### ⚠️ 无法收集错误日志 · \($hosts | length) 节点";
          $hosts; [.[0].reason | clip(200)])[]
      | {rank: 0, count: ($hosts | length), states: $states, text: .})
) as $failures
| ( [ .[] | select(.kind == "err") | . as $r
      | reduce ($r.lines | reverse[]) as $l ([];
          ($l | signature) as $k
          | if any(.[]; .key == $k) then . else . + [{key: $k, line: $l}] end)
      | .[0:$max][]
      | . + {service: $r.service, host: $r.host, state: {file: $r.state, value: $r.value}} ]
    # one entry per distinct error, then join errors that hit exactly the same hosts
    | group_by([.service, .key])
    | map({service: .[0].service, hosts: (map(.host) | unique), line: (map(.line) | max), states: map(.state)})
    | group_by([.service, .hosts])
    | map(.[0].service as $s | .[0].hosts as $hosts
        | (map(.states[]) | unique) as $states
        | blocks($head;
            "### 🔴 \($hosts[0]) · \($s)";
            "### 🔴 \($s) · \($hosts | length) 节点";
            $hosts; map(.line) | sort | map(clip($linelen)))[]
        | {rank: 1, count: ($hosts | length), states: $states, text: .})
) as $errors
| reduce (($failures + $errors) | sort_by([.rank, -.count]))[] as $b ([];
    if length > 0 and ((.[-1].content + "\n\n" + $b.text) | utf8bytelength) <= $limit
    then .[-1] |= {content: (.content + "\n\n" + $b.text), states: (.states + $b.states)}
    else . + [{content: ($head + "\n\n" + $b.text), states: $b.states}]
    end)
| . as $msgs
| range(length) as $i
| [$msgs[$i + 1:][].states[].file] as $later
| $msgs[$i]
| (.states | unique) as $states
| { content,
    states: ($states | map(.file)),
    commit: ($states | map(select(.file as $f | any($later[]; . == $f) | not))) }
'

HEAD="## DingoFS 错误日志 · $DATETIME
> 详情: \`$(hostname):$COLLECT\`"
MESSAGES="$RUN/messages.jsonl"
jq -cs --arg head "$HEAD" --argjson limit "$CHUNK_BYTES" --argjson max "$NOTIFY_LINES" \
  --argjson linelen "$NOTIFY_LINE_LEN" "$MERGE_JQ" "$RECORDS" > "$MESSAGES" \
  || { log "failed to build messages"; exit 1; }

total=$(($(wc -l < "$MESSAGES")))
if ((total == 0)); then log "no change, nothing to notify"; fi

# ---------------------------------------------------------------- paced send, commit state only on success
FAILED="$RUN/failed"; : > "$FAILED"
n=0
while IFS= read -r msg <&3; do
  ((n > 0 && !DRY)) && sleep "$SEND_INTERVAL"
  n=$((n + 1))
  send_md "$(jq -r .content <<<"$msg")"; rc=$?
  if ((rc == 2)); then
    log "still rate limited, stop at message $n/$total -> unsent ones retry next run"; break
  elif ((rc != 0)); then
    jq -r '.states[]' <<<"$msg" >> "$FAILED"
    log "message $n/$total failed, state not updated -> will retry next run"; continue
  fi
  log "sent message $n/$total"
  ((DRY)) && continue
  while IFS=$'\t' read -r file value; do
    grep -Fxq -- "$file" "$FAILED" || printf '%s' "$value" > "$file"
  done < <(jq -r '.commit[] | "\(.file)\t\(.value)"' <<<"$msg")
done 3< "$MESSAGES"

# ---------------------------------------------------------------- housekeeping
for d in "$LOCAL_ROOT"/*/ "$LOCAL_ROOT/.state"/; do
  find "$d" -maxdepth 1 -type d -name '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]' -mtime +"$KEEP_DAYS" -exec rm -rf {} + 2>/dev/null
done
find "$LOCAL_ROOT" -maxdepth 1 -name 'collect-*.md' -mtime +"$KEEP_DAYS" -delete 2>/dev/null
exit 0
