#!/usr/bin/env bash
# Keep the bot's SQLite state between the short GitHub Actions runs.
# The state lives on the "state" branch of the same repository.
set -u

REPO_URL="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
STATE_DIR=".state-tmp"
mkdir -p data

case "${1:-}" in
  restore)
    rm -rf "$STATE_DIR"
    if git clone -q --depth 1 --branch state "$REPO_URL" "$STATE_DIR" 2>/dev/null; then
      if [ -f "$STATE_DIR/state.db" ]; then
        cp "$STATE_DIR/state.db" data/state.db
        echo "state restored ($(du -h data/state.db | cut -f1))"
      else
        echo "state branch has no database yet"
      fi
      if [ -f "$STATE_DIR/nagyz_stats.json" ]; then
        mkdir -p nagyz/data
        cp "$STATE_DIR/nagyz_stats.json" nagyz/data/stats.json
        echo "nagyz state restored"
      fi
    else
      echo "no state branch yet"
    fi
    rm -rf "$STATE_DIR"
    ;;

  save)
    if [ ! -f data/state.db ] && [ ! -f nagyz/data/stats.json ]; then
      echo "nothing to save"
      exit 0
    fi
    rm -rf "$STATE_DIR"
    if ! git clone -q --depth 1 --branch state "$REPO_URL" "$STATE_DIR" 2>/dev/null; then
      mkdir -p "$STATE_DIR"
      git -C "$STATE_DIR" init -q
      git -C "$STATE_DIR" checkout -q -b state
    fi
    git -C "$STATE_DIR" config user.name "music-bot"
    git -C "$STATE_DIR" config user.email "music-bot@users.noreply.github.com"
    added=""
    if [ -f data/state.db ]; then
      cp data/state.db "$STATE_DIR/state.db"
      git -C "$STATE_DIR" add state.db
      added="yes"
    fi
    if [ -f nagyz/data/stats.json ]; then
      cp nagyz/data/stats.json "$STATE_DIR/nagyz_stats.json"
      git -C "$STATE_DIR" add nagyz_stats.json
      added="yes"
    fi
    if [ -z "$added" ]; then
      echo "nothing to save"
      rm -rf "$STATE_DIR"
      exit 0
    fi
    git -C "$STATE_DIR" commit -q -m "state update $(date -u +%FT%TZ)" || echo "state unchanged"
    git -C "$STATE_DIR" push -q --force "$REPO_URL" state && echo "state saved" || echo "state push failed"
    rm -rf "$STATE_DIR"
    ;;

  *)
    echo "usage: state.sh restore|save"
    exit 1
    ;;
esac
