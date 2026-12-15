#!/usr/bin/env bash
# Install Freehand with the github-copilot provider patch from this repo.
# Usage: freehand-patch/install-freehand.sh [checkout-dir]   (default ~/.local/src/freehand)
# Clones microsoft/FreeHand, applies the patch on latest main (falls back to the tested
# base commit if it no longer applies), and installs it as a uv tool.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DIR="${1:-$HOME/.local/src/freehand}"
PATCH="$HERE/0001-github-copilot-provider.patch"
command -v uv >/dev/null || { echo "need uv: https://docs.astral.sh/uv/" >&2; exit 1; }
if [ ! -d "$DIR/.git" ]; then
  git clone https://github.com/microsoft/FreeHand "$DIR"
fi
cd "$DIR"
git fetch -q origin
git checkout -q -B github-copilot-provider origin/main
if ! git -c user.name=installer -c user.email=installer@localhost am -q --3way "$PATCH"; then
  git am --abort || true
  echo "patch doesn't apply to latest main; using tested base $(cat "$HERE/BASE_COMMIT")" >&2
  git checkout -q -B github-copilot-provider "$(cat "$HERE/BASE_COMMIT")"
  git -c user.name=installer -c user.email=installer@localhost am -q "$PATCH"
fi
uv tool install --force --python 3.12 "freehand-ai[copilot] @ $DIR"
echo "Installed. Check: freehand models --provider github-copilot"
echo "Don't run 'freehand update' (it replaces this build with PyPI). Re-run this script to update."
