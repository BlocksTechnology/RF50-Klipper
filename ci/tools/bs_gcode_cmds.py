"""List G-code command names BlocksScreen sends via *gcode*.emit(...) or a send helper (static AST scan, tab-separated)."""

import ast
import re
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path

HOLE = "\x00"  # placeholder for a runtime value in an f-string or concatenation
# The whole first token must be a command name ("Hello" is not "H"); a HOLE right after it gives NAME_*.
CMD = re.compile(r"^\s*([A-Z][A-Z0-9_]*)(?:(\x00)|(?=\s|$))")
# Literal MACRO= and VARIABLE= of a SET_GCODE_VARIABLE line, in any order.
SET_VAR = re.compile(r"^\s*SET_GCODE_VARIABLE\s")
SET_VAR_PARAM = re.compile(r"\b(MACRO|VARIABLE)=([^\s\x00]+)(?=\s|$)")
# Methods on self/cls whose first argument or script keywords are G-code (handle_is forwards to a send).
SEND_HELPERS = {"_send", "send", "run", "handle_is", "Step"}
RECEIVERS = ("self", "cls")


@dataclass
class Scan:
    """Commands by name (NAME_* for a dynamic suffix), macro variables set, runtime-only sends, unparsable files."""

    found: dict[str, set[str]] = field(default_factory=dict)
    variables: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    dynamic: list[tuple[str, int, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class Consts:
    """String constants assigned once at module level (by Name) or in a class body (by self./cls. attribute)."""

    module: dict[str, list[str]] = field(default_factory=dict)
    klass: dict[str, list[str]] = field(default_factory=dict)

    def lookup(self, node: ast.expr) -> list[str]:
        """Texts of a constant reference, else []."""
        if isinstance(node, ast.Name):
            return self.module.get(node.id, [])
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in RECEIVERS:
            return self.klass.get(node.attr, [])
        return []


def send_kind(func: ast.Attribute) -> str:
    """'emit' for *gcode*.emit, 'helper' for a send helper on self/cls (not subprocess.run or socket sends), else ''."""
    receiver = ast.unparse(func.value)
    if func.attr == "emit" and "gcode" in receiver.lower():
        return "emit"
    if func.attr in SEND_HELPERS and receiver.split(".", 1)[0] in RECEIVERS:
        return "helper"
    return ""


def render(node: ast.expr, consts: Consts) -> list[str]:
    """Possible texts of a str literal / constant / f-string / concatenation / a-if-c-else-b, HOLE for dynamic parts."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, (ast.Name, ast.Attribute)):
        return consts.lookup(node)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            else:
                known = consts.lookup(v.value) if isinstance(v, ast.FormattedValue) and not v.format_spec else []
                parts.append(known[0] if len(known) == 1 else HOLE)
        return ["".join(parts)]
    if isinstance(node, ast.IfExp):
        # An unknown branch stays a HOLE so the send is flagged dynamic, not silently dropped.
        return (render(node.body, consts) or [HOLE]) + (render(node.orelse, consts) or [HOLE])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = render(node.left, consts), render(node.right, consts)
        if not left and not right:
            return []
        return [a + b for a in left or [HOLE] for b in right or [HOLE]]
    return []


def constants(tree: ast.Module) -> Consts:
    """Collect string constants; a name assigned twice in the same scope kind is ambiguous and dropped."""
    consts = Consts()
    scopes = [(tree.body, consts.module)]
    scopes += [(n.body, consts.klass) for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    dropped: set[tuple[int, str]] = set()
    for body, table in scopes:
        for stmt in body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target, value = stmt.targets[0], stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                target, value = stmt.target, stmt.value
            else:
                continue
            if not isinstance(target, ast.Name):
                continue
            texts = render(value, consts)
            if not texts or any(HOLE in t for t in texts):
                continue
            key = (id(table), target.id)
            if target.id in table or key in dropped:
                dropped.add(key)
                table.pop(target.id, None)
            else:
                table[target.id] = texts
    return consts


def scan(root: Path) -> Scan:
    """Scan every non-resource .py under root for G-code sends."""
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
        consts = constants(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            kind = send_kind(node.func)
            if not kind or not (node.args or (kind == "helper" and node.keywords)):
                continue
            lines = []
            if node.args:
                texts = render(node.args[0], consts)
                lines = [ln for ln in "\n".join(texts).splitlines() if ln.strip()]
                if not texts or any(ln.lstrip().startswith(HOLE) for ln in lines):
                    # Name built at runtime: only an audited contract_dynamic.txt entry covers it.
                    result.dynamic.append((site.as_posix(), node.lineno, ast.unparse(node.args[0])))
            if kind == "helper":
                # Scripts passed by keyword, e.g. rehome="G28 Z" or Step(gcode=..., cleanup=...).
                kw_texts = [t for kw in node.keywords for t in render(kw.value, consts)]
                lines += [ln for ln in "\n".join(kw_texts).splitlines() if ln.strip()]
            for line in lines:
                m = CMD.match(line)
                if m:
                    name = m.group(1) + ("*" if m.group(2) else "")
                    result.found.setdefault(name, set()).add(f"{site}:{node.lineno}")
                if SET_VAR.match(line):
                    params = dict(SET_VAR_PARAM.findall(line))
                    if {"MACRO", "VARIABLE"} <= params.keys():
                        key = (params["MACRO"], params["VARIABLE"])
                        result.variables.setdefault(key, set()).add(f"{site}:{node.lineno}")
                    else:
                        result.errors.append(f"{site}:{node.lineno}: SET_GCODE_VARIABLE without literal MACRO= and VARIABLE=")
    return result


if __name__ == "__main__":
    res = scan(Path(sys.argv[1]))
    for cmd, sites in sorted(res.found.items()):
        sys.stdout.write(f"{cmd}\t{min(sites)}\t({len(sites)})\n")
    for (macro, var), sites in sorted(res.variables.items()):
        sys.stdout.write(f"VARIABLE\t{macro}.{var}\t{min(sites)}\n")
    for path, line, expr in res.dynamic:
        sys.stdout.write(f"DYNAMIC\t{path}:{line}\t{expr}\n")
    for e in res.errors:
        sys.stdout.write(f"ERROR\t{e}\n")
