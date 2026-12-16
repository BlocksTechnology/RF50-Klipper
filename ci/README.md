# RF50 batch-mode Klipper CI

Boots the real RF50 config on the pinned BlocksTechnology Klipper fork with no hardware, using Klipper's batch mode and
`scripts/test_klippy.py` (the method Klipper's own CI uses), then drives it with G-code tests.

```
ci/bootstrap.sh                                # once per pin change: Klipper and BlocksScreen at their pins, venv -> ci/.cache/
ci/run_tests.sh                                # every test plus the generated BlocksScreen contract test; exit 1 on any failure
ci/run_tests.sh ci/tests/stub/home_jog.test    # selected tests only
```

## Layout

| Path | What |
|---|---|
| `pins.env` | Klipper fork commit, the BlocksScreen commit the contract is audited at, and numpy (for `beacon.py`); the cache is rebuilt when it changes |
| `tests/real/` | runs with the fork's real `beacon.py`: config check (`config.test`), harness self-tests (`harness.test`), generated contract |
| `tests/stub/` | runs with `klipper_plugins/ci_beacon_stub.py`; anything that moves needs it, since the real Beacon waits for samples batch mode never sends |
| `tests/fail/` | stub-tree self-tests of the exit checks: each must fail with the text on its `# CI_EXPECT_FAIL:` line; `fail.cfg` holds their macros |
| `klipper_plugins/ci_batch_shims.py` | CI-only Klipper extra: strict unknown commands, command trace, assertions, exit hold (see Test commands) |
| `klipper_plugins/ci_beacon_stub.py` | Beacon stand-in: flat bed at z=0, `BEACON_AUTO_CALIBRATE` homes Z and loads a `default` model |
| `dicts/` | MCU data dictionaries for `mcu`, `Toolhead`, `pi` and `beacon`, plus `live-mcus.json` (versions and constants read from a production RF50) |
| `contract_*.txt` | BlocksScreen contract inputs (see Contract) |
| `allow_missing_commands.txt` | commands a config macro calls that nothing defines, each with a reason |
| `allow_undefined.txt` | config files whose templates may render undefined values (vendored macro sets only) |
| `gcodes/` | `virtual_sdcard` root: a real OrcaSlicer RF50 print and its STL (see Print fixture) |
| `tools/` | contract scanner and generator, dict check, Beacon dict builder, Orca preset flattener |

`run_tests.sh` stages a scratch copy of the config (runtime writes such as `save_variables` never touch the source) and
writes one `ci.cfg` per tree: `[ci_batch_shims]` first, then `[include printer.cfg]`, then batch-only overrides
(CAN UUIDs, `save_variables`, `virtual_sdcard`; `fail/` also includes `fail.cfg`). Every test uses `CONFIG ci.cfg`.

## Test commands

Registered by `ci_batch_shims.py`:

| Command | Effect |
|---|---|
| `CI_ASSERT EXPR="<jinja>" [MSG=]` | fail unless the expression is true, evaluated against `printer` like a macro; an undefined name fails |
| `CI_ASSERT_COMMANDS CMDS=A,B` | fail unless each exact name is registered; runs nothing |
| `CI_ASSERT_RAN CMDS=A,B` | fail unless these ran in this order since `CI_TRACE_RESET`, nested macro lines included |
| `CI_ASSERT_NOT_RAN CMDS=A,B` | fail if any of these ran since `CI_TRACE_RESET` |
| `CI_TRACE_RESET` | start a new command trace |
| `CI_EXPECT_ERROR MATCH=<text> SCRIPT=<gcode>` | fail unless SCRIPT raises an error containing MATCH |
| `CI_WHEN EXPR="<jinja>" SCRIPT=<gcode>` | run SCRIPT once EXPR holds and every earlier `CI_WHEN` has run; checked after each G-code line (SD print lines included) and while the batch end is held; one that never holds fails the run |
| `CI_AT_EXIT SCRIPT=<gcode>` | run after the test file ends and any SD print finishes; an error fails the run |
| `CI_CHECK_MACROS` | fail on a command a config template calls that nothing registers (Klipper only notices when it runs) |
| `CI_SET_FILAMENT PRESENT=0\|1` | set every filament switch sensor; batch mode never reports pin states |
| `CI_MMU_PRINT_SYNC ENABLE=0\|1` | set Happy Hare's in-print gear sync |
| `CI_BEACON_MODEL NAME=<name>` | stub tree only: set the reported Beacon model; empty means no saved model |

Always on: an unknown command is an error (batch mode would otherwise exit 0), the batch end is held until an SD print
finishes and fails unless it completed, and any undefined value a template uses as text, in `if`, `==`/`!=`, `for`, `in`
or `|length` fails the run unless its file is in `allow_undefined.txt` (a missing `params.X` in a test is allowed; that is
how macros probe optional parameters). Other uses, such as arithmetic, already raise in Klipper. A shutdown always fails the run, including one inside `CI_EXPECT_ERROR` or `CI_AT_EXIT`.

Writing tests:
- Use `CI_EXPECT_ERROR` for expected failures; `SHOULD_FAIL` passes on any error, so `meta/no_should_fail` rejects it.
- A check that runs at exit cannot be tested with `CI_EXPECT_ERROR`: add a `tests/fail/` test with a header line
  `# CI_EXPECT_FAIL: <log text>`; it passes only when the run fails (not by timeout) and the log contains that text,
  which must not appear in any config file, since the log includes the config.
- Test lines must not contain `#`, `*` or `;`: test_klippy drops everything after `#`, and Klipper's parameter parser rejects the others.
- `CI_WHEN` sees state only between whole lines, so a state set and cleared inside one macro never matches. Orca
  appends its config as comments, so `virtual_sdcard.progress` is only about 0.6 when the printable part ends.
- Nest quotes with `\"`, for example `CI_EXPECT_ERROR MATCH="assertion failed" SCRIPT="CI_ASSERT EXPR=\"False\""`.
- A failing run prints the `CI:` lines and the log path under `ci/.cache/run/logs/`.

## Contract

Every literal command BlocksScreen sends (at `BS_PIN`) must exist in the config under its exact name, and every macro
variable it reads must be defined. `tools/contract_test.py` scans the source and writes `tests/real/contract.test`.
- `contract_dynamic.txt`: every send built at runtime, audited; an unlisted send or a stale entry fails the run.
- `contract_extra.txt`: commands the scan cannot see (runtime sends, `PREFIX_*=A,B` suffix expansions).
- `contract_skip.txt`: commands BlocksScreen may send that the config may lack, each with a reason; an entry matching nothing fails.

To move `BS_PIN`: update `pins.env`, rerun `bootstrap.sh` and `run_tests.sh`, and re-audit the three files against the new
source until the run passes. `BS_DIR=<BlocksScreen/ package dir>` checks a local tree without moving the pin.

## Environment

| Variable | Script | Effect |
|---|---|---|
| `CI_CACHE` | both | cache directory (default `ci/.cache`); runs sharing one wait for each other |
| `KLIPPER_SRC`, `BS_SRC` | bootstrap | existing clones to export the pins from instead of cloning |
| `CI_VENV` | bootstrap | venv to reuse |
| `PYTHON` | bootstrap | interpreter for the venv (default `python3.11`) |
| `CONFIG_DIR` | run_tests | config to test; default is the repo containing `ci/` |
| `CONFIG_REPO`, `CONFIG_REF` | run_tests | git repo and ref to export when `ci/` is used outside the config repo |
| `BS_DIR` | run_tests | BlocksScreen source for the contract instead of the pin |
| `TEST_TIMEOUT` | run_tests | seconds per test (default 120); test_klippy has no timeout of its own |

## MCU dicts

`mcu.dict`, `Toolhead.dict` and `pi.dict` are built from the commits the production MCUs run, with their board
options; `meta/dicts` checks their versions and constants against `live-mcus.json`. Beacon firmware is closed, so
`beacon.dict` is synthesised from `Toolhead.dict` and the live Beacon constants:

```
python3 ci/tools/mk_beacon_dict.py ci/dicts/Toolhead.dict ci/dicts/live-mcus.json ci/dicts/beacon.dict
```

- mcu, Octopus Pro H723: `STM32H723`, 128KiB bootloader, 25 MHz crystal, USB-to-CAN bridge (USB PA11/PA12, CAN PD0/PD1), 1 Mbit
- Toolhead, EBB36 G0B1: `STM32G0B1`, 8KiB bootloader, 8 MHz crystal, CAN PB0/PB1, 1 Mbit

## Print fixture

`gcodes/rf50_cube_pla.gcode` is a 15x15x1.2 mm cube sliced by OrcaSlicer 2.4.2 with the stock Blocks presets, so it
carries the real start and end G-code. It prints through `virtual_sdcard`, the path Moonraker uses. Regenerate it after
a preset change (the slicer CLI does not resolve `inherits`, hence the flatten):

```
P=/opt/orca-slicer/resources/profiles/Blocks
python3 ci/tools/orca_flatten.py "$P" "BLOCKS RF50 0.4 nozzle" "0.20mm Standard 0.4 nozzle @Blocks_RF50" "Blocks Generic PLA" /tmp/orca
orca-slicer --load-settings "/tmp/orca/machine.json;/tmp/orca/process.json" --load-filaments /tmp/orca/filament.json \
  --arrange 1 --slice 0 --outputdir /tmp/orca-out ci/gcodes/cube_15x15x1.2.stl && cp /tmp/orca-out/plate_1.gcode ci/gcodes/rf50_cube_pla.gcode
```

## Known limits

- Not covered: the AMU variant (`MMU_*`, mmu MCU) and the print core macros (still in development).
- The print test turns Happy Hare's in-print gear sync off (`CI_MMU_PRINT_SYNC ENABLE=0`). With it on, batch mode corrupts
  the heap once the gear follows the extruder: `stepcompress.c` `queue_append_far` appends past the queue end without a
  capacity check, which batch mode's long flush windows reach. This is an upstream Klipper bug; CI avoids it rather than patching Klipper.
- Heater waits (`M109`, `TEMPERATURE_WAIT`) return immediately in batch mode, so tests check targets, not temperatures.
