#!/usr/bin/env bash
# Deploy the agent. The TTS cache is kept: it stays valid across deploys (it depends only on the
# wording, voice and model), and refilling it costs ElevenLabs credits.
#
#   ./scripts/deploy.sh           deploy, keep the cache
#   ./scripts/deploy.sh --clear   deploy, then delete every stored line (for a fresh test of the cache)
set -euo pipefail
cd "$(dirname "$0")/.."
set -a
. ./.env.local
set +a
uv run lk agent deploy
if [ "${1:-}" = "--clear" ]; then
  uv run python scripts/prerender_tts.py --clear
fi
