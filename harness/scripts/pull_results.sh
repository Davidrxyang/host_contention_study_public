#!/usr/bin/env bash
# Laptop side: keep pulling results from CloudLab nodes until their queues finish.
#
#   scripts/pull_results.sh --dest results/sunday-sm110p --until "2026-11-16 03:50" \
#       <user>@<node0-host> <user>@<node1-host>
#
# Every --interval seconds (default 600) it rsyncs each node's harness/results/ into
# DEST/<host>/. It stops after one last sync once every node's queue status
# (results/queue-*.status.json) is final, or when --until passes (laptop local time).
# Use --once for a single sync.
#
# Keeps the laptop awake while running (systemd-inhibit, including lid close).
# Needs your CloudLab key in the agent: run `ssh-add ~/.ssh/id_rsa` first.
set -uo pipefail

DEST=""
UNTIL=""
INTERVAL=600
ONCE=0
REMOTE_DIR="$(basename "$(cd "$(dirname "$0")/../.." && pwd)")/harness/results"
HOSTS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dest) DEST="$2"; shift 2 ;;
        --until) UNTIL="$2"; shift 2 ;;
        --interval) INTERVAL="$2"; shift 2 ;;
        --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
        --once) ONCE=1; shift ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) HOSTS+=("$1"); shift ;;
    esac
done
if [[ -z "$DEST" || ${#HOSTS[@]} -eq 0 || ( "$ONCE" == 0 && -z "$UNTIL" ) ]]; then
    echo "usage: $0 --dest DIR --until 'YYYY-MM-DD HH:MM' [--interval S] [--once] user@host..." >&2
    exit 2
fi

# Stay awake (and ignore lid close) for as long as we run.
if [[ -z "${HCS_INHIBITED:-}" ]] && command -v systemd-inhibit >/dev/null; then
    export HCS_INHIBITED=1
    exec systemd-inhibit --what=sleep:idle:handle-lid-switch --who=hcs-pull \
        --why="pulling CloudLab results" "$0" "$@" --dest "$DEST" ${UNTIL:+--until "$UNTIL"} \
        --interval "$INTERVAL" --remote-dir "$REMOTE_DIR" $([[ $ONCE == 1 ]] && echo --once) "${HOSTS[@]}"
fi

mkdir -p "$DEST"
LOG="$DEST/pull.log"
log() { echo "[pull $(date '+%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

END=0
if [[ -n "$UNTIL" ]]; then
    END=$(date -d "$UNTIL" +%s) || { echo "cannot parse --until '$UNTIL'" >&2; exit 2; }
    log "pulling from ${HOSTS[*]} every ${INTERVAL}s until $(date -d "@$END")"
fi
ssh-add -l >/dev/null 2>&1 || log "WARNING: ssh agent has no keys; run ssh-add first or pulls will fail"

SSH="ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=4"

sync_all() {
    for h in "${HOSTS[@]}"; do
        local short="${h#*@}"; short="${short%%.*}"
        mkdir -p "$DEST/$short"
        if rsync -a --partial -e "$SSH" "$h:$REMOTE_DIR/" "$DEST/$short/" >>"$LOG" 2>&1; then
            log "synced $short ($(du -sh "$DEST/$short" | cut -f1))"
        else
            log "sync from $short FAILED (will retry)"
        fi
    done
}

# Prints one line per host and returns 0 only if every host has queue status
# files and all of them are in a final state.
all_final() {
    python3 - "$DEST" "${HOSTS[@]}" <<'EOF'
import glob, json, os, sys
final = {'done', 'done_with_errors', 'stopped_deadline', 'stopped_wait', 'failed', 'interrupted'}
dest, hosts = sys.argv[1], sys.argv[2:]
ok = True
for h in hosts:
    short = h.split('@')[-1].split('.')[0]
    sts = []
    for p in glob.glob(os.path.join(dest, short, 'queue-*.status.json')):
        try:
            sts.append(json.load(open(p)))
        except ValueError:
            pass
    if not sts:
        ok = False
        print('%s: no queue status yet' % short)
        continue
    for s in sts:
        cur = next((x.get('spec') for x in s['steps'] if x['state'] == 'running'), '')
        print('%s: queue %s %s %s' % (short, s['name'], s['state'], cur))
        ok = ok and s['state'] in final
sys.exit(0 if ok else 1)
EOF
}

while true; do
    sync_all
    [[ "$ONCE" == 1 ]] && exit 0
    if status=$(all_final); then
        echo "$status" | while read -r line; do log "$line"; done
        sync_all
        log "all queues finished; results in $DEST"
        exit 0
    fi
    echo "$status" | while read -r line; do log "$line"; done
    if (( END > 0 && $(date +%s) >= END )); then
        sync_all
        log "--until reached; stopping (queues not all finished)"
        exit 1
    fi
    sleep "$INTERVAL"
done
