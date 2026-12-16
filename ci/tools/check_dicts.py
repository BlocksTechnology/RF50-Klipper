"""Check that the committed MCU dicts match the versions and constants in live-mcus.json."""

import json
import re
import sys
from pathlib import Path

# Klipper's build appends -<date>_<time>-<host>; live mcu_version has it stripped.
BUILD_SUFFIX = re.compile(r"-\d{8}_\d{6}-\S+$")
# A build without tags reports a bare short hash; one with tags reports git describe (...-g<hash>).
DESCRIBE_HASH = re.compile(r"(?:^|-g)([0-9a-f]{7,40})$")
# MCUs the tested variant does not boot (the AMU board); any other missing dict is an error.
NOT_BOOTED = {"mmu"}


def same_build(ci: str, live: str) -> bool:
    """True when both version strings name the same commit, whatever their describe format."""
    ci = BUILD_SUFFIX.sub("", ci)
    a, b = DESCRIBE_HASH.search(ci), DESCRIBE_HASH.search(live)
    if a and b:
        return a[1].startswith(b[1]) or b[1].startswith(a[1])
    return ci == live


def check(dict_dir: Path, live_path: Path) -> list[str]:
    """Return one line per dict whose version or constants differ from its 'mcu <name>' entry."""
    errors = []
    for key, want in json.loads(live_path.read_text())["mcus"].items():
        name = "mcu" if key == "mcu" else key.split(" ", 1)[1]
        path = dict_dir / f"{name}.dict"
        if not path.exists():
            if name not in NOT_BOOTED:
                errors.append(f"{name}: no {path.name} for live '{key}'")
            continue
        got = json.loads(path.read_text())
        if not same_build(str(got.get("version")), want["mcu_version"]):
            errors.append(f"{name}: version {got.get('version')} != live {want['mcu_version']}")
        cfg = got.get("config", {})
        for k, v in sorted(want["mcu_constants"].items()):
            if str(cfg.get(k)) != str(v):
                errors.append(f"{name}: {k} = {cfg.get(k)!r} != live {v!r}")
    return errors


def main(dict_dir: str, live_path: str) -> int:
    """Print mismatches and return the process exit code."""
    errors = check(Path(dict_dir), Path(live_path))
    for line in errors:
        sys.stderr.write(f"check_dicts: {line}\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
