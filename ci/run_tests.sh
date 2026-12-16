#!/usr/bin/env bash
# Run the RF50 batch-mode tests: the real config on the pinned Klipper fork, no hardware. Run bootstrap.sh first.
# Usage: run_tests.sh [path/to/<real|stub|fail>/<name>.test ...]   (default: every test plus the generated contract test)
# Config: CONFIG_DIR, else the repo this ci/ sits in, else CONFIG_REPO (~/dev/RF50-Klipper) at CONFIG_REF (origin/dev).
# Contract: BS_DIR (a BlocksScreen/ package dir) overrides the pinned BlocksScreen source.
set -uo pipefail
CI=$(cd "$(dirname "$0")" && pwd)
C=${CI_CACHE:-$CI/.cache}
TIMEOUT=${TEST_TIMEOUT:-120}  # test_klippy.py has none; a probe wait with no samples hangs forever
[ -f "$C/.rf50-ci-cache" ] || { echo "run_tests: no cache at $C, run bootstrap.sh" >&2; exit 2; }
# Same lock as bootstrap.sh: concurrent runs would share run/, the plugin copies and klipper/_test_.log.
exec 9>"$C/.lock"
flock -n 9 || { echo "run_tests: waiting for another run on $C" >&2; flock 9; }
cmp -s "$C/pins.env" "$CI/pins.env" || { echo "run_tests: cache missing or stale, run bootstrap.sh" >&2; exit 2; }
# shellcheck source-path=SCRIPTDIR source=pins.env
. "$CI/pins.env"
VENV=$(cat "$C/venv.path")
K=$C/klipper R=$C/run
# Resolve paths before the runs cd away; ci/tests/* maps to the staged copy beside its ci.cfg.
tests=()
for t in "$@"; do
  p=$(realpath -e "$t") || { echo "run_tests: no such test: $t" >&2; exit 2; }
  tests+=("${p/#"$CI"\/tests\//$R/tests/}")
