#!/usr/bin/env bash
# A sandbox at the snapshot tier must wake after sandstormd was restarted.
#
# Before: the packaged unit gives the daemon a mount namespace of its own
# (ProtectSystem=strict, PrivateTmp). The overlay under layers/<id>/merged
# was mounted in that namespace only, so the next daemon found an empty
# directory there and `runsc restore` failed five times; the sandbox stayed
# at snapshot with its image on disk and could not be woken.
#
# A second leftover shows when the daemon dies while it is still cleaning up
# after the checkpoint: /run/netns/sandstorm-<id> is left as a plain file with
# no namespace on it, and the wake failed in `ip -n ... link set ... up`.
#
# So this check runs the daemon the way the unit does, in a mount namespace
# of its own (`unshare -m`), and restarts it twice: once after a finished
# snapshot, and once killed at the moment the image is sealed. Two tokens
# tell whether the same sandbox came back: one in a file in the writable
# layer, one in /dev/shm (memory only) written by its first process.
#
# Run as root on a machine with runsc. BIN names the sandstormd to check.
set -u
BIN=${BIN:-/home/ubuntu/sandstorm/target/release/sandstormd}
ROOT=/var/lib/sandstorm-rst; PORT=18084; API="https://127.0.0.1:$PORT"
SNAP=$ROOT/work/snapshots; LOG=/tmp/sandstorm-rst.log
P=""; ID=""; STK=""; TOK=""; IDS=""; pass=0; fail=0
ok(){ echo "  PASS  $1"; pass=$((pass+1)); }
bad(){ echo "  FAIL  $1"; fail=$((fail+1)); }
A(){ curl -s --cacert "$ROOT/pki/ca.pem" -H "authorization: Bearer $TOK" -H 'content-type: application/json' "$@"; }
field(){ python3 -c 'import json,sys
try: v = json.load(sys.stdin).get(sys.argv[1])
except Exception: v = None
print("" if v is None else v)' "$1"; }
# Run a shell command in the sandbox and print its stdout; nothing when the call fails.
X(){ A -m 45 -X POST -H "x-sandstorm-sandbox-token: $STK" \
       -d "$(python3 -c 'import json,sys; print(json.dumps({"args": ["sh", "-c", sys.argv[1]], "timeout_secs": 20}))' "$1")" \
       "$API/v1/sandboxes/$ID/exec" | field stdout; }
# The two tokens, one per line: the file's, then the memory's. A token that is not there is an empty line.
tokens(){ X 'echo "$(cat /root/proof 2>/dev/null)"; echo "$(cat /dev/shm/boot 2>/dev/null)"'; }
# Wait until the sandbox takes a command, then print the tokens.
answer(){ local end=$((SECONDS + $1)) got=""
  while [ $SECONDS -lt $end ]; do got=$(tokens); [ -n "$got" ] && break; sleep 1; done; echo "$got"; }
procs(){ cat "/sys/fs/cgroup/sandstorm/$ID/cgroup.procs" 2>/dev/null | wc -l | tr -d ' '; }
# The daemon, in a mount namespace of its own as under the packaged unit.
up(){
  unshare -m "$BIN" serve --master --node --bind "127.0.0.1:$PORT" --state-db "$ROOT/state.db" \
    --pki-dir "$ROOT/pki" --work-dir "$ROOT/work" --volume-root "$ROOT/volumes" \
    --runsc-root "$ROOT/runsc" --node-id rst-1 \
    --idle-frozen-secs 86400 --idle-snapshot-secs 86400 --idle-detached-secs 86400 \
    --reclaim-frozen off --reclaim-hot off --compressed-swap off >> "$LOG" 2>&1 &
  P=$!
  for _ in $(seq 1 300); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' -m 1 --cacert "$ROOT/pki/ca.pem" "$API/healthz" 2>/dev/null)" = 200 ] && break; sleep 0.1
  done
  sleep 2
}
down(){ kill "-$1" "$P" 2>/dev/null; wait "$P" 2>/dev/null; P=""; }
# A new sandbox that holds the two tokens. Sets ID, STK, WANT.
fresh(){
  local v; v=$(A -X POST -d '{"template":"rst"}' "$API/v1/sandboxes")
  ID=$(echo "$v" | field id); STK=$(echo "$v" | field token); IDS="$IDS $ID"
  [ -n "$ID" ] || { bad "no sandbox was created: $v"; return 1; }
  answer 90 >/dev/null
  X "echo $(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n') > /root/proof" >/dev/null
  WANT=$(tokens)
  [ -n "$(echo "$WANT" | sed -n 1p)" ] && [ -n "$(echo "$WANT" | sed -n 2p)" ] \
    && ok "hot: sandbox $ID holds a file token and a memory token" \
    || { bad "the sandbox did not take the two tokens"; return 1; }
}
# After a restart: wake the sandbox and compare its tokens with WANT.
wake(){
  A -X POST "$API/v1/sandboxes/$ID/touch" -o /dev/null
  local got; got=$(answer "$1")
  if [ -z "$got" ]; then
    bad "the sandbox cannot be woken: $(A "$API/v1/sandboxes/$ID" | field last_error | cut -c1-200)"
  elif [ "$got" = "$WANT" ]; then
    ok "woken with the same file and the same memory"
  else
    bad "a different sandbox answers (tokens before: $(echo $WANT), now: $(echo $got))"
  fi
}
cleanup(){
  if [ -n "$P" ]; then for i in $IDS; do A -m 20 -X DELETE "$API/v1/sandboxes/$i" -o /dev/null 2>/dev/null; done; sleep 2; down TERM; fi
  for i in $IDS; do
    d=/sys/fs/cgroup/sandstorm/$i
    [ -d "$d" ] && { echo 0 > "$d/cgroup.freeze"; echo 1 > "$d/cgroup.kill"; sleep 1; rmdir "$d"; } 2>/dev/null
    ip netns del "sandstorm-$i" 2>/dev/null; rm -f "/run/netns/sandstorm-$i"
  done
  for m in $(mount | awk -v r="$ROOT/" 'index($3,r)==1{print $3}' | sort -r); do umount -l "$m" 2>/dev/null; done
  rm -rf "$ROOT"
}
[ "$(id -u)" = 0 ] || { echo "REFUSING: run as root"; exit 2; }
[ -x "$BIN" ] || { echo "REFUSING: no sandstormd at $BIN (set BIN=)"; exit 2; }
# This check starts a sandstormd of its own. Two on one machine would share
# cgroups, addresses and firewall chains, so it does not start beside another.
pgrep -x sandstormd >/dev/null && { echo "REFUSING: a sandstormd is already running here"; exit 2; }
ss -tln | grep -q ":$PORT " && { echo "REFUSING: port $PORT is in use"; exit 2; }
trap cleanup EXIT
cleanup 2>/dev/null

TPL=$ROOT/work/templates/rst/rootfs
mkdir -p "$TPL"/{proc,dev,sys,tmp,etc,var,root,usr,lib,lib64,bin,sbin} "$SNAP"
printf 'root:x:0:0:root:/root:/bin/sh\n' > "$TPL/etc/passwd"
: > "$LOG"
up
TOK=$(cat "$ROOT/pki/api-token" 2>/dev/null)
[ -n "$TOK" ] || { bad "sandstormd did not start; see $LOG"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }
echo "      $("$BIN" --version 2>&1 | head -1), $(runsc --version 2>/dev/null | head -1)"
cat > "$ROOT/template.json" <<'JSON'
{"name":"rst","rootfs":"rootfs","spec":{"args":["/bin/sh","-c","head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \\n' > /dev/shm/boot; exec sleep infinity"],"memory_max_mib":256}}
JSON
A -X POST -d @"$ROOT/template.json" "$API/v1/templates" -o /dev/null

echo
echo "=== the daemon restarted after a finished snapshot ==="
if fresh; then
  A -X POST -d '{"tier":"snapshot"}' "$API/v1/sandboxes/$ID/tier" -o /dev/null
  HELD=no
  for _ in $(seq 1 900); do [ -f "$SNAP/$ID/.sealed" ] && [ "$(procs)" = 0 ] && { HELD=yes; break; }; sleep 0.1; done
  [ "$HELD" = yes ] && ok "at snapshot: a sealed image, and no process left running" || bad "no snapshot within 90 s"
  sleep 2
  down TERM; up
  ok "sandstormd stopped and started again"
  wake 60
fi

echo
echo "=== the daemon killed at the moment the image is sealed ==="
if fresh; then
  A -X POST -d '{"tier":"snapshot"}' "$API/v1/sandboxes/$ID/tier" -o /dev/null
  end=$((SECONDS + 90)); while [ ! -f "$SNAP/$ID/.sealed" ] && [ $SECONDS -lt $end ]; do :; done
  down KILL
  [ -f "$SNAP/$ID/.sealed" ] && ok "sandstormd killed as the image was sealed (namespace file left behind: $([ -e "/run/netns/sandstorm-$ID" ] && echo yes || echo no))" \
                             || bad "no sealed image within 90 s"
  up
  for _ in $(seq 1 600); do [ "$(procs)" = 0 ] && break; sleep 0.1; done
  wake 60
fi

echo
echo "=== node log warnings ==="
sed 's/\x1b\[[0-9;]*m//g' "$LOG" | grep -E 'WARN|ERROR' | tail -4 | cut -c1-220 | sed 's/^/  /' || echo "  (none)"
echo
echo "=== verdict: $pass passed, $fail failed ==="
[ "$fail" -eq 0 ]
