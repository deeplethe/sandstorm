#!/usr/bin/env bash
# A snapshot whose checkpoint fails must leave the sandbox running, with its
# files and its memory, so the master can try again.
#
# Before: with runsc the container was already stopped by the time the image
# was found to be bad. The node reported that it no longer held the sandbox
# and the master created a new one from the template under the same id. The
# failed tier change showed in the API for a few seconds and then cleared;
# everything the sandbox had written, on disk and in memory, was gone.
#
# The save is made to fail the way a full disk makes it fail: a 1 MB tmpfs is
# mounted over the node's snapshots directory, so the image runs out of room
# part of the way in. Two tokens tell the old sandbox from a new one: one in a
# file in the writable layer, and one in /dev/shm (memory only) that the
# sandbox's first process writes when it starts.
#
# Run as root on a machine with runsc. BIN names the sandstormd to check.
set -u
BIN=${BIN:-/home/ubuntu/sandstorm/target/release/sandstormd}
ROOT=/var/lib/sandstorm-fcp; PORT=18083; API="https://127.0.0.1:$PORT"
SNAP=$ROOT/work/snapshots; LOG=/tmp/sandstorm-fcp.log
P=""; ID=""; STK=""; pass=0; fail=0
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
cleanup(){
  mountpoint -q "$SNAP" && umount "$SNAP" 2>/dev/null
  if [ -n "$P" ] && [ -n "$ID" ]; then A -m 20 -X DELETE "$API/v1/sandboxes/$ID" -o /dev/null 2>/dev/null; sleep 2; fi
  [ -n "$P" ] && kill "$P" 2>/dev/null; wait "$P" 2>/dev/null
  if [ -n "$ID" ]; then
    d=/sys/fs/cgroup/sandstorm/$ID
    [ -d "$d" ] && { echo 0 > "$d/cgroup.freeze"; echo 1 > "$d/cgroup.kill"; sleep 1; rmdir "$d"; } 2>/dev/null
    ip netns del "sandstorm-$ID" 2>/dev/null
  fi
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
TOK=""; cleanup 2>/dev/null

TPL=$ROOT/work/templates/fcp/rootfs
mkdir -p "$TPL"/{proc,dev,sys,tmp,etc,var,root,usr,lib,lib64,bin,sbin} "$SNAP"
printf 'root:x:0:0:root:/root:/bin/sh\n' > "$TPL/etc/passwd"
"$BIN" serve --master --node --bind "127.0.0.1:$PORT" --state-db "$ROOT/state.db" \
  --pki-dir "$ROOT/pki" --work-dir "$ROOT/work" --volume-root "$ROOT/volumes" \
  --runsc-root "$ROOT/runsc" --node-id fcp-1 \
  --idle-frozen-secs 86400 --idle-snapshot-secs 86400 --idle-detached-secs 86400 \
  --reclaim-frozen off --reclaim-hot off --compressed-swap off > "$LOG" 2>&1 &
P=$!
for _ in $(seq 1 300); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' -m 1 --cacert "$ROOT/pki/ca.pem" "$API/healthz" 2>/dev/null)" = 200 ] && break; sleep 0.1
done
for _ in $(seq 1 300); do grep -q "accepting scheduling" "$LOG" && break; sleep 0.1; done
TOK=$(cat "$ROOT/pki/api-token" 2>/dev/null)
[ -n "$TOK" ] || { bad "sandstormd did not start; see $LOG"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }
echo "      $("$BIN" --version 2>&1 | head -1), $(runsc --version 2>/dev/null | head -1)"

cat > "$ROOT/template.json" <<'JSON'
{"name":"fcp","rootfs":"rootfs","spec":{"args":["/bin/sh","-c","head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \\n' > /dev/shm/boot; exec sleep infinity"],"memory_max_mib":256}}
JSON
A -X POST -d @"$ROOT/template.json" "$API/v1/templates" -o /dev/null
V=$(A -X POST -d '{"template":"fcp"}' "$API/v1/sandboxes")
ID=$(echo "$V" | field id); STK=$(echo "$V" | field token)
[ -n "$ID" ] || { bad "no sandbox was created: $V"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }

BOOT=$(answer 90 | sed -n 2p)
FILE=$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')
# The 8 MB of padding only makes sure the image cannot fit in 1 MB.
X "echo $FILE > /root/proof; head -c 8000000 /dev/urandom > /dev/shm/pad" >/dev/null
NOW=$(tokens)
echo "      sandbox $ID, file token $FILE, memory token ${BOOT:-none}"
[ -n "$BOOT" ] && [ "$(echo "$NOW" | sed -n 1p)" = "$FILE" ] && [ "$(echo "$NOW" | sed -n 2p)" = "$BOOT" ] \
  && ok "hot: the sandbox holds a file token and a memory token" \
  || { bad "the sandbox did not take the two tokens"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }

echo
echo "=== a snapshot that cannot be written ==="
mount -t tmpfs -o size=1m,mode=0755 fcp-full "$SNAP" \
  || { bad "could not mount the 1 MB tmpfs on $SNAP"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }
A -X POST -d '{"tier":"snapshot"}' "$API/v1/sandboxes/$ID/tier" -o /dev/null
ERR=""
for _ in $(seq 1 600); do ERR=$(A "$API/v1/sandboxes/$ID" | field last_error); [ -n "$ERR" ] && break; sleep 0.1; done
[ -n "$ERR" ] && ok "the failed checkpoint is reported: $(echo "$ERR" | cut -c1-100)" \
              || bad "no error was reported for an image that cannot fit"
[ ! -e "$SNAP/$ID" ] && ok "no image was published" || bad "an image was published at $SNAP/$ID"

# The caller wants the sandbox back; the disk is repaired after that.
A -X POST "$API/v1/sandboxes/$ID/touch" -o /dev/null
umount "$SNAP" 2>/dev/null || umount -l "$SNAP"
GOT=$(answer 150)
[ -n "$GOT" ] && ok "the sandbox takes commands again" || bad "the sandbox takes no command within 150 s"
F2=$(echo "$GOT" | sed -n 1p); B2=$(echo "$GOT" | sed -n 2p)
[ "$F2" = "$FILE" ] && ok "the file written before the failed checkpoint is still there" \
                    || bad "the file written before the failed checkpoint is gone (read '${F2}')"
[ -n "$B2" ] && [ "$B2" = "$BOOT" ] && ok "it is the same sandbox: its memory token is unchanged" \
  || bad "a different sandbox answers under the same id (memory token $BOOT, now ${B2:-none})"

echo
echo "=== the next snapshot goes through ==="
BEFORE=$(tokens)
A -X POST -d '{"tier":"snapshot"}' "$API/v1/sandboxes/$ID/tier" -o /dev/null
HELD=no
for _ in $(seq 1 900); do [ -f "$SNAP/$ID/.sealed" ] && [ "$(procs)" = 0 ] && { HELD=yes; break; }; sleep 0.1; done
[ "$HELD" = yes ] && ok "a sealed image, and no process left running" \
                  || bad "no snapshot within 90 s (sealed image: $([ -f "$SNAP/$ID/.sealed" ] && echo yes || echo no), processes: $(procs))"
A -X POST "$API/v1/sandboxes/$ID/touch" -o /dev/null
AFTER=$(answer 120)
[ -n "$AFTER" ] && [ "$AFTER" = "$BEFORE" ] && ok "woken with the same file and the same memory" \
  || bad "after the wake the tokens differ (before: $(echo $BEFORE), after: $(echo ${AFTER:-no answer}))"

echo
echo "=== node log warnings ==="
sed 's/\x1b\[[0-9;]*m//g' "$LOG" | grep -E 'WARN|ERROR' | tail -4 | cut -c1-220 | sed 's/^/  /' || echo "  (none)"
echo
echo "=== verdict: $pass passed, $fail failed ==="
[ "$fail" -eq 0 ]
