#!/usr/bin/env bash
# What a sandbox wrote must come back after it was detached.
#
# Before: with runsc a sandbox's writes are not in its layer on the host.
# runsc keeps them in an overlay of its own inside the sandbox
# (`--overlay2=root:self`, its default), so they are in the checkpoint image
# and nowhere else. Detach archived the layer, which was empty (232 bytes,
# one entry), and dropped the image. The sandbox came back from its template:
# files gone, deleted template files back.
#
# This check writes a file, deletes a template file and remakes a template
# directory, detaches, wakes, and looks; then does it a second time, so that
# what the first round brought back has to survive the second.
#
# Run as root on a machine with runsc. BIN names the sandstormd to check.
set -u
BIN=${BIN:-/home/ubuntu/sandstorm/target/release/sandstormd}
ROOT=/var/lib/sandstorm-dtf; PORT=18085; API="https://127.0.0.1:$PORT"
LOG=/tmp/sandstorm-dtf.log
P=""; ID=""; STK=""; TOK=""; pass=0; fail=0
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
# What the sandbox's files look like, on one line.
look(){ X 'echo "proof=$(cat /root/proof 2>/dev/null) motd=$([ -e /etc/motd ] && echo there || echo gone) old=$(ls -A /opt/old 2>/dev/null | tr "\n" ",") second=$(cat /root/second 2>/dev/null)"'; }
# Wait until the sandbox takes a command, then print `look`.
answer(){ local end=$((SECONDS + $1)) got=""
  while [ $SECONDS -lt $end ]; do got=$(look); [ -n "$got" ] && break; sleep 1; done; echo "$got"; }
# Detach, wait until nothing of the sandbox is left on the node, and wake it.
cycle(){
  A -X POST -d '{"tier":"detached"}' "$API/v1/sandboxes/$ID/tier" -o /dev/null
  local gone=no
  for _ in $(seq 1 1200); do
    [ -f "$ROOT/volumes/$ID/_archive/layer.tar.zst" ] && [ ! -e "$ROOT/work/bundles/$ID" ] && { gone=yes; break; }; sleep 0.1
  done
  [ "$gone" = yes ] && ok "detached: an archive of $(stat -c %s "$ROOT/volumes/$ID/_archive/layer.tar.zst") bytes in the volume, nothing left on the node" \
                    || { bad "not detached within 120 s: $(A "$API/v1/sandboxes/$ID" | field last_error | cut -c1-200)"; return 1; }
  A -X POST "$API/v1/sandboxes/$ID/touch" -o /dev/null
}
cleanup(){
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
cleanup 2>/dev/null

TPL=$ROOT/work/templates/dtf/rootfs
mkdir -p "$TPL"/{proc,dev,sys,tmp,etc,var,root,usr,lib,lib64,bin,sbin,opt/old}
printf 'root:x:0:0:root:/root:/bin/sh\n' > "$TPL/etc/passwd"
echo "from the template" > "$TPL/etc/motd"
echo "from the template" > "$TPL/opt/old/one"
"$BIN" serve --master --node --bind "127.0.0.1:$PORT" --state-db "$ROOT/state.db" \
  --pki-dir "$ROOT/pki" --work-dir "$ROOT/work" --volume-root "$ROOT/volumes" \
  --runsc-root "$ROOT/runsc" --node-id dtf-1 \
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
A -X POST -d '{"name":"dtf","rootfs":"rootfs","spec":{"args":["/bin/sleep","infinity"],"memory_max_mib":256}}' "$API/v1/templates" -o /dev/null
V=$(A -X POST -d '{"template":"dtf"}' "$API/v1/sandboxes")
ID=$(echo "$V" | field id); STK=$(echo "$V" | field token)
[ -n "$ID" ] || { bad "no sandbox was created: $V"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }
answer 90 >/dev/null
FILE=$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')
X "echo $FILE > /root/proof; rm -f /etc/motd; rm -rf /opt/old; mkdir /opt/old; echo new > /opt/old/two" >/dev/null
WANT="proof=$FILE motd=gone old=two, second="
[ "$(look)" = "$WANT" ] && ok "hot: sandbox $ID wrote a file, deleted a template file and remade a template directory" \
  || { bad "the sandbox did not take the changes: $(look)"; echo "=== verdict: $pass passed, $fail failed ==="; exit 1; }

echo
echo "=== detached and woken ==="
if cycle; then
  GOT=$(answer 120)
  [ -n "$GOT" ] && ok "the sandbox takes commands again" || bad "the sandbox takes no command within 120 s: $(A "$API/v1/sandboxes/$ID" | field last_error | cut -c1-200)"
  [ "$GOT" = "$WANT" ] && ok "its file is there, the deleted file is still gone, the directory holds only the new entry" \
                       || bad "the files are not as they were left (wanted '$WANT', found '$GOT')"
fi

echo
echo "=== a second time, with more changes ==="
if [ "$fail" -ne 0 ]; then
  echo "  SKIP  not run: the first round did not keep the files"
else
  X "echo again > /root/second; rm -f /root/proof" >/dev/null
  WANT="proof= motd=gone old=two, second=again"
  [ "$(look)" = "$WANT" ] || bad "the sandbox did not take the second changes: $(look)"
  if cycle; then
    GOT=$(answer 120)
    [ "$GOT" = "$WANT" ] && ok "the new file is there, the file deleted in the second round is gone, the first round's changes hold" \
                         || bad "the files are not as they were left (wanted '$WANT', found '$GOT')"
  fi
fi

echo
echo "=== node log warnings ==="
sed 's/\x1b\[[0-9;]*m//g' "$LOG" | grep -E 'WARN|ERROR' | tail -4 | cut -c1-220 | sed 's/^/  /' || echo "  (none)"
echo
echo "=== verdict: $pass passed, $fail failed ==="
[ "$fail" -eq 0 ]