done
rm -rf "${R:?}" && mkdir -p "$R/config" "$R/gcodes" "$R/logs"
cp "$CI"/gcodes/*.gcode "$R/gcodes/"  # virtual_sdcard root, for SDCARD_PRINT_FILE tests

# Re-copy the CI plugins every run so edits never test a stale copy.
cp "$CI/klipper_plugins/"*.py "$K/klippy/extras/"

# Stage a scratch copy of the config so runtime writes (e.g. save_variables) never touch the source.
stage() { tar -C "$1" --exclude=./ci --exclude=./.git -cf - . | tar -x -C "$R/config"; }
if [ -n "${CONFIG_DIR:-}" ]; then
  stage "$CONFIG_DIR" || exit 2; src=$CONFIG_DIR
elif [ -f "$CI/../printer.cfg" ]; then
  stage "$CI/.." || exit 2; src="$(cd "$CI/.." && pwd)"
else
  repo=${CONFIG_REPO:-$HOME/dev/RF50-Klipper} ref=${CONFIG_REF:-origin/dev}
  git -C "$repo" archive "$ref" | tar -x -C "$R/config" || { echo "run_tests: cannot export $repo@$ref" >&2; exit 2; }
  src="$repo@$(git -C "$repo" rev-parse --short=8 "$ref")"
fi
[ -f "$R/config/printer.cfg" ] || { echo "run_tests: no printer.cfg in $src" >&2; exit 2; }
echo "run_tests: config $src, klipper ${KLIPPER_REF:0:8}"
cp "$R/config/variables.cfg" "$R/vars.cfg" 2>/dev/null || : >"$R/vars.cfg"

# One wrapper per tree, beside its tests: CI plugin first, the machine config, then batch-only overrides.
cp -a "$CI/tests" "$R/tests"
for tree in real stub fail; do
  beacon=$tree extra=
  [ $tree = fail ] && beacon=stub extra="[include fail.cfg]"
  cat >"$R/tests/$tree/ci.cfg" <<EOF
[ci_batch_shims]
beacon: $beacon
config_root: ../../config
missing_commands_allow: $CI/allow_missing_commands.txt
undefined_allow: $CI/allow_undefined.txt
[include ../../config/printer.cfg]
[mcu]
canbus_uuid: 000000000001
[mcu Toolhead]
canbus_uuid: 000000000002
[save_variables]
filename: $R/vars.cfg
[virtual_sdcard]
path: $R/gcodes
$extra
EOF
done

pass=0 fail=0
check() {  # check <name> <cmd...>: a non-test gate that counts like a test
  local name=$1; shift
  if "$@"; then pass=$((pass + 1)); echo "PASS $name"; else fail=$((fail + 1)); echo "FAIL $name"; fi
}
# test_klippy's SHOULD_FAIL passes on any error; expected errors go through CI_EXPECT_ERROR MATCH= instead.
check meta/no_should_fail bash -c '! grep -l "^SHOULD_FAIL" "$@"' _ "$CI"/tests/*/*.test
check meta/dicts "$VENV/bin/python" "$CI/tools/check_dicts.py" "$CI/dicts" "$CI/dicts/live-mcus.json"
if [ ${#tests[@]} -eq 0 ]; then
  bs=${BS_DIR:-$C/bs/BlocksScreen}
  [ -n "${BS_DIR:-}" ] && bs_rev="BS_DIR, not the pin" || bs_rev=${BS_PIN:0:8}
  echo "run_tests: contract from $bs ($bs_rev)"
  # A missing or broken contract must fail the run, never just drop the test.
  check real/contract-generator "$VENV/bin/python" "$CI/tools/contract_test.py" "$bs" "$CI/contract_skip.txt" \
    "$CI/contract_extra.txt" "$CI/contract_dynamic.txt" "$R/tests/real/contract.test"
  tests=("$R"/tests/*/*.test)
fi

for t in "${tests[@]}"; do
  tree=$(basename "$(dirname "$t")") name=$tree/$(basename "$t" .test)
  out=$R/logs/${name//\//_}.log
  case $tree in real | stub | fail) ;; *) fail=$((fail + 1)); echo "FAIL $name (tests live in real/, stub/ or fail/)"; continue ;; esac
  [ -f "$t" ] || continue  # contract.test when its generator failed
  (cd "$K" && timeout "$TIMEOUT" "$VENV/bin/python" scripts/test_klippy.py -k -d "$CI/dicts" "$t") >"$out" 2>&1
  rc=$?
  rm -f "$K/_test_.log"  # test_klippy already printed it into $out on failure
  if [ "$tree" = fail ]; then
    # Self-test of an exit check: passes only when the run fails with the declared text.
    expect=$(sed -n 's/^# CI_EXPECT_FAIL: //p' "$t")
    if [ -n "$expect" ] && [ $rc -ne 0 ] && [ $rc -ne 124 ] && grep -qF -- "$expect" "$out"; then
      pass=$((pass + 1)); echo "PASS $name"; continue
    fi
    fail=$((fail + 1)); echo "FAIL $name (rc $rc, expected a failure containing: ${expect:-no CI_EXPECT_FAIL line})"
    echo "     log: $out"; continue
  fi
  if [ $rc -eq 0 ]; then pass=$((pass + 1)); echo "PASS $name"; continue; fi
  fail=$((fail + 1))
  [ $rc -eq 124 ] && echo "FAIL $name (timeout ${TIMEOUT}s)" || echo "FAIL $name"
  grep -E "^(!! |Config error|Error|.*Error:|CI: |Unknown command)" "$out" | grep -v -e "^Error during test" -e "git version" -e "FileNotFoundError" -e "Error running git" | sort -u | head -8 | sed 's/^/     /'
  echo "     log: $out"
done
echo "run_tests: $pass passed, $fail failed"
[ $fail -eq 0 ]
