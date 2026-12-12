#!/usr/bin/env bash
set -o pipefail
# Kairo's computer worker.
# - starts .kairo/server.py (local API server on 127.0.0.1:7860)
# - opens a free Cloudflare quick tunnel to it
# - publishes the live URL to main:status.json AND to the kairo-url branch
# - supervises server + tunnel forever and re-publishes whenever the URL changes

# Resolve the repo dir BEFORE copying ourselves elsewhere.
if [ -z "${KAIRO_REPO_DIR:-}" ]; then
  KAIRO_REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
  export KAIRO_REPO_DIR
fi
REPO_DIR="$KAIRO_REPO_DIR"
D="$HOME/.kairo"; mkdir -p "$D"; chmod 700 "$D" 2>/dev/null || true
# per-machine key: use KAIRO_SECRET if given, else the locally stored secret
if [ -z "${KAIRO_SECRET:-}" ] && [ -f "$D/secret" ]; then
  KAIRO_SECRET=$(cat "$D/secret")
  export KAIRO_SECRET
fi
if [ -n "${KAIRO_SECRET:-}" ]; then
  printf '%s' "$KAIRO_SECRET" > "$D/secret"
  chmod 600 "$D/secret" 2>/dev/null || true
  python3 -c "import hashlib,sys;print(hashlib.sha256(sys.argv[1].strip().encode()).hexdigest())" "$KAIRO_SECRET" > "$D/key.sha256"
  chmod 600 "$D/key.sha256" 2>/dev/null || true
fi
if [ ! -f "$D/share" ]; then
  python3 -c "import secrets;print(secrets.token_hex(12))" > "$D/share" 2>/dev/null || true
  chmod 600 "$D/share" 2>/dev/null || true
fi

# Run from a stable copy: updating .kairo/start.sh while bash is executing it can corrupt the script.
if [ "${KAIRO_REEXEC:-0}" != "1" ]; then
  export KAIRO_REEXEC=1
  if cp -f "$0" "$D/start.sh" 2>/dev/null; then
    exec bash "$D/start.sh" "$@"
  fi
fi

cd "$REPO_DIR" || exit 1
exec 9>"$D/worker.lock"
if ! flock -n 9; then echo "another worker already running"; exit 0; fi

for pid in $(pgrep -f '^python3 .*\.kairo/server\.py$' || true); do kill "$pid" 2>/dev/null || true; done
for pid in $(pgrep -f 'cloudflared tunnel --no-autoupdate --url' || true); do kill "$pid" 2>/dev/null || true; done
for pid in $(pgrep -f 'bash .*start\.sh' || true); do
  if [ "$pid" != "$$" ] && [ "$pid" != "$PPID" ]; then kill "$pid" 2>/dev/null || true; fi
done
sleep 2

exec >>"$D/start.log" 2>&1
echo "=== worker start $(date -Is) ==="
echo "repo=$REPO_DIR"
WORKER_STARTED=$(date +%s)
SERVER=""; TUN=""; URL=""; PUBLISHED_URL=""; LAST_PUB=0

cleanup() {
  trap - EXIT INT TERM
  for pid in "$TUN" "$SERVER"; do
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then kill "$pid" 2>/dev/null || true; fi
  done
  for pid in "$TUN" "$SERVER"; do
    if [[ "$pid" =~ ^[0-9]+$ ]]; then wait "$pid" 2>/dev/null || true; fi
  done
  if [ "$(cat "$D/worker.pid" 2>/dev/null || true)" = "$$" ]; then rm -f "$D/worker.pid"; fi
}
printf '%s\n' "$$" > "$D/worker.pid"
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# newest worker code from GitHub (safe: we execute the copy, not this file)
git fetch -q origin main:refs/remotes/origin/main 2>&1 | tail -3 || true
git checkout -q origin/main -- .kairo 2>&1 | tail -3 || true
ls -l .kairo | head -20

dump_json() {
  python3 - "$1" "$2" "$WORKER_STARTED" <<'PY' >>"$D/py.err" 2>&1
import json,sys,os,time
target=sys.argv[1]; msg=sys.argv[2]; started=int(sys.argv[3])
url=""
try:
    url=open(os.path.expanduser("~/.kairo/url.txt")).read().strip()
except Exception:
    pass
log=""
try:
    with open(os.path.expanduser("~/.kairo/start.log"),"rb") as f:
        log=f.read()[-4000:].decode("utf-8","replace")
except Exception:
    pass
cs=os.environ.get("CODESPACE_NAME","")
if not cs:
    try:
        cs=open(os.path.expanduser("~/.kairo/codespace.name")).read().strip()
    except Exception:
        pass
data={"url":url,"started":started,"message":msg,"codespace":cs,"time":time.time(),"log":log}
open(target,"w").write(json.dumps(data))
PY
}

