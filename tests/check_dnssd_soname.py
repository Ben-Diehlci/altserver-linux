#!/usr/bin/env python3
"""Check that mDNS advertising works with only the RUNTIME Bonjour package installed.

WHY THIS EXISTS. The python helper in dnssd_loader.cpp loaded Bonjour with CDLL('libdns_sd.so').
On Debian and Ubuntu the runtime package, libavahi-compat-libdnssd1, ships only libdns_sd.so.1;
the unversioned libdns_sd.so symlink comes from the -dev package. So a host with the normal
runtime package ran, printed one ERROR line at startup, and was invisible to every phone. The
README called this "the single most common way" to end up with an undiscoverable server.

The helper now loads libdns_sd.so.1 first and falls back to libdns_sd.so. This guard runs the
helper text verbatim (extracted from dnssd_loader.cpp, as check_mdns_watchdog.py does) against a
fake ctypes whose CDLL behaves like the real one: it loads only the names that "exist" and raises
OSError for anything else. Cases:

  * runtime_only  - only libdns_sd.so.1 exists. Must load it and register. THE ORIGINAL BUG.
  * dev_only      - only libdns_sd.so exists. The fallback must load it and register.
  * none          - neither exists. The helper must exit non-zero without registering: the
                    parent's ~1s waitpid check is the only way a missing library is reported.

It also runs the two "verify with this command" lines a user is told to try -- the Dockerfile's
build-time check and the hint in the startup ERROR -- against a runtime-only system. A hint that
names the unversioned file sends people to install the -dev package again.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
LOADER = os.path.join(ROOT, "libraries", "dnssd_loader", "dnssd_loader.cpp")
DOCKERFILE = os.path.join(ROOT, "docker", "Dockerfile")

RUNTIME = "libdns_sd.so.1"
DEV = "libdns_sd.so"

# Installs a fake ctypes in which CDLL(name) succeeds only for the names in $AVAILABLE, then runs
# the program in $PROGRAM (a file) or $PROGRAM_TEXT (a -c string). The outcome goes to $REC.
DRIVER = r'''
import json, os, sys, types
import ctypes as _real_ctypes

REC = os.environ["REC"]
AVAILABLE = set(json.loads(os.environ["AVAILABLE"]))
rec = {"tried": [], "loaded": None, "register": 0, "exit": None}

def _register(*a, **k):
    rec["register"] += 1
    raise SystemExit(0)      # registered through the loaded library; nothing further to test

class _DLL(object):
    def __init__(self):
        self.DNSServiceRegister = _register
        self.DNSServiceRefDeallocate = lambda *a, **k: None

def _CDLL(name, *a, **k):
    rec["tried"].append(name)
    if name not in AVAILABLE:
        # The real ctypes raises OSError for a library the dynamic loader cannot find.
        raise OSError("%s: cannot open shared object file: No such file or directory" % name)
    rec["loaded"] = name
    return _DLL()

_fake = types.ModuleType("ctypes")
for _n in dir(_real_ctypes):
    setattr(_fake, _n, getattr(_real_ctypes, _n))
_fake.CDLL = _CDLL
sys.modules["ctypes"] = _fake

if "PROGRAM" in os.environ:
    source = open(os.environ["PROGRAM"], encoding="utf-8").read()
else:
    source = os.environ["PROGRAM_TEXT"]
try:
    exec(compile(source, "<program>", "exec"), {"__name__": "__main__"})
    rec["exit"] = 0
except SystemExit as exc:
    code = exc.code
    rec["exit"] = 0 if code is None else (code if isinstance(code, int) else 1)
except BaseException as exc:
    rec["exit"] = 1          # an uncaught exception makes python3 exit 1
    rec["error"] = "%s: %s" % (type(exc).__name__, exc)
open(REC, "w").write(json.dumps(rec))
'''


def helper_source():
    src = open(LOADER, encoding="utf-8").read()
    m = re.search(r'R"PY\((.*?)\)PY"', src, re.S)
    if not m:
        sys.exit("FAIL: no R\"PY( ... )PY\" helper block in %s" % LOADER)
    return m.group(1)


def hint_command():
    """The python3 -c line the startup ERROR tells the user to run, as C string text."""
    src = open(LOADER, encoding="utf-8").read()
    m = re.search(r'Verify with the same call.*?\n\s*"\s*(python3 -c .*?)\\n"', src, re.S)
    if not m:
        sys.exit("FAIL: could not find the 'Verify with the same call' hint in %s" % LOADER)
    # Undo the C string escapes (\" and \\) to get the line as it is printed.
    return m.group(1).replace('\\"', '"').replace("\\\\", "\\")


def dockerfile_command():
    """The python3 -c line the image runs at build time to prove Bonjour loads."""
    src = open(DOCKERFILE, encoding="utf-8").read()
    m = re.search(r'^\s*(python3 -c ".*?CDLL.*?")\s*;', src, re.M)
    if not m:
        sys.exit("FAIL: could not find the build-time CDLL check in %s" % DOCKERFILE)
    return m.group(1)


def python_c_text(command):
    """The program text of a `python3 -c "..."` shell command."""
    words = shlex.split(command)
    if len(words) < 3 or words[0] != "python3" or words[1] != "-c":
        sys.exit("FAIL: not a python3 -c command: %r" % command)
    return words[2]


def run(tmp, driver, label, available, program=None, text=None, argv=()):
    rec_path = os.path.join(tmp, "%s.json" % label)
    env = dict(os.environ)
    env.update({"REC": rec_path, "AVAILABLE": json.dumps(sorted(available))})
    if program:
        env["PROGRAM"] = program
    else:
        env["PROGRAM_TEXT"] = text
    proc = subprocess.run([sys.executable, driver] + list(argv), env=env,
                          capture_output=True, text=True, timeout=60)
    if not os.path.exists(rec_path):
        return None, "driver produced no result\n    stderr: %s" % proc.stderr[-400:]
    return json.loads(open(rec_path).read()), None


def main():
    tmp = tempfile.mkdtemp(prefix="dnssd-soname-")
    driver = os.path.join(tmp, "driver.py")
    open(driver, "w", encoding="utf-8").write(DRIVER)
    helper = os.path.join(tmp, "helper.py")
    open(helper, "w", encoding="utf-8").write(helper_source())

    # Same argument layout the parent passes: flags iface name regtype domain host port txt.
    argv = ["0", "0", "", "_altserver._tcp", "", "", "0", ""]
    failures = []

    # name -> (libraries that exist, must register)
    cases = {
        "runtime_only": ({RUNTIME}, True),
        "dev_only": ({DEV}, True),
        "both": ({RUNTIME, DEV}, True),
        "none": (set(), False),
    }
    for case, (available, should_register) in sorted(cases.items()):
        got, err = run(tmp, driver, case, available, program=helper, argv=argv)
        if err:
            failures.append("%s: %s" % (case, err))
            continue
        if should_register:
            if got["register"] != 1 or got["exit"] != 0:
                failures.append(
                    "%s: with only %s present the helper did not register (tried %s, exit %s%s)"
                    % (case, sorted(available), got["tried"], got["exit"],
                       ", " + got["error"] if "error" in got else ""))
                continue
        else:
            if got["register"] != 0 or got["exit"] == 0:
                failures.append(
                    "%s: with no Bonjour library the helper must exit non-zero without "
                    "registering; got exit %s, %d register" % (case, got["exit"], got["register"]))
                continue
        print("  ok  %-13s tried %s, loaded %s, exit %s"
              % (case, got["tried"], got["loaded"], got["exit"]))

    # The commands a user is told to run must succeed on a host with only the runtime package.
    for label, command in (("startup_hint", hint_command()),
                           ("dockerfile_check", dockerfile_command())):
        got, err = run(tmp, driver, label, {RUNTIME}, text=python_c_text(command))
        if err:
            failures.append("%s: %s" % (label, err))
        elif got["exit"] != 0 or got["loaded"] is None:
            failures.append(
                "%s: `%s` fails on a host with only %s (the runtime package); it would send "
                "the user to install the -dev package" % (label, command, RUNTIME))
        else:
            print("  ok  %-16s `%s` loads %s" % (label, command, got["loaded"]))

    if failures:
        print("\nBonjour library guard FAILED:\n", file=sys.stderr)
        for f in failures:
            print("  " + f, file=sys.stderr)
        print("\nWithout this, a host with only libavahi-compat-libdnssd1 runs but is invisible "
              "to AltStore.", file=sys.stderr)
        return 1

    print("OK: the helper loads Bonjour from the runtime package, the -dev package, or both.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
