#!/usr/bin/env bash
# PO token provider for YouTube.
# yt-dlp asks it for a proof-of-origin token, so YouTube is less likely to answer
# a datacenter IP with «Sign in to confirm you're not a bot».
# Never fails the job: without it the bot still works on the other sources.
set -u

VERSION="2.0.2"
DIR="$HOME/bgutil-ytdlp-pot-provider"

if [ ! -d "$DIR/server" ]; then
  git clone --depth 1 --branch "$VERSION" \
    https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git "$DIR" \
    || { echo "pot: clone failed"; exit 0; }
fi

cd "$DIR/server" || { echo "pot: no server folder"; exit 0; }
npm ci --silent || { echo "pot: npm ci failed"; exit 0; }
npx --yes tsc || { echo "pot: build failed"; exit 0; }

nohup node build/main.js > "$HOME/pot-server.log" 2>&1 &
sleep 3
echo "--- pot server log ---"
tail -5 "$HOME/pot-server.log" 2>/dev/null || true
