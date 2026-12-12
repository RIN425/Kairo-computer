#!/usr/bin/env bash
# Wake the Kairo computer worker inside its existing Codespace, then verify it is online.
# Run by .github/workflows/wake-worker.yml on GitHub's runner.
set -uo pipefail
REPO="${REPO:-}"
if [ -z "$REPO" ]; then
  REPO=$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)
fi
[ -z "$REPO" ] && REPO="unknown"

# CODESPACE_PAT is optional: a public repo may use the Codespace's own token.
if [ -z "${CODESPACE_PAT:-}" ]; then
  echo "::notice::CODESPACE_PAT not set - using the Codespace's native token"
fi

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

cat > /tmp/kairo-wake-remote.sh <<'EOS'
#!/usr/bin/env bash
set -uo pipefail
cd "$(git rev-parse --show-toplevel 2>/dev/null || pwd)" || exit 1
git fetch -q origin main || true
git checkout -q -f origin/main -- .kairo || true
chmod +x .kairo/*.sh 2>/dev/null || true
mkdir -p "$HOME/.kairo"

# give the worker push access (Codespaces git creds are read-only by default)
if [ -n "${KAIRO_PAT:-}" ]; then
  printf 'https://x-access-token:%s@github.com\n' "$KAIRO_PAT" > "$HOME/.kairo/git-credentials"
  chmod 600 "$HOME/.kairo/git-credentials"
  git config --global credential.helper "store --file=$HOME/.kairo/git-credentials"
fi

if [ -n "${CS_NAME:-}" ]; then
  printf '%s' "$CS_NAME" > "$HOME/.kairo/codespace.name"
  export CODESPACE_NAME="$CS_NAME"
fi

# stop any old worker, then start the fixed one
pkill -f 'bash .*start\.sh' || true
sleep 3
setsid nohup bash .kairo/start.sh > /tmp/kairo-worker.log 2>&1 &
sleep 45

echo "--- kairo-worker.log ---"; tail -40 /tmp/kairo-worker.log 2>/dev/null
echo "--- start.log ---"; tail -60 "$HOME/.kairo/start.log" 2>/dev/null
echo "--- tunnel.log ---"; tail -40 "$HOME/.kairo/tunnel.log" 2>/dev/null
echo "--- url.txt ---"; cat "$HOME/.kairo/url.txt" 2>/dev/null || true; echo
EOS

B64=$(base64 -w0 /tmp/kairo-wake-remote.sh)
gh codespace ssh -c "$NAME" -- "echo $B64 | base64 -d > /tmp/kairo-wake-remote.sh && KAIRO_PAT='$CODESPACE_PAT' CS_NAME='$NAME' bash /tmp/kairo-wake-remote.sh" || echo "::warning::codespace ssh returned non-zero"

# verify the URL published to main:status.json is actually alive
for i in $(seq 1 10); do
  URL=$(gh api "repos/$REPO/contents/status.json?ref=main" --jq '.content' 2>/dev/null | base64 -d 2>/dev/null | python3 -c 'import sys,json
try:
  print(json.load(sys.stdin).get("url",""))
except Exception:
  print("")' 2>/dev/null || true)
  echo "published url=$URL"
  if [ -n "$URL" ] && curl -fsS --max-time 20 "$URL" >/dev/null 2>&1; then
    echo "HEALTHY worker online at $URL"
    exit 0
  fi
  sleep 20
done

echo "::warning::worker URL not healthy yet"
exit 0
