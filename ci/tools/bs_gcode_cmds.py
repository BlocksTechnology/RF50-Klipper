"""List G-code command names BlocksScreen sends via *gcode*.emit(...) or a send helper (static AST scan, tab-separated)."""

import ast
import re
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path

HOLE = "\x00"  # stands in for any runtime value inside an f-string or concatenation
# The whole first token must be a command ("Hello" is not "H"); a HOLE right after it makes NAME_*.
CMD = re.compile(r"^\s*([A-Z][A-Z0-9_]*)(?:(\x00)|(?=\s|$))")
# Runner helpers taking a script first (axisMaintPage._send, GcodeRun.send, HomedCalibration.run), not only .emit.
SEND_HELPERS = {"_send", "send", "run"}


@dataclass
class Scan:
    """Commands by name (NAME_* for a dynamic suffix), runtime-only sends as (file, line, expr), unparsable files."""

    found: dict[str, set[str]] = field(default_factory=dict)
    dynamic: list[tuple[str, int, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def send_kind(func: ast.Attribute) -> str:
    """'emit' for *gcode*.emit, 'helper' for a send helper on self (subprocess.run, a socket send are not), else ''."""
    receiver = ast.unparse(func.value)
    if func.attr == "emit" and "gcode" in receiver.lower():
        return "emit"
    if func.attr in SEND_HELPERS and (receiver == "self" or receiver.startswith("self.")):
        return "helper"
    return ""


def render(node: ast.expr) -> list[str]:
    """Possible texts of a str literal / f-string / concatenation / a-if-c-else-b, HOLE for dynamic parts."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, ast.JoinedStr):
        return ["".join(str(v.value) if isinstance(v, ast.Constant) else HOLE for v in node.values)]
    if isinstance(node, ast.IfExp):
        return render(node.body) + render(node.orelse)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = render(node.left), render(node.right)
        if not left and not right:
            return []
        return [a + b for a in left or [HOLE] for b in right or [HOLE]]
    return []


def scan(root: Path) -> Scan:
    """Scan every non-resource .py under root for gcode emit calls."""
    result = Scan()
    for path in sorted(root.rglob("*.py")):
        if path.name.endswith("_rc.py"):
            continue
        site = path.relative_to(root)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)  # scanned code's own escape warnings
                tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            result.errors.append(f"{site}: {type(exc).__name__}: {exc}")
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            kind = send_kind(node.func)
            if not kind or not node.args:
                continue
            texts = render(node.args[0])
            lines = [ln for ln in "\n".join(texts).splitlines() if ln.strip()]
            if not texts or any(ln.lstrip().startswith(HOLE) for ln in lines):
                # Command name built at runtime (variable, call, %, .format): contract_dynamic.txt must cover it.
                result.dynamic.append((site.as_posix(), node.lineno, ast.unparse(node.args[0])))
            if kind == "helper":
                # Literal script keywords too, e.g. run("Z_TILT_ADJUST", rehome="G28 Z").
                kw_texts = [t for kw in node.keywords for t in render(kw.value)]
                lines += [ln for ln in "\n".join(kw_texts).splitlines() if ln.strip()]
            for line in lines:
                m = CMD.match(line)
                if m:
                    name = m.group(1) + ("*" if m.group(2) else "")
                    result.found.setdefault(name, set()).add(f"{site}:{node.lineno}")
    return result


if __name__ == "__main__":
    res = scan(Path(sys.argv[1]))
    for cmd, sites in sorted(res.found.items()):
        sys.stdout.write(f"{cmd}\t{min(sites)}\t({len(sites)})\n")
    for path, line, expr in res.dynamic:
        sys.stdout.write(f"DYNAMIC\t{path}:{line}\t{expr}\n")
    for e in res.errors:
        sys.stdout.write(f"ERROR\t{e}\n")
