#!/usr/bin/env bash
# Kairo's computer: runs on every Codespace start (devcontainer postStartCommand).
# 1) fetch the newest worker files from origin/main
# 2) make sure python3/curl/git exist
# 3) launch the worker (it opens its own cloudflared tunnel and publishes
#    url.json + status.json to the "kairo-url" branch)
export DEBIAN_FRONTEND=noninteractive
# repo root = parent of this script's folder (works for any repo name)
cd "$(dirname "$0")/.." || exit 1
REPO=$(pwd)
D="$HOME/.kairo"; mkdir -p "$D"; chmod 700 "$D" 2>/dev/null || true
# generate the per-machine API secret on first boot (never committed)
if [ -z "${KAIRO_SECRET:-}" ] && [ ! -f "$D/secret" ]; then
  KAIRO_SECRET=$(python3 -c "import secrets;print(secrets.token_hex(32))")
fi
if [ -n "${KAIRO_SECRET:-}" ]; then
  printf '%s' "$KAIRO_SECRET" > "$D/secret"; chmod 600 "$D/secret" 2>/dev/null || true
  python3 -c "import hashlib,sys;print(hashlib.sha256(sys.argv[1].strip().encode()).hexdigest())" "$KAIRO_SECRET" > "$D/key.sha256"
  chmod 600 "$D/key.sha256" 2>/dev/null || true
  export KAIRO_SECRET
fi
if [ ! -f "$D/share" ]; then
  python3 -c "import secrets;print(secrets.token_hex(12))" > "$D/share" 2>/dev/null || true
  chmod 600 "$D/share" 2>/dev/null || true
fi
echo "setup start $(date -Is) pwd=$(pwd)"
git fetch -q origin main 2>&1 | tail -3
git checkout -q -f origin/main -- .kairo 2>&1 | tail -3 || true
chmod +x .kairo/*.sh 2>/dev/null || true
apt-get update -qq >/dev/null 2>&1 || echo "apt update skipped"
for p in python3 curl git ca-certificates; do
  apt-get install -y -qq "$p" >/dev/null 2>&1 || echo "could not install $p"
done
setsid nohup bash .kairo/start.sh >/tmp/kairo-boot.log 2>&1 &
sleep 3
echo "setup done $(date)"
exit 0
