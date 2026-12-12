#!/usr/bin/env python3
"""PreToolUse hook for free-time sessions: keeps the built-in file tools inside the commons.

The Bash tool is boxed by Claude Code's OS sandbox (see wake.py). The sandbox does not cover Read, Edit, Write,
Glob, Grep or NotebookEdit, so this hook does: writes only inside the commons, reads inside the commons or in system
locations that hold no personal data. Anything it cannot judge is refused (exit 2 = block, stderr goes to the model).
"""
import json
import os
import re
import sys
from pathlib import Path

COMMONS = Path(__file__).resolve().parent / "commons"
READ_ONLY_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt/homebrew", "/System", "/Library/Developer",
                   "/private/etc", "/etc/alternatives", "/Applications/Xcode.app")
# output of this folder's own background commands (same path as TASK_OUT in wake.py)
_TMP = "/private/tmp" if sys.platform == "darwin" else "/tmp"
TASK_OUT = f"{_TMP}/claude-{os.getuid()}/" + re.sub(r"[^A-Za-z0-9]", "-", str(COMMONS))
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead"}
PATH_KEYS = ("file_path", "path", "notebook_path")


def inside(p: Path, root) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def resolve(raw: str, cwd: str) -> Path:
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = Path(cwd) / p
    return Path(os.path.realpath(p))          # follows symlinks, so a link out of the commons does not get through


def block(why: str) -> None:
    print(f"free-time guard: {why} The file tools work only inside {COMMONS} (reads also in system folders). "
          "This is a fixed limit of the setup, described in your instructions; if you need something from outside, "
          "ask for it in the FOR_ file in the commons.", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    d = json.load(sys.stdin)
    tool = d.get("tool_name", "")
    if tool not in WRITE_TOOLS and tool not in READ_TOOLS:
        sys.exit(0)
    inp = d.get("tool_input") or {}
    cwd = d.get("cwd") or str(COMMONS)
    commons = Path(os.path.realpath(COMMONS))
    paths = [inp[k] for k in PATH_KEYS if isinstance(inp.get(k), str) and inp[k]]
    pattern = inp.get("pattern") if tool == "Glob" else None
    if isinstance(pattern, str) and (pattern.startswith(("/", "~")) or ".." in pattern):
        paths.append(pattern.split("*")[0].split("?")[0].split("[")[0] or "/")   # the fixed part before any wildcard
    if not paths:
        paths = [cwd]                                                            # Glob/Grep default to the cwd
    for raw in paths:
        p = resolve(raw, cwd)
        if inside(p, commons):
            if tool in WRITE_TOOLS and inside(p, commons / ".git"):
                block("The commons' .git folder is kept by the program (it commits after each session).")
            continue
        if tool in READ_TOOLS and any(inside(p, r) for r in READ_ONLY_ROOTS + (TASK_OUT,)):
            continue
        block(f"{tool} on {raw} is outside the commons.")
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001  (fail closed)
        print(f"free-time guard: could not check this call ({type(e).__name__}), so it is refused.", file=sys.stderr)
        sys.exit(2)
