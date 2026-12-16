#!/usr/bin/env bash
# Prepare ci/.cache: the pinned Klipper fork, the pinned BlocksScreen source and a Python 3.11 venv.
# Env: KLIPPER_SRC / BS_SRC=<local clone> skip a network clone; CI_VENV=<venv> reuses one; CI_CACHE overrides .cache.
set -euo pipefail
CI=$(cd "$(dirname "$0")" && pwd)
# shellcheck source-path=SCRIPTDIR source=pins.env
. "$CI/pins.env"
C=${CI_CACHE:-$CI/.cache}
log() { echo "bootstrap: $*" >&2; }
# Subdirs of $C get rm -rf'd below: never adopt a non-empty CI_CACHE that bootstrap did not create.
if [ -n "${CI_CACHE:-}" ] && [ -n "$(ls -A "$C" 2>/dev/null)" ] && [ ! -f "$C/.rf50-ci-cache" ]; then
  log "refusing CI_CACHE=$C: not empty and not an RF50 CI cache"; exit 1
fi
mkdir -p "$C" && touch "$C/.rf50-ci-cache"
# One bootstrap or run_tests per cache at a time: both rewrite its klipper/ and run/ trees in place.
exec 9>"$C/.lock"
flock -n 9 || { log "waiting for another run on $C"; flock 9; }
rm -f "$C/pins.env"  # written last, so an interrupted bootstrap reads as stale

# export <url> <src> <ref> <dest> [path]: a pristine tree at ref (git archive ignores working-copy edits).
export_ref() {
  local url=$1 src=$2 ref=$3 dest=$4
  shift 4
  if [ ! -d "$src/.git" ]; then
    log "cloning $url"
    git clone --quiet --filter=blob:none --no-checkout "$url" "$src"
  fi
  git -C "$src" cat-file -e "$ref^{commit}" 2>/dev/null || git -C "$src" fetch --quiet origin "$ref"
  rm -rf "${dest:?}" && mkdir -p "$dest"
  git -C "$src" archive "$ref" "$@" | tar -x -C "$dest"
}

# 1. Klipper fork at the pin.
KSRC=${KLIPPER_SRC:-$C/klipper-src}
export_ref "$KLIPPER_URL" "$KSRC" "$KLIPPER_REF" "$C/klipper"
# An archive has no .git for klippy's version lookup.
git -C "$KSRC" describe --always --tags --long "$KLIPPER_REF" >"$C/klipper/klippy/.version"

# 2. BlocksScreen package at the pin, for the contract test.
export_ref "$BS_URL" "${BS_SRC:-$C/bs-src}" "$BS_PIN" "$C/bs" BlocksScreen

# 3. Venv: the fork's own klippy requirements, plus numpy which beacon.py imports.
VENV=${CI_VENV:-$C/venv}
REQ=$C/klipper/scripts/klippy-requirements.txt
want=$( (cat "$REQ"; echo "numpy==$NUMPY_VERSION") | sha256sum | cut -d' ' -f1)
[ -x "$VENV/bin/python" ] || { log "creating venv $VENV"; "$PYTHON" -m venv "$VENV"; }
# Stamp only after pip succeeds, so changed requirements or a half-done install re-run it.
if [ "$(cat "$VENV/.rf50-ci-req" 2>/dev/null)" != "$want" ]; then
  log "installing klippy requirements into $VENV"
  "$VENV/bin/pip" install --quiet -r "$REQ" "numpy==$NUMPY_VERSION"
  echo "$want" >"$VENV/.rf50-ci-req"
fi
"$VENV/bin/python" -c 'import sys; assert sys.version_info[:2] == (3, 11), sys.version' || {
  log "venv must be Python 3.11 (the RF50 runs 3.11.2)"; exit 1; }
echo "$VENV" >"$C/venv.path"
cp "$CI/pins.env" "$C/pins.env"
log "ready: $C"