# --- publish to the kairo-url branch ---
push_files() {
  local b1 b2 tree commit
  b1=$(git hash-object -w "$D/url.json") || return 1
  b2=$(git hash-object -w "$D/status.json") || return 1
  tree=$(printf '100644 blob %s\turl.json\n100644 blob %s\tstatus.json\n' "$b1" "$b2" | git mktree) || return 1
  commit=$(git -c user.name=Kairo -c user.email=kairo@users.noreply.github.com commit-tree "$tree" -m "Kairo computer link") || return 1
  for i in 1 2 3 4 5 6; do
    if git push -q -f origin "$commit:refs/heads/kairo-url"; then echo "pushed $commit to kairo-url"; return 0; fi
    echo "kairo-url push attempt $i failed"; sleep 4
  done
  echo "PUSH FAILED (kairo-url)"
  return 1
}

# --- publish status.json to main (this is the file the Vela app reads) ---
push_main_status() {
  local blob tree commit idx="$D/main-index"
  blob=$(git hash-object -w "$D/status.json") || return 1
  rm -f "$idx"
  for i in 1 2 3 4 5; do
    GIT_INDEX_FILE="$idx" git read-tree origin/main || { sleep 4; continue; }
    GIT_INDEX_FILE="$idx" git update-index --add --cacheinfo 100644 "$blob" status.json || { sleep 4; continue; }
    tree=$(GIT_INDEX_FILE="$idx" git write-tree) || { sleep 4; continue; }
    commit=$(git -c user.name=Kairo -c user.email=kairo@users.noreply.github.com commit-tree "$tree" -p origin/main -m "Kairo computer status") || { sleep 4; continue; }
    if git push -q origin "$commit:refs/heads/main"; then
      echo "main status pushed $commit"; rm -f "$idx"; git fetch -q origin main:refs/remotes/origin/main || true; return 0
    fi
    echo "main push attempt $i failed"
    git fetch -q origin main:refs/remotes/origin/main || true
    sleep 4
  done
  rm -f "$idx"
  echo "MAIN PUSH FAILED"
  return 1
}

publish_all() {
  local msg="$1"
  dump_json "$D/status.json" "$msg"
  dump_json "$D/url.json" "$msg"
  push_files || echo "kairo-url publish failed"
  push_main_status || echo "main status publish failed"
}

CF="$D/cloudflared"
while true; do
  if [ ! -x "$CF" ]; then
    echo "downloading cloudflared"
    curl -fsSL --retry 3 -o "$CF.part" https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 && mv "$CF.part" "$CF" && chmod +x "$CF" || { echo "cloudflared download FAILED"; sleep 20; continue; }
  fi
  if [ -z "$SERVER" ] || ! kill -0 "$SERVER" 2>/dev/null; then
    echo "starting server"
    python3 .kairo/server.py >>"$D/server.log" 2>&1 & SERVER=$!
    sleep 3
    if ! kill -0 "$SERVER" 2>/dev/null; then
      echo "server died"; wait "$SERVER" 2>/dev/null || true; SERVER=""
      publish_all "server died"
      sleep 5
      continue
    fi
  fi
  if [ -z "$TUN" ] || ! kill -0 "$TUN" 2>/dev/null || [ -z "$URL" ]; then
    : > "$D/tunnel.log"
    "$CF" tunnel --no-autoupdate --url http://127.0.0.1:7860 >>"$D/tunnel.log" 2>&1 & TUN=$!
    URL=""
    for i in $(seq 1 120); do
      URL=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$D/tunnel.log" | head -1)
      [ -n "$URL" ] && break
      if ! kill -0 "$TUN" 2>/dev/null; then break; fi
      sleep 1
    done
    echo "tunnel url=$URL"
    if [ -n "$URL" ]; then
      printf '%s' "$URL" > "$D/url.txt"
      publish_all "online"
      PUBLISHED_URL="$URL"; LAST_PUB=$(date +%s)
    else
      publish_all "tunnel pending"
    fi
  else
    if curl -fsS --max-time 20 "$URL" >/dev/null 2>&1; then
      if [ $(( $(date +%s) - LAST_PUB )) -ge 120 ]; then publish_all "online"; LAST_PUB=$(date +%s); fi
    else
      echo "tunnel unhealthy, restarting"
      kill "$TUN" 2>/dev/null || true
      TUN=""; URL=""
    fi
  fi
  sleep 10
done
