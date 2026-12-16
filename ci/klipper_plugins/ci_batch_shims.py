# CI-only Klipper extra for batch-mode runs of the RF50 config; never install it on a printer.
# Strict unknown commands and CI_ASSERT_COMMANDS adapted from Kalico's test/klippy_testing_plugin.py (https://github.com/KalicoCrew/kalico).
import fnmatch
import glob
import importlib
import logging
import os
import re
import sys

import jinja2

from . import aht10, gcode_macro

TRACE_TAIL = 25
# Handled inside gcode.cmd_default rather than registered (M107 is ignored when no [fan] exists), so the macro check must accept them.
CMD_DEFAULT_NAMES = {"M105", "M21", "M23", "M107", "M117", "M118"}
SECTION_RE = re.compile(r"^\[([^\]]+)\]")
NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


class _RecordingUndefined(jinja2.Undefined):
    """Undefined that logs each silent use (G-code text, if, ==, for, in, length), where Klipper's default passes."""

    __slots__ = ()
    log = []  # (template name, description); one printer per batch process

    def _record(self, use):
        name, context = _RENDERING[-1] if _RENDERING else ("?", None)
        # A missing params.X tested in if/==/in is how macros probe optional parameters, not a bug.
        if use != "text" and context is not None and self._undefined_obj is context.get("params"):
            return
        if self._undefined_hint:
            what = self._undefined_hint
        elif self._undefined_obj is jinja2.utils.missing:
            what = "%r is undefined" % (self._undefined_name,)
        else:
            what = "%s has no attribute %r" % (type(self._undefined_obj).__name__, self._undefined_name)
        _RecordingUndefined.log.append((name, "%s (as %s)" % (what, use)))

    def __str__(self):
        self._record("text")
        return ""

    def __bool__(self):
        self._record("condition")
        return False

    def __eq__(self, other):
        self._record("comparison")
        return type(self) is type(other)

    def __ne__(self, other):
        return not self.__eq__(other)

    __hash__ = jinja2.Undefined.__hash__

    def __iter__(self):
        self._record("sequence")
        return iter(())

    def __len__(self):
        self._record("sequence")
        return 0


_RENDERING = []  # (template name, render context) being rendered, innermost last
_orig_render = gcode_macro.TemplateWrapper.render


def _named_render(self, context=None):
    """TemplateWrapper.render that tells _RecordingUndefined which template and parameters it is in."""
    _RENDERING.append((self.name, context))
    try:
        return _orig_render(self, context)
    finally:
        _RENDERING.pop()


def _load_allowlist(path):
    """First token per line mapped to the rest (the reason); '#' starts a comment."""
    entries = {}
    if path:
        with open(path) as f:
            for raw in f:
                line = raw.split("#", 1)[0].strip()
                if line:
                    name, _, reason = line.partition(" ")
                    entries[name] = reason.strip()
    return entries


def _section_key(name):
    return " ".join(name.lower().split())


