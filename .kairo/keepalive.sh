#!/usr/bin/env bash
# Kairo computer keepalive.
# Run by .github/workflows/keepalive.yml on GitHub's runner (public repo = reliable cron).
# Purpose:
#   1. SSH into the existing Codespace (this connection also resets its 90-minute idle timer).
#   2. Start the worker ONLY if it is not already running (do not kill a healthy worker/tunnel).
#   3. Verify the published tunnel URL answers HTTP 200.
set -uo pipefail

CODESPACE_REPO="${CODESPACE_REPO:-RIN425/Kairo-workspace-}"
PUBLISH_REPO="${PUBLISH_REPO:-$CODESPACE_REPO}"

if [ -z "${CODESPACE_PAT:-}" ]; then
  echo "::error::secret CODESPACE_PAT is missing"
  exit 1
fi
export GH_TOKEN="$CODESPACE_PAT"

NAME="${CODESPACE_NAME:-}"
if [ -z "$NAME" ]; then
  NAME=$(gh codespace list --json name,displayName --jq '.[] | select(.displayName=="kairo-computer") | .name' 2>/dev/null | head -1)
fi
if [ -z "$NAME" ]; then
  NAME=$(gh codespace list --json name --jq '.[0].name' 2>/dev/null | head -1)
fi
if [ -z "$NAME" ]; then
  echo "::error::no Codespace found for this account"
  exit 1
fi
echo "codespace=$NAME"

# Start the Codespace if it is stopped, then wait for it to accept SSH.
STATE=$(gh codespace list --json name,state --jq ".[] | select(.name==\"$NAME\") | .state" 2>/dev/null | head -1 || true)
echo "codespace state=${STATE:-unknown}"
if [ "$STATE" = "Shutdown" ] || [ "$STATE" = "Stopped" ]; then
  echo "starting codespace $NAME"
  gh codespace ssh -c "$NAME" -- true >/dev/null 2>&1 || \
    gh api "user/codespaces/$NAME/start" -X POST >/dev/null 2>&1 || true
  for i in $(seq 1 20); do
    sleep 15
    S=$(gh codespace list --json name,state --jq ".[] | select(.name==\"$NAME\") | .state" 2>/dev/null | head -1 || true)
    echo "  state now=${S:-unknown}"
    [ "$S" = "Available" ] && break
  done
fi

cat > /tmp/kairo-keepalive-remote.sh <<'EOS'
#!/usr/bin/env bash
set -uo pipefail
REPO_DIR="${REPO_DIR:-/workspaces/Kairo-workspace-}"
cd "$REPO_DIR" || exit 1
mkdir -p "$HOME/.kairo"

worker_alive() {
  pgrep -f 'python3 .*\.kairo/server\.py' >/dev/null 2>&1
}
tunnel_alive() {
  pgrep -f 'cloudflared tunnel --no-autoupdate --url' >/dev/null 2>&1
}

if worker_alive && tunnel_alive; then
  echo "KEEPALIVE: worker already healthy - left untouched"
else
  echo "KEEPALIVE: worker/tunnel not running - starting it"
  git fetch -q origin main 2>&1 | tail -2 || true
  git checkout -q -f origin/main -- .kairo 2>&1 | tail -2 || true
  chmod +x .kairo/*.sh 2>/dev/null || true
  if [ -n "${KAIRO_PAT:-}" ]; then
    printf 'https://x-access-token:%s@github.com\n' "$KAIRO_PAT" > "$HOME/.kairo/git-credentials"
    chmod 600 "$HOME/.kairo/git-credentials"
    git config --global credential.helper "store --file=$HOME/.kairo/git-credentials"
  fi
  printf '%s' "${CS_NAME:-}" > "$HOME/.kairo/codespace.name"
  export CODESPACE_NAME="${CS_NAME:-}"
  setsid nohup bash .kairo/start.sh > /tmp/kairo-worker.log 2>&1 &
  for i in $(seq 1 30); do
    sleep 5
    worker_alive && tunnel_alive && break
  done
fi

echo "--- worker alive: $(worker_alive && echo yes || echo no) ---"
echo "--- tunnel alive: $(tunnel_alive && echo yes || echo no) ---"
echo "--- url.txt ---"; cat "$HOME/.kairo/url.txt" 2>/dev/null || true; echo
echo "--- start.log tail ---"; tail -25 "$HOME/.kairo/start.log" 2>/dev/null || true
EOS

B64=$(base64 -w0 /tmp/kairo-keepalive-remote.sh)
gh codespace ssh -c "$NAME" -- "echo $B64 | base64 -d > /tmp/kairo-keepalive-remote.sh && KAIRO_PAT='$CODESPACE_PAT' CS_NAME='$NAME' REPO_DIR='/workspaces/Kairo-workspace-' bash /tmp/kairo-keepalive-remote.sh" || echo "::warning::codespace ssh returned non-zero"

# Verify the URL published by the worker actually answers.
for i in $(seq 1 8); do
  URL=$(gh api "repos/$PUBLISH_REPO/contents/status.json?ref=main" --jq '.content' 2>/dev/null | base64 -d 2>/dev/null | python3 -c 'import sys,json
try:
  print(json.load(sys.stdin).get("url",""))
except Exception:
  print("")' 2>/dev/null || true)
  if [ -n "$URL" ]; then
    echo "published url=$URL"
    CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 "$URL" || true)
    echo "http code=$CODE"
    if [ "$CODE" = "200" ]; then
      echo "HEALTHY worker online at $URL"
      exit 0
    fi
  else
    echo "no published url yet"
  fi
  sleep 15
done

echo "::warning::worker URL not healthy yet"
exit 0