class CIShims:
    def __init__(self, config):
        self.printer = printer = config.get_printer()
        self.reactor = printer.get_reactor()
        self.gcode = printer.lookup_object("gcode")
        self.config = config
        start_args = printer.get_start_args()
        base = os.path.dirname(os.path.abspath(start_args["config_file"]))
        self.config_root = os.path.normpath(os.path.join(base, config.get("config_root", ".")))
        self.missing_allow = _load_allowlist(config.get("missing_commands_allow", None))
        self.undefined_allow = _load_allowlist(config.get("undefined_allow", None))
        self._select_beacon(config.getchoice("beacon", {"real": "real", "stub": "stub"}))
        aht10.AHTBase.handle_connect = lambda *_: None  # I2C handshake needs an MCU reply
        if start_args.get("log_file"):  # HH puts mmu.log beside it; test_klippy passes a relative -l
            start_args["log_file"] = os.path.abspath(start_args["log_file"])
        # Command trace: every dispatched line's command name, nested macro lines included.
        self.trace = []
        self._orig_process = self.gcode._process_commands
        self.gcode._process_commands = self._traced_process_commands
        self._orig_default = self.gcode.cmd_default
        self.gcode.cmd_default = self._strict_default
        # Undefined values rendered into G-code are reported at exit.
        macros = printer.load_object(config, "gcode_macro")
        self.env = macros.env
        self.template_context = macros.create_template_context
        self.env.undefined = _RecordingUndefined
        gcode_macro.TemplateWrapper.render = _named_render
        # Exit hold: batch EOF would cut an SD print short and skip the CI_AT_EXIT checks.
        self.at_exit = []
        self.when = []  # pending (EXPR, SCRIPT), fired in order
        self.when_errors = []
        self._firing = False
        self._exprs = {}
        self._exiting = False
        self._orig_restart = self.gcode.request_restart
        self.gcode.request_restart = self._hold_restart
        self._orig_request_exit = printer.request_exit
        for name in ("ASSERT", "ASSERT_COMMANDS", "ASSERT_RAN", "ASSERT_NOT_RAN", "TRACE_RESET", "EXPECT_ERROR",
                     "AT_EXIT", "WHEN", "CHECK_MACROS", "SET_FILAMENT", "MMU_PRINT_SYNC"):
            self.gcode.register_command("CI_" + name, getattr(self, "cmd_" + name))

    @staticmethod
    def _select_beacon(kind):
        """Stub: [beacon] loads ci_beacon_stub (no sample stream in batch mode); real: quiet its MCU queries."""
        if kind == "stub":
            package = __name__.rsplit(".", 1)[0]
            sys.modules[package + ".beacon"] = importlib.import_module(package + ".ci_beacon_stub")
            return
        from . import beacon
        beacon.BeaconMCUTempHelper.build_with_nvm = classmethod(lambda *_: None)
        beacon.BeaconTempModelBuilder.build_with_nvm = lambda *_: None
        beacon.BeaconProbe._stream_timeout = lambda self, *_: self.reactor.NEVER

    # Dispatch hooks
    def _command_name(self, line):
        """The command name gcode._process_commands dispatches on for this line."""
        line = line.strip().split(";", 1)[0]
        parts = self.gcode.args_r.split(line.upper())
        if "".join(parts[:2]) == "N":
            return "".join(parts[3:5]).strip()
        return "".join(parts[:3]).strip()

    def _traced_process_commands(self, commands, need_ack=True):
        # One line per call keeps the trace in execution order across nested scripts.
        for line in commands:
            name = self._command_name(line)
            if name and not name.startswith("CI_"):
                self.trace.append(name)
            self._orig_process([line], need_ack)
            # Checked per line so a mid-print CI_WHEN fires at a fixed point, not whenever the SD loop yields.
            if self.when:
                self._fire_when(self.gcode.run_script_from_command)

    def _strict_default(self, gcmd):
        """'Unknown command' raises instead of only logging, which batch mode would exit 0 on."""
        orig_respond = gcmd.respond_info

        def respond_info(msg, log=True):
            if msg.startswith("Unknown command:"):
                raise gcmd.error(msg)
            orig_respond(msg, log)

        gcmd.respond_info = respond_info
        return self._orig_default(gcmd)

    def _trace_tail(self):
        """Last commands run, consecutive repeats folded (G1 x120)."""
        out = []
        for name in self.trace:
            if out and out[-1][0] == name:
                out[-1][1] += 1
            else:
                out.append([name, 1])
        return " ".join(n if c == 1 else "%s x%d" % (n, c) for n, c in out[-TRACE_TAIL:])

    @staticmethod
    def _names(gcmd):
        names = [n.strip().upper() for n in gcmd.get("CMDS").split(",") if n.strip()]
        if not names:
            raise gcmd.error("CI: empty CMDS list")
        return names

    # Assertions
    def _eval(self, expr):
        """Truth of a jinja expression against `printer`; an undefined name raises."""
        compiled = self._exprs.get(expr)
        if compiled is None:
            strict = self.env.overlay(undefined=jinja2.StrictUndefined)
            compiled = self._exprs[expr] = strict.compile_expression(expr, undefined_to_none=False)
        # bool() here: a bare undefined result only raises when tested.
        return bool(compiled(**self.template_context()))

    def cmd_ASSERT(self, gcmd):
        """CI_ASSERT EXPR="<jinja expression>" [MSG=]: fail unless true; an undefined name fails too."""
        expr = gcmd.get("EXPR")
        try:
            ok = self._eval(expr)
        except Exception as e:
            raise gcmd.error("CI: assertion %s: %s: %s" % (expr, type(e).__name__, e))
        if not ok:
            raise gcmd.error("CI: assertion failed: %s %s" % (expr, gcmd.get("MSG", "")))

    def cmd_ASSERT_COMMANDS(self, gcmd):
        """CI_ASSERT_COMMANDS CMDS=A,B: fail unless each exact name is registered; runs nothing."""
        names = self._names(gcmd)
        # Exact names only: a prefix match would hide a missing command.
        missing = [n for n in names if n not in self.gcode.ready_gcode_handlers]
        if missing:
            raise gcmd.error("CI: commands not defined: %s" % ", ".join(missing))
        gcmd.respond_info("CI: %d commands defined" % len(names))

    def cmd_ASSERT_RAN(self, gcmd):
        """CI_ASSERT_RAN CMDS=A,B: fail unless these ran in this order since CI_TRACE_RESET (others may interleave)."""
        names, it = self._names(gcmd), iter(self.trace)
        for i, name in enumerate(names):
            if name not in it:  # consumes the iterator up to the match, so order is enforced
                raise gcmd.error("CI: %s did not run after %s; ran: %s"
                                 % (name, names[i - 1] if i else "the trace start", self._trace_tail()))

    def cmd_ASSERT_NOT_RAN(self, gcmd):
        """CI_ASSERT_NOT_RAN CMDS=A,B: fail if any of these ran since CI_TRACE_RESET."""
        ran = [n for n in self._names(gcmd) if n in self.trace]
        if ran:
            raise gcmd.error("CI: ran but should not have: %s; ran: %s" % (", ".join(ran), self._trace_tail()))

    def cmd_TRACE_RESET(self, gcmd):
        """CI_TRACE_RESET: start a new trace for the next CI_ASSERT_RAN / CI_ASSERT_NOT_RAN."""
        self.trace = []

    def _swallow_error_exit(self, result):
        # A shutdown must still fail the run: in CI_AT_EXIT no later command would report it.
        if result != "error_exit" or self.printer.is_shutdown():
            self._orig_request_exit(result)

    def _run_expecting_errors(self, run, script):
        """Run a script with batch mode's exit-on-error off; saving the current hook lets these nest."""
        saved = self.printer.request_exit
        self.printer.request_exit = self._swallow_error_exit
        try:
            run(script)
        finally:
            self.printer.request_exit = saved

    def cmd_EXPECT_ERROR(self, gcmd):
        """CI_EXPECT_ERROR MATCH=<text> SCRIPT=<gcode>: fail unless SCRIPT raises an error containing MATCH."""
        match, script = gcmd.get("MATCH"), gcmd.get("SCRIPT")
        try:
            self._run_expecting_errors(self.gcode.run_script_from_command, script)
        except self.printer.command_error as e:
            msg = str(e)
        else:
            raise gcmd.error("CI: %s raised no error, expected %r" % (script, match))
        if match not in msg:
            raise gcmd.error("CI: %s raised %r, expected %r" % (script, msg, match))
        gcmd.respond_info("CI: expected error: %s" % msg)

    def cmd_AT_EXIT(self, gcmd):
        """CI_AT_EXIT SCRIPT=<gcode>: run after the batch ends and any SD print finishes; an error fails the run."""
        self.at_exit.append(gcmd.get("SCRIPT"))

    def cmd_WHEN(self, gcmd):
        """CI_WHEN EXPR="<jinja>" SCRIPT=<gcode>: run SCRIPT once EXPR holds after a G-code line or in the exit hold, in order."""
        self.when.append((gcmd.get("EXPR"), gcmd.get("SCRIPT")))

    def _fire_when(self, run):
        """Run due CI_WHEN scripts in order, as an operator acting mid-print would; returns whether any ran."""
        if self._firing:
            return True  # a script is mid-run, its own lines or a waiting greenlet must not start the next
        fired, self._firing = False, True
        try:
            while self.when:
                expr, script = self.when[0]
                try:
                    if not self._eval(expr):
                        break
                except Exception as e:
                    self.when_errors.append("CI_WHEN %s: %s" % (expr, e))
                else:
                    try:
                        self._run_expecting_errors(run, script)
                    except Exception as e:
                        self.when_errors.append("CI_WHEN %s: %s: %s" % (expr, script, e))
                    fired = True
                self.when.pop(0)
        finally:
            self._firing = False
        return fired

    # Config checks
    def cmd_CHECK_MACROS(self, gcmd):
        """Fail on a command a config G-code template calls that nothing registers (Klipper only notices when it runs)."""
        known = set(self.gcode.ready_gcode_handlers) | CMD_DEFAULT_NAMES
        fileconfig, missing = self.config.fileconfig, {}
        for section in self.config.get_prefix_sections(""):
            sname = section.get_name()
            for opt in fileconfig.options(sname):
                if opt == "gcode" or opt.endswith("_gcode"):
                    for name in self._template_commands(fileconfig.get(sname, opt)):
                        if name not in known:
                            missing.setdefault(name, set()).add(sname)
        errors = ["%s is called by [%s] but not defined" % (n, "], [".join(sorted(s)))
                  for n, s in sorted(missing.items()) if n not in self.missing_allow]
        errors += ["missing-command allowlist entry %s is defined or unused now; remove it" % n
                   for n in sorted(self.missing_allow) if n not in missing]
        for name in sorted(set(missing) & set(self.missing_allow)):
            gcmd.respond_info("CI: allowed missing command %s: %s" % (name, self.missing_allow[name]))
        if errors:
            raise gcmd.error("CI: " + "; ".join(errors))
        gcmd.respond_info("CI: every command the config templates call is defined")

    def _template_commands(self, source):
        """Static command names in a template; a line whose name comes from a Jinja expression is skipped."""
        hole, mark = "\x00", "\x01"  # hole = {expression}, mark = {% block %} or {# comment #}
        text, inside = [], False
        for _, token, value in self.env.lex(source):
            if token in ("variable_begin", "block_begin", "comment_begin"):
                inside = True
                text.append(hole if token == "variable_begin" else mark)
            elif token in ("variable_end", "block_end", "comment_end"):
                inside = False
            elif not inside and token == "data":
                text.append(value)
        names = []
        for line in "".join(text).split("\n"):
            line = line.split(";", 1)[0].lstrip(" \t" + mark).replace(mark, "")
            if line and not line.startswith(hole):
                name = self._command_name(line)  # a hole glued to the name (MMU_{x}) fails NAME_RE
                if NAME_RE.match(name):
                    names.append(name)
        return names

    def _section_files(self):
        """Section name -> config files (relative to config_root) defining it, following [include] from the start file."""
        files, todo, seen = {}, [self.printer.get_start_args()["config_file"]], set()
        while todo:
            path = os.path.normpath(os.path.abspath(todo.pop()))
            if path in seen:
                continue
            seen.add(path)
            with open(path) as f:
                for line in f:
                    m = SECTION_RE.match(line)
                    if not m:
                        continue
                    name = m.group(1).strip()
                    if name.startswith("include "):
                        todo += sorted(glob.glob(os.path.join(os.path.dirname(path), name[8:].strip())))
                    else:
                        files.setdefault(_section_key(name), set()).add(os.path.relpath(path, self.config_root))
        return files

    def _undefined_errors(self):
        """Undefined values used by templates outside allowlisted files."""
        if not _RecordingUndefined.log:
            return []
        files, errors = self._section_files(), []
        for template, what in sorted(set(_RecordingUndefined.log)):
            defined_in = files.get(_section_key(template.rsplit(":", 1)[0]), {"?"})
            line = "%s (%s) used an undefined value: %s" % (template, ", ".join(sorted(defined_in)), what)
            if any(all(fnmatch.fnmatchcase(f, p) for f in defined_in) for p in self.undefined_allow):
                logging.info("CI: allowed: %s", line)
            else:
                errors.append(line)
        return errors

    # Exit hold
    def _hold_restart(self, result):
        if result != "exit":
            return self._orig_restart(result)
        # Block like upstream's final exit: returning lets GCodeIO re-read EOF and exit again past the checks.
        if self._exiting:
            return
        self._exiting = True
        sd = self.printer.lookup_object("virtual_sdcard", None)
        # A fired CI_WHEN may resume the print, so look again before judging it.
        while self._fire_when(self.gcode.run_script) or (sd is not None and sd.is_active()):
            self.reactor.pause(self.reactor.monotonic() + 0.05)
        errors = self.when_errors + ["CI_WHEN %s never held, %s did not run" % w for w in self.when]
        stats = self.printer.lookup_object("print_stats", None)
        if stats is not None:
            status = stats.get_status(self.reactor.monotonic())
            if status["state"] not in ("standby", "complete"):
                errors.append("SD print %s ended %s: %s" % (status["filename"], status["state"], status["message"]))
        for script in self.at_exit:
            try:
                self._run_expecting_errors(self.gcode.run_script, script)
            except Exception as e:
                errors.append("CI_AT_EXIT %s: %s" % (script, e))
        errors += self._undefined_errors()
        for e in errors:
            logging.error("CI: %s", e)
        self._orig_restart("error_exit" if errors else "exit")

    # Machine state batch mode cannot produce
    def cmd_SET_FILAMENT(self, gcmd):
        """CI_SET_FILAMENT PRESENT=0|1: set every filament switch sensor (batch mode never reports pin states)."""
        present = bool(gcmd.get_int("PRESENT", 1, minval=0, maxval=1))
        sensors = self.printer.lookup_objects("filament_switch_sensor")
        if not sensors:
            raise gcmd.error("CI: no filament_switch_sensor objects")
        for _, sensor in sensors:
            sensor.runout_helper.note_filament_present(self.reactor.monotonic(), present)
        gcmd.respond_info("CI: %d filament sensors present=%d" % (len(sensors), present))

    def cmd_MMU_PRINT_SYNC(self, gcmd):
        """CI_MMU_PRINT_SYNC ENABLE=0|1: set HH's in-print gear sync; MMU_TEST_CONFIG cannot, always_gripped forces 1."""
        mmu = self.printer.lookup_object("mmu", None)
        if mmu is None:
            raise gcmd.error("CI: no [mmu] object")
        mmu.sync_to_extruder = gcmd.get_int("ENABLE", minval=0, maxval=1)
        gcmd.respond_info("CI: mmu sync_to_extruder=%d" % mmu.sync_to_extruder)


def load_config(config):
    return CIShims(config)
