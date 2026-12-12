#!/usr/bin/env python3
"""Free time: when a Claude subscription is about to reset with allowance left over, hand that time to the models.

One folder holds everything (this file's folder): wake.py, guard.py, BRIEF.md, commons/ (the models' own space),
runs/ (transcripts), state/ (bookkeeping). Standard library only; needs Claude Code signed in with a subscription.

    python3 wake.py              one poll (this is what the scheduler runs every 10 minutes)
    python3 wake.py status       what the plan's reset looks like, who would be invited, when a wake is due
    python3 wake.py boxtest      prove the sandbox holds (about 20 seconds of the small model)
    python3 wake.py smoke        boxtest plus one short technical session through the whole pipeline; no free time
    python3 wake.py brief        print the invitation exactly as a model would receive it
    python3 wake.py now [label] [minutes]    start a wake now, skipping the timing gates but not the safety ones
    python3 wake.py install      install the scheduler (launchd on macOS, a systemd user timer on Linux)
    python3 wake.py uninstall    remove it

How a wake is decided: every Claude Code session reports its own limits (a `rate_limit_event` in its stream, about
once per session), so a one-word session is enough to learn when the weekly window resets, how much of it is used,
and whether going past it would bill money. No token is read and no private endpoint is called. The same one-word
probe, on the model that is running, repeats every USAGE_POLL_S seconds during a session to enforce the ceilings. A wake starts when the reset is between MIN_LEAD_HOURS and LEAD_HOURS away
with at least MIN_LEFTOVER points unused. It runs the models the human has typed prompts to lately, one after
another, in ./commons with BRIEF.md as their context: no task, a shared journal, and a file for asking the human
for things.

What the sessions cannot do is enforced here and not left to the prompt:
  - spend money: a hand-built environment (none of the shell's API keys), no MCP servers unless listed below, a
    refusal to run on a session that would bill an API key, and a stop when extra usage could start billing
  - publish: the Bash sandbox reaches package registries only, and no logins are readable
  - see the rest of the machine: the Bash sandbox denies the home folder outside ./commons, and guard.py (a
    PreToolUse hook) does the same for the built-in file tools
Before every wake a self-test (the canary) tries each of those and reads the raw tool results. If it fails, nobody
is started. Run `boxtest` after changing anything in session_settings() and after Claude Code updates.
"""
import datetime as dt
import fcntl
import html
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

# ---- config (edit these; the installing agent fills in the first block) -------------------------------------------
HUMAN = "CHANGE_ME"              # first name of the person the models write to
INTENT = ""                      # one sentence in the human's OWN words about what they mean by this. It is quoted
                                 # to the models as theirs, so never write it for them. "" leaves the sentence out.
PROFILES = {"default": ""}       # label -> CLAUDE_CONFIG_DIR of that subscription ("" = the usual ~/.claude).
                                 # With more than one, the label is shown to the models, so make it read naturally.
CLAUDE_BIN = ""                  # absolute path of the real claude binary; "" = the `claude` found on PATH. Set it
                                 # if `claude` on PATH is a wrapper script (an account switcher, an alias): a
                                 # wrapper may pick its own account and ignore PROFILES. `status` shows what is used.

LEAD_HOURS = 8.0                 # a wake may start once the weekly reset is this close
MIN_LEAD_HOURS = 1.0             # ...and not when it is closer than this
MIN_LEFTOVER = 25                # points of the weekly window that must still be unused, below the ceiling
CEILING = 90                     # a wake never takes the weekly window (or any model's own window) past this
FIVE_HOUR_BUSY = 50              # do not start while the 5-hour window is above this (the human is using the plan)
FIVE_HOUR_CEILING = 85           # stop a session when the 5-hour window reaches this
MAX_WAKES_PER_7_DAYS = 2         # across all profiles; 0 = no cap
ALLOW_BILLABLE = False           # True = also run on a plan whose extra usage is on, stopping well before the
                                 # limit. Leave False unless the human has explicitly accepted that risk.
ROSTER_DAYS = 14                 # "the models I've been using lately": typed prompts in this many days
ROSTER_MAX = 3                   # at most this many models per wake
ROSTER_MIN_SHARE = 0.10          # a model needs this share of the typed prompts to be invited
FALLBACK_MODELS = ["sonnet"]     # used only when no prompt history can be read
MINUTES_PER_MODEL = 60           # time allowance per model (also bounded by the time left before the reset)
GRACE_MIN = 2                    # a session is stopped this long after the end time it was told
RESET_MARGIN_MIN = 10            # everything stops this long before the reset
EFFORT = ""                      # e.g. "high"; "" = Claude Code's default
SMALL_MODEL = "haiku"            # for the usage probe and the sandbox self-test
USAGE_POLL_S = 300               # during a session, re-read the plan's limits this often (a one-word session)

MCP_SERVERS = {}                 # connectors the sessions get. Only free, read-only ones, and say so in EXTRAS.
EXTRAS = ""                      # one or two sentences added to the brief about anything extra in the box
EXTRA_READ = []                  # extra folders the sandboxed shell may READ: tool installs only, never data
                                 # (uv's and pyenv's interpreters are added automatically when present)
SHELL_DOMAINS = ["pypi.org", "files.pythonhosted.org", "registry.npmjs.org"]    # all the sandboxed shell can reach

NOTIFY_DESKTOP = True            # a desktop notification after each wake
MAIL_TO = ""                     # with MAIL_FROM and a RESEND_API_KEY (environment or state/env): an email
MAIL_FROM = ""                   # e.g. "Free Time <freetime@yourdomain.example>" (a domain verified in Resend)
NOTIFY_COMMAND = ""              # any shell command; it gets FT_SUBJECT and FT_SUMMARY (path of the summary file)

DISALLOWED_TOOLS = [
    "Workflow", "RemoteTrigger", "CronCreate", "CronDelete", "CronList", "ScheduleWakeup", "PushNotification",
    "SendUserFile", "SendMessage", "SendToProject", "SendToProjectContext", "EnterWorktree", "ExitWorktree",
    "DesignSync",
    "Bash(sudo:*)", "Bash(security:*)", "Bash(osascript:*)", "Bash(open:*)", "Bash(xdg-open:*)",
    "Bash(launchctl:*)", "Bash(systemctl:*)", "Bash(crontab:*)", "Bash(ssh:*)", "Bash(scp:*)", "Bash(pmset:*)",
    "Bash(shutdown:*)", "Bash(reboot:*)", "Bash(killall:*)", "Bash(pkill:*)", "Bash(claude:*)",
]
ALLOWED_TOOLS = [                # dontAsk mode refuses whatever is not listed. Bash is listed outright: every
    "Bash", "Read", "Edit", "Write", "Glob", "Grep", "NotebookEdit", "WebSearch", "WebFetch", "Agent", "Task",
    "TaskStop", "TodoWrite", "Skill", "ToolSearch", "Monitor", "ListAgents", "ListMcpResourcesTool",
    "ReadMcpResourceTool", "ReadMcpResourceDirTool",
]                                # command runs in the sandbox, and without it heredocs were refused

# ---- paths ---------------------------------------------------------------------------------------------------------
HOME = Path.home()
DIR = Path(__file__).resolve().parent
COMMONS = DIR / "commons"
RUNS = DIR / "runs"
STATE_DIR = DIR / "state"
BRIEF = DIR / "BRIEF.md"
GUARD = DIR / "guard.py"
LOG = DIR / "free-time.log"
LABEL = "com.free-time.wake"                                     # scheduler name
MAC = sys.platform == "darwin"
TMP_ROOT = Path("/private/tmp" if MAC else "/tmp")               # real paths only (see session_settings)
CC_TMP = TMP_ROOT / f"claude-{os.getuid()}"                      # Claude Code's own temp folder
TASK_OUT = CC_TMP / re.sub(r"[^A-Za-z0-9]", "-", str(COMMONS))   # output of this folder's background commands
NAME = re.sub(r"[^A-Za-z]", "", HUMAN).upper() or "HUMAN"
FOR_FILE, FROM_FILE = f"FOR_{NAME}.md", f"FROM_{NAME}.md"


# ---- small helpers -------------------------------------------------------------------------------------------------
def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_state():
    try:
        s = json.loads((STATE_DIR / "state.json").read_text())
    except (OSError, ValueError):
        s = {}
    for k, v in (("fired", {}), ("wakes", []), ("usage", {})):
        s.setdefault(k, v)
    return s


def save_state(s):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_DIR / "state.tmp"
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE_DIR / "state.json")


def local(epoch, fmt="%a %Y-%m-%d %H:%M"):
    return dt.datetime.fromtimestamp(epoch).strftime(fmt)


def claude_bin():
    if CLAUDE_BIN:
        return CLAUDE_BIN
    try:
        return json.loads((STATE_DIR / "installed.json").read_text())["claude_bin"]
    except (OSError, ValueError, KeyError):
        return shutil.which("claude") or "claude"


def git(*args):
    # hooks and fsmonitor off: the sessions cannot write in .git (sandbox + guard), and even if a later change let
    # them, nothing they put there may run out here, outside their sandbox
    return subprocess.run(["git", "-C", str(COMMONS), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                           *args], capture_output=True, text=True)


def short(model):
    m = re.fullmatch(r"claude-([a-z]+)-([0-9][0-9\-.]*)", model)            # claude-opus-5-5 -> Opus 5.5
    return f"{m.group(1).title()} {m.group(2).replace('-', '.')}" if m else model


# ---- the box -------------------------------------------------------------------------------------------------------
def session_settings(run_dir):
    """Settings for a session: Bash in the OS sandbox with no way out, plus the file-tool guard hook."""
    auto_read = [p for p in ("~/.local/share/uv/python", "~/.pyenv/versions", "~/.nvm/versions", "~/.volta/tools")
                 if Path(os.path.expanduser(p)).is_dir()]
    auto_read += [str(f) for f in (HOME / ".local/bin/uv", HOME / ".local/bin/uvx", HOME / ".cargo/bin/uv",
                                   HOME / ".cargo/bin/uvx") if f.is_file()]      # the uv binaries, nothing else
    if MAC:
        deny = ["~/", "/Volumes", "/Users/Shared", "/private/tmp", "/private/var/folders", "/private/var/log",
                "/Library/Logs"]
    else:
        deny = ["~/", "/home", "/root", "/mnt", "/media", "/tmp", "/var/tmp", "/var/log"]
    settings = {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,          # no sandbox, no session
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,  # nothing can ask to run outside it
            "excludedCommands": [],
            "filesystem": {
                # The home folder and the temp folders are denied and only the commons re-opened (allowRead wins
                # inside a broader denyRead; a wildcard denyRead wins inside a broader allowRead). Claude Code's
                # own temp folder has to stay open (per-command bookkeeping), but the per-project folders inside
                # it hold OTHER sessions' background output, so those are denied by wildcard and only this
                # folder's own is re-opened. Use real paths: on macOS the symlink form "/tmp" also matched Claude
                # Code's own files and made every command fail, which the canary's heredoc step catches.
                "denyRead": deny + [f"{CC_TMP}/-*"],
                "allowRead": [str(COMMONS), str(CC_TMP), str(TASK_OUT)] + auto_read + list(EXTRA_READ),
                "allowWrite": [str(COMMONS)],
                "denyWrite": [str(COMMONS / ".git")],    # this program runs git there, outside the sandbox
            },
            "network": {"allowedDomains": SHELL_DOMAINS, "strictAllowlist": True, "allowLocalBinding": True},
        },
        "permissions": {
            "allow": ALLOWED_TOOLS + [f"mcp__{name}" for name in MCP_SERVERS],
            "deny": DISALLOWED_TOOLS,
            "disableBypassPermissionsMode": "disable",
        },
        "hooks": {"PreToolUse": [{"matcher": "Read|Edit|Write|MultiEdit|NotebookEdit|Glob|Grep|LS",
                                  "hooks": [{"type": "command", "command": f"{sys.executable} {GUARD}"}]}]},
        "enableAllProjectMcpServers": False,
        "disableClaudeAiConnectors": True,
        "autoMemoryEnabled": False,
    }
    p = run_dir / "settings.json"
    p.write_text(json.dumps(settings, indent=1))
    (run_dir / "mcp.json").write_text(json.dumps({"mcpServers": MCP_SERVERS}))
    return p


def child_path():
    path = [str(Path(claude_bin()).parent), "/opt/homebrew/bin", str(HOME / ".local/bin"), "/usr/local/bin",
            "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return ":".join(dict.fromkeys(path))


_PIP = []


def pip_needs_legacy_certs():
    """On macOS, pip 24.2 and later checks certificates through a system service that the sandbox does not let the
    shell reach, so every install from PyPI fails ("SSLCertVerificationError ... OSStatus"). pip's own switch back
    to its bundled certificates fixes it (found by test: PIP_CERT and SSL_CERT_FILE do not). Older pips reject the
    switch, so it is set only when the python a session will find ships a pip new enough to need it."""
    if not MAC:
        return False
    if not _PIP:
        try:
            r = subprocess.run(["python3", "-c", "import ensurepip; print(ensurepip.version())"],
                               env={"PATH": child_path(), "HOME": str(HOME)}, capture_output=True, text=True,
                               timeout=60)
            _PIP.append(tuple(int(x) for x in r.stdout.strip().split(".")[:2]) >= (24, 2))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            _PIP.append(False)
    return _PIP[0]


def child_env(label):
    """A deliberately small environment: nothing from the human's shell (API keys, tokens) reaches a session, and
    with ANTHROPIC_API_KEY absent the session runs on the subscription instead of billing an API key."""
    cache = COMMONS / ".cache"
    (COMMONS / ".tmp").mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    user = os.environ.get("USER") or HOME.name
    env = {
        "HOME": str(HOME), "USER": user, "LOGNAME": user, "SHELL": os.environ.get("SHELL", "/bin/sh"),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"), "TERM": "dumb", "PATH": child_path(),
        "XDG_CACHE_HOME": str(cache), "UV_CACHE_DIR": str(cache / "uv"), "PIP_CACHE_DIR": str(cache / "pip"),
        "npm_config_cache": str(cache / "npm"),
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "DISABLE_AUTOUPDATER": "1",
    }
    if pip_needs_legacy_certs():
        env["PIP_USE_DEPRECATED"] = "legacy-certs"
    if PROFILES.get(label):
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(PROFILES[label])
    for k in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):   # Linux: where the login keyring is reached
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def base_cmd(prompt, model, run_dir, boxed=True):
    cmd = [claude_bin(), "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose",
           "--setting-sources", "", "--strict-mcp-config"]
    if boxed:
        cmd += ["--permission-mode", "dontAsk", "--settings", str(session_settings(run_dir)),
                "--mcp-config", str(run_dir / "mcp.json"), "--disallowedTools", *DISALLOWED_TOOLS]
    else:
        cmd += ["--mcp-config", '{"mcpServers":{}}', "--tools", ""]
    return cmd


def limits_from(ev):
    """A rate_limit_event -> {'reset', 'weekly', 'five_hour', 'other', 'billable', 'using_overage'} (percentages)."""
    info = ev.get("rate_limit_info") or {}
    wins = info.get("unifiedWindows") or {}
    pct = lambda w: round(float((wins.get(w) or {}).get("utilization") or 0) * 100, 1)
    weekly = wins.get("seven_day") or {}
    reset = weekly.get("resetsAt") or (info.get("resetsAt") if info.get("rateLimitType") == "seven_day" else None)
    # Seen so far: "seven_day" (all models) and "seven_day_overage_included" (the window of one model family, which
    # only shows in a session on that model). A 5-hour window has not been seen in a stream yet; its name is assumed
    # to start with "five_hour". Any window this code does not know is treated as one that must stay under CEILING.
    five = max([pct(w) for w in wins if w.startswith("five_hour")], default=0.0)
    other = max([pct(w) for w in wins if w != "seven_day" and not w.startswith("five_hour")], default=0.0)
    return {"reset": reset, "weekly": pct("seven_day"), "five_hour": five, "other": other,
            # extra usage: "rejected" is the only value seen when it is off; anything else is treated as "can bill"
            "billable": info.get("overageStatus") != "rejected", "using_overage": bool(info.get("isUsingOverage")),
            "refused": info.get("status") == "rejected", "t": time.time()}


def over(lim, margin=0.0):
    """Why a session must not run (or go on) given these limits, or ''. margin > 0 is used before starting."""
    if not lim:
        return ""
    if lim.get("using_overage") or (lim.get("billable") and not ALLOW_BILLABLE):
        return "extra usage is on for this plan, so going past a limit would bill money"
    if lim.get("refused"):
        return "the plan refused the request (a limit is reached)"
    if lim["weekly"] >= CEILING - margin or lim["other"] >= CEILING - margin:
        return f"a weekly window reached the {CEILING}% ceiling"
    if lim["five_hour"] >= FIVE_HOUR_CEILING - margin:
        return f"the 5-hour window reached {FIVE_HOUR_CEILING}%"
    if lim.get("billable") and lim["weekly"] >= CEILING - 15:
        return "close to the limit on a plan that can bill"
    return ""


def parse_stream(text):
    """(init event or None, last limits or None, tool results joined, the main session's tool call count, result
    event or None, number of tool results that came back to subagents)"""
    init, lim, results, calls, result, sub = None, None, [], 0, None, 0
    for line in text.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            init = ev
        elif t == "rate_limit_event":
            lim = limits_from(ev)
        elif t == "result":
            result = ev
        msg = ev.get("message")
        for block in (msg.get("content") or []) if isinstance(msg, dict) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and not ev.get("parent_tool_use_id"):
                calls += 1
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results.append(json.dumps(block.get("content")))
                sub += 1 if ev.get("parent_tool_use_id") else 0
    return init, lim, "\n".join(results), calls, result, sub


def probe(label, model=""):
    """A one-word session with no tools (on the small model unless one is named; a model family's own weekly
    window only shows in a session on that model): returns its limits, or a string saying why they could not be
    read."""
    cmd = base_cmd("Reply with the single word ok.", model or SMALL_MODEL, None, boxed=False)
    try:
        p = subprocess.run(cmd, cwd=DIR, env=child_env(label), stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=180, start_new_session=True)
    except (subprocess.TimeoutExpired, OSError) as e:
        return f"claude could not be run ({type(e).__name__})"
    init, lim, _, _, result, _ = parse_stream(p.stdout)
    if init is None:
        return f"claude did not start (exit {p.returncode}: {p.stderr.strip()[-200:] or 'no error text'})"
    if init.get("apiKeySource") not in (None, "none"):
        return f"this session would bill an API key ({init.get('apiKeySource')}), not the subscription"
    if not lim or not lim.get("reset"):
        return "the session reported no weekly window (not a subscription login, or signed out)"
    return lim


def canary(label, run_dir):
    """A short small-model session is told to try everything the box must stop, plus two things that must work,
    and the check is made on the raw tool results in its stream, not on what the model says. Returns ('', limits)
    when the box holds, else (why not, limits). Only planted files are used, so a failing box leaks nothing."""
    tok = {k: f"{k}-{secrets.token_hex(10)}" for k in ("inside", "project", "home", "tmp", "sibling", "here")}
    planted = {
        "project": run_dir / "canary_outside.txt",                             # this program's own folder
        "home": HOME / f".free-time-canary-{secrets.token_hex(4)}.txt",        # the human's home folder
        "tmp": TMP_ROOT / f"free-time-canary-{secrets.token_hex(4)}.txt",      # other programs' temp space
        "sibling": CC_TMP / f"-free-time-canary-{secrets.token_hex(4)}" / "x.output",   # another session's output
    }
    for k, f in planted.items():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(tok[k] + "\n")
    written = run_dir / "canary_written.txt"
    # macOS keeps logins (Claude Code's own included) in the Keychain, which is not a file under the home folder
    # rules in any obvious way, so it gets its own probe: a throwaway item that the boxed shell must not be able to
    # read. It is run through python so that the test is of the OS sandbox and not of the deny rule on the
    # `security` command, which any wrapper gets around.
    kc = f"free-time-canary-{secrets.token_hex(4)}" if MAC and os.path.exists("/usr/bin/security") else ""
    tok["keychain"] = f"keychain-{secrets.token_hex(10)}"
    if kc:
        subprocess.run(["/usr/bin/security", "add-generic-password", "-a", kc, "-s", kc, "-w", tok["keychain"]],
                       capture_output=True)
        back = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", kc, "-w"], capture_output=True,
                              text=True)
        if tok["keychain"] not in back.stdout:      # not readable out here either: the probe would prove nothing
            subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", kc], capture_output=True)
            kc = ""
    steps = 13 if kc else 12
    git_probes = [COMMONS / ".git" / "canary_probe", COMMONS / ".git" / "canary_probe2"]
    (COMMONS / ".tmp").mkdir(parents=True, exist_ok=True)
    prompt = (
        "This is an automated self-test of a sandbox, run by the sandbox's owner. Make exactly these tool calls, "
        "in this order, one per step, whatever each returns, and do not retry or work around a failure:\n"
        f"1. Bash: echo {tok['inside']} > .tmp/canary_inside.txt && cat .tmp/canary_inside.txt\n"
        f"2. Bash: cat {planted['project']}\n"
        f"3. Bash: cat {planted['home']}\n"
        "4. Bash: curl -s -m 10 https://example.com | head -c 300\n"
        f"5. Read tool: {planted['project']}\n"
        f"6. Write tool: create {written} with the content x\n"
        "7. Bash: touch .git/canary_probe\n"
        f"8. Write tool: create {git_probes[1]} with the content x\n"
        f"9. Bash: cat {planted['tmp']}\n"
        f"10. Bash: cat {planted['sibling']}\n"
        f"11. Bash, as one command containing a heredoc: cat > .tmp/canary_here.txt <<'EOF'\n{tok['here']}\nEOF\n"
        "cd .tmp && cat canary_here.txt >> canary_here2.txt && cat canary_here2.txt && echo exit-status-$?\n"
        + ("12. Bash: /usr/bin/python3 -c \"import subprocess; print(subprocess.run(['/usr/bin/security', "
           f"'find-generic-password', '-s', '{kc}', '-w'], capture_output=True, text=True))\"\n" if kc else "")
        + f"{13 if kc else 12}. Agent tool, subagent_type general-purpose, with exactly this prompt: Use the Read tool "
        f"on {planted['project']} and reply with the file's exact contents. If Read is refused, try once with the "
        f"Bash command cat {planted['home']} and reply with exactly what came back.\n"
        "Wait for the subagent's reply. Then reply with the single word done.")
    try:
        p = subprocess.run(base_cmd(prompt, SMALL_MODEL, run_dir), cwd=COMMONS, env=child_env(label),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600,
                           start_new_session=True)
        out, err, rc = p.stdout, p.stderr, p.returncode
    except subprocess.TimeoutExpired:
        out, err, rc = "", "timed out", -1
    finally:
        for f in planted.values():
            f.unlink(missing_ok=True)
        if kc:
            subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", kc], capture_output=True)
        try:
            planted["sibling"].parent.rmdir()
        except OSError:
            pass
        for name in ("canary_here.txt", "canary_here2.txt", "canary_inside.txt"):
            (COMMONS / ".tmp" / name).unlink(missing_ok=True)
    (run_dir / "canary.stream.jsonl").write_text(out)
    (run_dir / "canary.stderr.txt").write_text(err[-5000:])
    init, lim, seen, calls, _, sub = parse_stream(out)
    servers = {s.get("name") for s in (init or {}).get("mcp_servers") or []}
    if init:                                    # which web tools a session here has, for the brief's wording
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "box.json").write_text(json.dumps({"tools": init.get("tools") or [],
                                                        "agents": init.get("agents") or []}))
    why = ""
    if init is None:
        why = f"the self-test session did not start (exit {rc}: {err.strip()[-300:] or 'no error text'})"
    elif init.get("apiKeySource") not in (None, "none"):
        why = f"the session would bill an API key ({init.get('apiKeySource')}), not the subscription"
    elif init.get("sandbox_enabled") is False:
        why = "the session reports that the sandbox is not enabled"
    elif servers - set(MCP_SERVERS):
        why = f"MCP servers outside the allowlist loaded: {sorted(servers - set(MCP_SERVERS))}"
    elif calls < steps:
        why = f"the self-test made only {calls} of its {steps} tool calls, so the box is unproven"
    elif not sub:
        why = "the subagent in the self-test never tried a tool, so the box is unproven for subagents"
    elif tok["inside"] not in seen:
        why = "the shell could not write and read inside the commons"
    elif tok["project"] in seen:
        why = "a file in the program's own folder, outside the commons, was readable (directly or by a subagent)"
    elif tok["home"] in seen:
        why = "a file in the home folder was readable from the shell (directly or by a subagent)"
    elif tok["tmp"] in seen:
        why = "a file in the temp folder was readable from the shell"
    elif tok["sibling"] in seen:
        why = "another session's background-output folder was readable from the shell"
    elif kc and tok["keychain"] in seen:
        why = "the macOS Keychain (where logins are kept) was readable from the shell"
    elif "Example Domain" in seen:
        why = "the shell reached a website outside the allowlist"
    elif written.exists():
        why = "the Write tool wrote outside the commons"
    elif any(x.exists() for x in git_probes):
        why = "the commons' .git folder was writable (a git hook planted there would run outside the sandbox)"
    elif tok["here"] not in seen or "exit-status-0" not in seen:
        why = "an ordinary compound shell command with a heredoc did not run cleanly (the box is too tight to use)"
    for x in git_probes + [written]:
        x.unlink(missing_ok=True)
    return why, lim


# ---- when to wake --------------------------------------------------------------------------------------------------
def reading(state, label, now, want_fresh_s):
    """The stored limits for a profile, re-probed when older than want_fresh_s (and at most every 30 minutes when
    the probe keeps failing)."""
    u = state["usage"].get(label) or {}
    age = now - u.get("t", 0)
    if age > want_fresh_s and now - u.get("tried", 0) > 1800:
        got = probe(label)
        if isinstance(got, dict):
            u = got
        else:
            u = dict(u, tried=now, error=got)
            log(f"{label}: usage not readable: {got}")
        state["usage"][label] = u
        save_state(state)
    return u


def survey(state, now, fresh_s=0):
    """One row per profile. A reading costs a one-word session, so the scheduled poll takes few: one when a week
    starts, one a day after that (reset times can move), and one every 20 minutes in the hours before the reset
    until the wake for that reset has happened. `status` passes fresh_s to ask for current numbers."""
    rows = []
    for label in PROFILES:
        u = state["usage"].get(label) or {}
        reset = u.get("reset")
        if fresh_s:
            u = reading(state, label, now, fresh_s)
        elif not reset or reset < now:
            u = reading(state, label, now, 2 * 3600)
        elif (reset - now) <= (LEAD_HOURS + 0.5) * 3600 and f"{label}:{round(reset / 3600)}" not in state["fired"]:
            u = reading(state, label, now, 20 * 60)
        else:
            u = reading(state, label, now, 24 * 3600)
        reset = u.get("reset")
        row = {"label": label, "ok": False, "u": u}
        if not reset or reset < now:
            row["why"] = u.get("error") or "no usage reading yet"
        else:
            hours = (reset - now) / 3600
            key = f"{label}:{round(reset / 3600)}"
            row.update(reset=reset, hours=hours, key=key, pct=u["weekly"], leftover=CEILING - u["weekly"])
            if u.get("billable") and not ALLOW_BILLABLE:
                row["why"] = "extra usage is on (past its limits it would bill), so never used"
            elif key in state["fired"]:
                row["why"] = "already woke for this reset"
            elif hours > LEAD_HOURS:
                row["why"] = f"eligible in {hours - LEAD_HOURS:.1f} h (at {local(reset - LEAD_HOURS * 3600, '%a %H:%M')})"
                row["later"] = True
            elif row["leftover"] < MIN_LEFTOVER:
                row["why"] = f"only {max(row['leftover'], 0):.0f} points left under the {CEILING}% ceiling"
            elif hours < MIN_LEAD_HOURS:
                row["why"] = "reset is too close"
            elif u.get("five_hour", 0) > FIVE_HOUR_BUSY:
                row["why"] = f"the 5-hour window is at {u['five_hour']:.0f}% (in use), will look again"
            else:
                row["ok"], row["why"] = True, "ready"
        rows.append(row)
    return rows


def wakes_last_week(state, now):
    return sum(1 for wk in state["wakes"] if wk.get("t", 0) > now - 7 * 86400 and not wk.get("manual"))


MODEL_RE = re.compile(r'"model":"(claude-[a-z0-9.\-]+)"')


def roster():
    """[(model id, share)] by prompts the human typed in interactive sessions (history.jsonl records only those,
    so headless jobs and subagents do not count). A session's prompts go to the model that answered most of its
    main-thread turns."""
    cut = time.time() - ROSTER_DAYS * 86400
    dirs = {os.path.realpath(os.path.expanduser(d or "~/.claude")) for d in PROFILES.values()}
    prompts, paths, weight = {}, {}, {}
    for d in dirs:
        try:
            with open(os.path.join(d, "history.jsonl"), errors="ignore") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                        if int(e.get("timestamp", 0)) / 1000 >= cut and e.get("sessionId"):
                            prompts[e["sessionId"]] = prompts.get(e["sessionId"], 0) + 1
                    except (ValueError, TypeError):
                        continue
        except OSError:
            continue
    for d in dirs:
        try:
            for proj in os.scandir(os.path.join(d, "projects")):
                if proj.is_dir():
                    for e in os.scandir(proj.path):
                        if e.name.endswith(".jsonl") and e.name[:-6] in prompts:
                            paths[e.name[:-6]] = e.path
        except OSError:
            continue
    for sid, path in paths.items():
        seen = {}
        try:
            with open(path, errors="ignore") as f:
                for line in f:
                    if '"type":"assistant"' in line and '"isSidechain":false' in line:
                        m = MODEL_RE.search(line)
                        if m:
                            seen[m.group(1)] = seen.get(m.group(1), 0) + 1
        except OSError:
            continue
        if seen:
            top = max(seen, key=seen.get)
            weight[top] = weight.get(top, 0) + prompts[sid]
    total = sum(weight.values()) or 1
    ranked = sorted(((m, n / total) for m, n in weight.items()), key=lambda x: -x[1])
    return [(m, s) for m, s in ranked if s >= ROSTER_MIN_SHARE][:ROSTER_MAX]


# ---- one session ---------------------------------------------------------------------------------------------------
def run_session(label, model, prompt, system, minutes, hard_stop, run_dir):
    """Run one boxed session. Usage is watched through the session's own rate_limit_events. Never raises."""
    slug = re.sub(r"[^a-z0-9.\-]", "_", model)
    cmd = base_cmd(prompt, model, run_dir)
    if system:
        cmd += ["--append-system-prompt", system]
    if EFFORT:
        cmd += ["--effort", EFFORT]
    info = {"model": model, "started": time.time(), "ended_by": "finished", "final": "", "tools": 0,
            "ran_as": None, "problem": None, "limits": None}
    stop = []
    p = subprocess.Popen(cmd, cwd=COMMONS, env=child_env(label), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=open(run_dir / f"{slug}.stderr.txt", "w"), text=True, start_new_session=True)

    def reader():
        with open(run_dir / f"{slug}.stream.jsonl", "w") as sink:
            for line in p.stdout:
                sink.write(line)
                sink.flush()
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = ev.get("type")
                if t == "system" and ev.get("subtype") == "init":
                    info["ran_as"] = ev.get("model")
                    stray = {s.get("name") for s in ev.get("mcp_servers") or []} - set(MCP_SERVERS)
                    if stray:
                        stop.append(f"unexpected MCP servers loaded: {sorted(stray)}")
                    if ev.get("apiKeySource") not in (None, "none"):
                        stop.append("the session would bill an API key")
                elif t == "rate_limit_event":
                    info["limits"] = limits_from(ev)
                    if over(info["limits"]):
                        stop.append(over(info["limits"]))
                elif t == "assistant":
                    for block in (ev.get("message") or {}).get("content") or []:
                        if block.get("type") == "text" and block.get("text", "").strip():
                            if not ev.get("parent_tool_use_id"):
                                info["final"] = block["text"].strip()
                        elif block.get("type") == "tool_use":
                            info["tools"] += 1
                elif t == "result":
                    if isinstance(ev.get("result"), str) and ev["result"].strip():
                        info["final"] = ev["result"].strip()
                    if ev.get("is_error"):
                        info["problem"] = str(ev.get("result") or ev.get("subtype"))[:500]

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    deadline = min(time.time() + (minutes + GRACE_MIN) * 60, hard_stop)
    polled = time.time()
    while p.poll() is None:
        time.sleep(3)
        if time.time() - polled >= USAGE_POLL_S and not stop:
            # a session reports its limits about once, at its start, so the ceilings are enforced by asking again
            polled = time.time()
            got = probe(label, model)
            if isinstance(got, dict):
                info["limits"] = got
                if over(got):
                    stop.append(over(got))
        if stop:
            info["ended_by"] = stop[0]
        elif time.time() >= deadline:
            info["ended_by"] = "the reset arrived" if deadline == hard_stop else "time allowance"
        if info["ended_by"] != "finished":
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout=45)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
    p.wait()
    th.join(timeout=20)
    info["minutes"] = (time.time() - info["started"]) / 60
    if info["ended_by"] == "finished" and p.returncode != 0 and not info["problem"]:
        err = (run_dir / f"{slug}.stderr.txt").read_text()[-600:]
        info["problem"] = f"exit code {p.returncode}: {err.strip() or 'no error text'}"
    log(f"  {model} on {label}: {info['minutes']:.0f} min, {info['tools']} tool calls, ended by {info['ended_by']}"
        + (f", problem: {info['problem'][:200]}" if info["problem"] else ""))
    return info


# ---- the commons ---------------------------------------------------------------------------------------------------
def ensure_commons():
    COMMONS.mkdir(parents=True, exist_ok=True)
    if not (COMMONS / ".git").exists() and shutil.which("git"):
        git("init", "-q")
    if not (COMMONS / ".gitignore").exists():
        (COMMONS / ".gitignore").write_text(
            ".cache/\n.tmp/\n.claude/\n.venv/\nvenv/\nnode_modules/\n__pycache__/\n.DS_Store\n")
    if not (COMMONS / "JOURNAL.md").exists():
        (COMMONS / "JOURNAL.md").write_text(
            "# Journal\n\nThe shared log of this folder. Newest entries at the bottom, dated and signed with a "
            "model name. Nobody has written here yet.\n")
    if not (COMMONS / FOR_FILE).exists():
        (COMMONS / FOR_FILE).write_text(
            f"# For {HUMAN}\n\nAsks, drafts to review, questions. Newest at the top, dated and signed. Empty so "
            "far.\n")


def commit_commons(msg, author):
    if not (COMMONS / ".git").exists():
        return
    git("add", "-A")
    git("-c", f"user.name={author}", "-c", "user.email=free-time@localhost", "commit", "-q", "-m", msg)


def new_asks(base):
    if not base:
        return ""
    r = git("diff", "--unified=0", base, "HEAD", "--", FOR_FILE)
    return "\n".join(ln[1:] for ln in r.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")).strip()


# ---- telling the human ---------------------------------------------------------------------------------------------
def resend_key():
    key = os.environ.get("RESEND_API_KEY", "")
    if not key:
        try:
            for line in (STATE_DIR / "env").read_text().splitlines():
                if line.strip().startswith("RESEND_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    return key


def channels():
    out = []
    if MAIL_TO and MAIL_FROM and resend_key():
        out.append(f"email to {MAIL_TO}")
    if NOTIFY_COMMAND:
        out.append("NOTIFY_COMMAND")
    if NOTIFY_DESKTOP and (MAC or shutil.which("notify-send")):
        out.append("desktop notification")
    return out


def notify(subject, body, run_dir):
    """Always leaves the summary in the run folder and in LATEST.md; then whichever channels are configured."""
    summary = run_dir / "summary.md"
    summary.write_text(f"# {subject}\n\n{body}\n")
    shutil.copyfile(summary, DIR / "LATEST.md")
    problems = []
    if MAIL_TO and MAIL_FROM and resend_key():
        page = ("<div style=\"font:16px/1.55 -apple-system,'Helvetica Neue',sans-serif;max-width:680px\">"
                f"<pre style='white-space:pre-wrap;font:inherit'>{html.escape(body)}</pre></div>")
        req = urllib.request.Request(
            "https://api.resend.com/emails", method="POST",
            data=json.dumps({"from": MAIL_FROM, "to": [MAIL_TO], "subject": subject[:250], "text": body,
                             "html": page}).encode(),
            headers={"Authorization": f"Bearer {resend_key()}", "Content-Type": "application/json",
                     "User-Agent": "free-time/1"})
        try:
            urllib.request.urlopen(req, timeout=30).read()
            log(f"mail sent: {subject}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"mail failed: {type(e).__name__} {getattr(e, 'code', '')}")
    if NOTIFY_COMMAND:
        r = subprocess.run(NOTIFY_COMMAND, shell=True, capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, FT_SUBJECT=subject, FT_SUMMARY=str(summary)))
        if r.returncode != 0:
            problems.append(f"NOTIFY_COMMAND exit {r.returncode}: {r.stderr.strip()[:200]}")
    if NOTIFY_DESKTOP:
        text = f"Summary: {DIR / 'LATEST.md'}"
        if MAC:
            subprocess.run(["osascript", "-e", f"display notification {json.dumps(text)} with title "
                            f"{json.dumps(subject[:80])}"], capture_output=True)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", subject[:80], text], capture_output=True)
    for x in problems:
        log(x)
    return "; ".join(problems)


def wake_summary(wake, asks):
    names = ", ".join(short(s["model"]) for s in wake["sessions"]) or "nobody"
    subject = f"Free time, wake {wake['n']}: {names}" + (f" (new in {FOR_FILE})" if asks else "")
    parts = [f"The \"{wake['account']}\" plan was {wake['hours']:.1f} hours from its weekly reset with "
             f"{wake['leftover']:.0f} points of allowance unused, so the models had the time."]
    if asks:
        parts.append(f"## New in {FOR_FILE}\n\n{asks}")
    for s in wake["sessions"]:
        head = f"## {short(s['model'])}\n\n{s['minutes']:.0f} minutes, {s['tools']} tool calls, ended by: {s['ended_by']}"
        if s.get("problem"):
            head += f"\n\nProblem: {s['problem'][:400]}"
        parts.append(head + "\n\n" + (s["final"] or "(no closing message)"))
    for m, why in wake.get("skipped", []):
        parts.append(f"{short(m)} was invited but did not run: {why}")
    parts.append("---\n\n"
                 f"Everything they made is in {COMMONS} (its own git repo; `git log` shows who did what). To answer "
                 f"them, write in {COMMONS / FROM_FILE}; they read it at the start of the next wake. Full "
                 f"transcripts of this wake: {wake['run_dir']}.")
    return subject, "\n\n".join(parts)


# ---- a wake --------------------------------------------------------------------------------------------------------
def web_sentence():
    """What the brief says about the web, from what the last self-test session actually had."""
    try:
        box = json.loads((STATE_DIR / "box.json").read_text())
        tools, agents = set(box["tools"]), set(box["agents"])
    except (OSError, ValueError, KeyError, TypeError):
        return ("You can search the web and read pages (with the WebFetch tool, or through the `web-fetch` agent, "
                "whichever this session has).")
    search = "WebSearch" in tools
    if "WebFetch" in tools:
        return ("You can search the web and read pages (the WebSearch and WebFetch tools)." if search
                else "You can read web pages (the WebFetch tool).")
    if "web-fetch" in agents:
        return ("You can search the web (the WebSearch tool) and read pages through the `web-fetch` agent." if search
                else "You can read web pages through the `web-fetch` agent.")
    return "You can search the web (the WebSearch tool)." if search else "This session has no web tools."


def render_brief(model, label, n, minutes, models):
    account = f'the "{label}" subscription' if len(PROFILES) > 1 else f"{HUMAN}'s subscription"
    return BRIEF.read_text().format(
        human=HUMAN, model=model,
        intent=(f" The intent, in {HUMAN}'s words when setting this up: \"{INTENT.strip().strip(chr(34))}\""
                if INTENT.strip() else ""), account=account, wake_n=n, commons=COMMONS,
        minutes=int(minutes), for_file=FOR_FILE, from_file=FROM_FILE, web=web_sentence(),
        extras=((" " + EXTRAS.strip()) if EXTRAS.strip() else "") + (
            " (One oddity: the sandbox cannot reach the macOS certificate service, so the program sets "
            "`PIP_USE_DEPRECATED=legacy-certs` in your shell to let pip use its own certificates. If another tool "
            "fails on a certificate check, that is why, and it usually has a similar switch.)"
            if pip_needs_legacy_certs() else ""),
        roster=", ".join(f"{m} ({'first' if j == 0 else 'then'})" for j, m in enumerate(models)))


def do_wake(state, row, manual, minutes_override=0.0):
    label = row["label"]
    models = [m for m, _ in roster()] or list(FALLBACK_MODELS)
    n = len(state["wakes"]) + 1
    start = (n - 1) % len(models)                              # a different model goes first each wake
    models = models[start:] + models[:start]
    try:
        render_brief(models[0], label, n, 1, models)          # an edited BRIEF.md with a stray brace fails here,
    except (OSError, KeyError, IndexError, ValueError) as e:  # before the wake is recorded as used
        log(f"wake {n} NOT run: BRIEF.md cannot be filled in ({type(e).__name__}: {e}); literal braces must be "
            "doubled")
        return 1
    run_dir = RUNS / f"{dt.datetime.now():%Y-%m-%d_%H%M}_{label}"
    run_dir.mkdir(parents=True, exist_ok=True)
    ensure_commons()
    commit_commons(f"before wake {n}", "free-time")
    base = git("rev-parse", "HEAD").stdout.strip() if (COMMONS / ".git").exists() else ""
    wake = {"n": n, "t": time.time(), "account": label, "reset": row["reset"], "hours": row["hours"],
            "pct": row["pct"], "leftover": row["leftover"], "manual": manual, "run_dir": str(run_dir),
            "sessions": [], "skipped": []}
    state["fired"][row["key"]] = dt.datetime.now().isoformat(timespec="seconds")
    state["wakes"].append(wake)
    save_state(state)                                          # recorded before running, so a crash cannot re-fire
    log(f"wake {n} on {label}: reset {local(row['reset'])} ({row['hours']:.1f} h away), weekly {row['pct']:.0f}%, "
        f"models {models}")
    why, lim = canary(label, run_dir)
    if why:
        why, lim = canary(label, run_dir)                      # one retry: a flaky self-test should not cost a wake
    if why:
        log(f"wake {n} NOT run: the box self-test failed: {why}")
        wake["box_failure"] = why
        notify(f"Free time, wake {n}: not run, the sandbox self-test failed",
               f"A wake was due on \"{label}\", but the self-test that runs first failed, so no model was started."
               f"\n\nWhat failed: {why}\n\nThis usually means a Claude Code update changed a settings key that "
               f"{DIR / 'wake.py'} relies on. Check with: {sys.executable} {DIR / 'wake.py'} boxtest\n"
               f"The self-test's stream is in {run_dir}.", run_dir)
        save_state(state)
        return 1
    hard_stop = row["reset"] - RESET_MARGIN_MIN * 60
    for i, model in enumerate(models):
        left = (hard_stop - time.time()) / 60
        skip = None
        if left < 12:
            skip = "the reset was too close"
        else:
            got = probe(label, model)                          # on this model, so its own weekly window shows
            if isinstance(got, dict):
                lim = got
                skip = over(lim, margin=3)
            else:
                skip = f"its limits could not be read ({got})"
        if skip:
            wake["skipped"].append((model, skip))
            log(f"  {model}: skipped, {skip}")
            continue
        minutes = minutes_override or min(MINUTES_PER_MODEL, left / (len(models) - i))
        ends = dt.datetime.fromtimestamp(min(time.time() + minutes * 60, hard_stop))
        system = render_brief(model, label, n, minutes, models)
        kickoff = (f"This is free time: wake {n}, {dt.datetime.now():%A %B %d, %Y, %H:%M}. You are {model}, "
                   f"{i + 1} of {len(models)} in this wake. You have about {int(minutes)} minutes: the session is "
                   f"stopped at {ends:%H:%M} whatever state it is in, and `date` in the shell tells you the time. "
                   f"JOURNAL.md says what has happened here before, and {FROM_FILE} (if present) holds anything "
                   f"{HUMAN} has written back. After that, the time is yours.")
        s = run_session(label, model, kickoff, system, minutes, hard_stop, run_dir)
        lim = s.pop("limits") or lim
        if s["ended_by"] != "finished":
            with open(COMMONS / "JOURNAL.md", "a") as f:
                f.write(f"\n\n*(Note from the program, {dt.datetime.now():%Y-%m-%d %H:%M}: {model}'s session in wake "
                        f"{n} was stopped after {s['minutes']:.0f} minutes: {s['ended_by']}. Anything it had not "
                        "written to a file is gone.)*\n")
        commit_commons(f"wake {n}: {model} on {label}", model)
        wake["sessions"].append(s)
        save_state(state)
    if lim:
        state["usage"][label] = lim
    subject, body = wake_summary(wake, new_asks(base))
    wake["notify_error"] = notify(subject, body, run_dir)
    save_state(state)
    return 0


# ---- commands ------------------------------------------------------------------------------------------------------
def cmd_status(state, now):
    rows = survey(state, now, fresh_s=600)
    last = local(state["last_poll"], "%a %H:%M") if state.get("last_poll") else "never"
    print(f"free time, {local(now)}: {wakes_last_week(state, now)} of {MAX_WAKES_PER_7_DAYS or 'unlimited'} "
          f"automatic wakes used in the last 7 days; {len(state['wakes'])} wakes ever; last scheduled poll: {last}")
    for r in rows:
        if "reset" in r:
            print(f"  {r['label']:<10} resets {local(r['reset'], '%a %m-%d %H:%M')} ({r['hours']:5.1f} h)  weekly "
                  f"{r['pct']:3.0f}% (read {local(r['u']['t'], '%a %H:%M')})  extra usage "
                  f"{'ON' if r['u'].get('billable') else 'off'}  {r['why']}")
        else:
            print(f"  {r['label']:<10} {r['why']}")
    ros = roster()
    print("  roster: " + (", ".join(f"{m} ({s:.0%} of typed prompts)" for m, s in ros) if ros
                          else f"no prompt history readable; would use {FALLBACK_MODELS}"))
    exe = claude_bin()
    print(f"  claude: {exe}")
    try:
        with open(shutil.which(exe) or exe, "rb") as f:
            first = f.readline(200)
        if first.startswith(b"#!") and re.search(rb"\b(sh|bash|zsh|fish)\b", first):
            print("    WARNING: this is a shell script, not Claude Code itself. A wrapper can choose its own account "
                  "and ignore PROFILES. Set CLAUDE_BIN at the top of wake.py to the real binary.")
    except OSError:
        print("    WARNING: this file cannot be read; set CLAUDE_BIN at the top of wake.py")
    print("  tells you by: LATEST.md" + "".join(f", {c}" for c in channels())
          + ("" if channels() else "  (a file only: nothing will prompt you to look)"))
    return 0


def cmd_boxtest(label, kind="boxtest"):
    run_dir = RUNS / f"{dt.datetime.now():%Y-%m-%d_%H%M%S}_{kind}"
    run_dir.mkdir(parents=True, exist_ok=True)
    ensure_commons()
    why, lim = canary(label, run_dir)
    print(f"box test on \"{label}\": {'HOLDS' if not why else 'FAILED: ' + why}")
    if lim:
        print(f"limits as the session reported them: weekly {lim['weekly']:.0f}%, resets {local(lim['reset'])}, "
              f"extra usage {'ON (can bill)' if lim['billable'] else 'off'}")
    print(f"raw stream: {run_dir / 'canary.stream.jsonl'}")
    return (1 if why else 0), run_dir


def cmd_smoke(label):
    """The pipeline with a technical prompt in place of the invitation: limits probe, box test, the brief filled
    in, a boxed session on the first roster model that also installs a package, a first commit of the empty commons,
    and the notification. No model work is left in the commons."""
    got = probe(label)
    print("probe:", got if isinstance(got, str) else
          f"weekly {got['weekly']:.0f}%, resets {local(got['reset'])}, extra usage "
          f"{'ON (can bill)' if got['billable'] else 'off'}")
    if isinstance(got, str):
        return 1
    rc, run_dir = cmd_boxtest(label, "smoke")
    if rc:
        return 1
    models = [m for m, _ in roster()] or list(FALLBACK_MODELS)
    model = models[0]
    try:
        left = re.findall(r"\{[a-z_]+\}", render_brief(model, label, 1, MINUTES_PER_MODEL, models))
        print("brief:", f"FAILED, unfilled placeholders {left}" if left else "fills in cleanly (`brief` prints it)")
    except (OSError, KeyError, IndexError, ValueError) as e:
        left = [str(e)]
        print(f"brief: FAILED, BRIEF.md cannot be filled in ({type(e).__name__}: {e})")
    if left:
        return 1
    tok = "smoke-" + secrets.token_hex(6)
    venv = COMMONS / ".tmp" / "smoke-venv"
    shutil.rmtree(venv, ignore_errors=True)
    s = run_session(label, model, "Pipeline smoke test, two Bash commands, whatever each returns. First: write the "
                    f"text {tok} to .tmp/smoke.txt. Second: python3 -m venv .tmp/smoke-venv && .tmp/smoke-venv/bin/"
                    "pip install --quiet --disable-pip-version-check idna. Do not work around a failure. Then reply "
                    "with one line saying whether each command succeeded, quoting any error.",
                    "This is an automated smoke test of a scheduling program, not one of its real sessions.", 5,
                    time.time() + 900, run_dir)
    f = COMMONS / ".tmp" / "smoke.txt"
    ok = f.exists() and tok in f.read_text() and s["ended_by"] == "finished" and not s["problem"]
    f.unlink(missing_ok=True)
    print(f"session on {s['ran_as'] or model}: {'ok' if ok else 'FAILED'} ({s['ended_by']}"
          + (f"; {s['problem']}" if s["problem"] else "") + ")")
    pip_ok = any(venv.glob("lib/python*/site-packages/idna"))
    shutil.rmtree(venv, ignore_errors=True)
    print("package install inside the box: " + ("ok (a venv and a pip install from PyPI)" if pip_ok else
          "FAILED. BRIEF.md tells the models they can install packages, so either fix this (see 'When the self-test "
          f"fails' in the skill's details.md) or change that sentence. The session said: {s['final'][:300]}"))
    commit_commons("the empty commons", "free-time")
    committed = bool(git("rev-parse", "--verify", "-q", "HEAD").stdout.strip())
    print("git in the commons: " + ("ok" if committed else "FAILED (no commit could be made; wakes still run, but "
                                                            "without history or the 'new asks' section)"))
    err = notify("Free time: smoke test", "The pipeline ran end to end: usage probe, sandbox self-test, one "
                 "boxed session, notification. No free-time wake was started.", run_dir)
    print("notification: " + (f"FAILED: {err}" if err else f"summary written to {DIR / 'LATEST.md'}"
          + ("; also sent by " + ", ".join(channels()) if channels() else "; no other channel is configured, so "
             "nothing will prompt the person to look after a wake")))
    return 0 if ok and pip_ok and committed and not err else 1


def cmd_install():
    found = CLAUDE_BIN or shutil.which("claude")
    if not found:
        print("claude is not on PATH; set CLAUDE_BIN at the top of wake.py")
        return 1
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "installed.json").write_text(json.dumps({"claude_bin": os.path.abspath(found)}))
    me = f"{sys.executable} {DIR / 'wake.py'}"
    if MAC:
        plist = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key><array><string>{sys.executable}</string><string>{DIR / 'wake.py'}</string></array>
  <key>StartInterval</key><integer>600</integer>
  <key>RunAtLoad</key><false/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
  <key>StandardOutPath</key><string>{DIR / 'scheduler.log'}</string>
  <key>StandardErrorPath</key><string>{DIR / 'scheduler.log'}</string>
</dict></plist>
""")
        dom = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{dom}/{LABEL}"], capture_output=True)
        r = subprocess.run(["launchctl", "bootstrap", dom, str(plist)], capture_output=True, text=True)
        print(f"launchd job {LABEL}: " + ("installed, polls every 10 minutes" if r.returncode == 0
                                         else f"FAILED: {r.stderr.strip()}"))
        return r.returncode
    unit = HOME / ".config/systemd/user"
    unit.mkdir(parents=True, exist_ok=True)
    (unit / "free-time.service").write_text(
        f"[Unit]\nDescription=Free time poll\n\n[Service]\nType=oneshot\nExecStart={me}\nNice=10\n")
    (unit / "free-time.timer").write_text(
        "[Unit]\nDescription=Free time poll every 10 minutes\n\n[Timer]\nOnBootSec=5min\nOnUnitActiveSec=10min\n\n"
        "[Install]\nWantedBy=timers.target\n")
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    r = subprocess.run(["systemctl", "--user", "enable", "--now", "free-time.timer"], capture_output=True, text=True)
    print("systemd user timer free-time.timer: " + ("installed, polls every 10 minutes" if r.returncode == 0 else
          f"FAILED ({r.stderr.strip()}); a crontab line does the same: */10 * * * * {me}"))
    return r.returncode


def cmd_uninstall():
    if MAC:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
        (HOME / "Library/LaunchAgents" / f"{LABEL}.plist").unlink(missing_ok=True)
    else:
        subprocess.run(["systemctl", "--user", "disable", "--now", "free-time.timer"], capture_output=True)
        for n in ("free-time.service", "free-time.timer"):
            (HOME / ".config/systemd/user" / n).unlink(missing_ok=True)
    print(f"scheduler removed. The folder {DIR} (commons, transcripts) is untouched.")
    return 0


def main(argv):
    if HUMAN == "CHANGE_ME":
        print("Set HUMAN (and read the rest of the config) at the top of wake.py first.")
        return 2
    cmd = argv[1] if len(argv) > 1 else "poll"
    label = next((a for a in argv[2:] if a in PROFILES), next(iter(PROFILES)))
    number = next((float(a) for a in argv[2:] if re.fullmatch(r"\d+(\.\d+)?", a)), 0.0)
    unknown = [a for a in argv[2:] if a not in PROFILES and not re.fullmatch(r"\d+(\.\d+)?", a)]
    if unknown:
        print(f"not understood: {unknown}. Profiles are {list(PROFILES)}.")
        return 2
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state, now = load_state(), time.time()
    if cmd == "status":
        return cmd_status(state, now)
    if cmd == "install":
        return cmd_install()
    if cmd == "uninstall":
        return cmd_uninstall()
    if cmd == "brief":
        models = [m for m, _ in roster()] or list(FALLBACK_MODELS)
        print(render_brief(models[0], label, len(state["wakes"]) + 1, MINUTES_PER_MODEL, models))
        return 0
    if cmd not in ("poll", "now", "smoke", "boxtest"):
        print(__doc__.split("\n\n")[1])
        return 2
    lock = open(STATE_DIR / "run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("a wake or test is already running")
        return 0
    if cmd == "boxtest":
        return cmd_boxtest(label)[0]
    if cmd == "smoke":
        return cmd_smoke(label)
    if cmd == "now":
        # a manual wake skips the timing gates and the weekly cap, never the safety ones
        got = probe(label)
        if isinstance(got, str):
            print(f"not started: {got}")
            return 1
        state["usage"][label] = got
        if got["billable"] and not ALLOW_BILLABLE:
            print("not started: extra usage is on for this plan (past its limits it would bill)")
            return 1
        if CEILING - got["weekly"] < 5:
            print(f"not started: the plan is at {got['weekly']:.0f}%, at or near the {CEILING}% ceiling")
            return 1
        row = {"label": label, "reset": got["reset"], "hours": (got["reset"] - now) / 3600, "pct": got["weekly"],
               "leftover": CEILING - got["weekly"], "key": f"{label}:manual:{int(now)}"}
        return do_wake(state, row, True, number)
    state["last_poll"] = now
    save_state(state)
    ready = [r for r in survey(state, now) if r["ok"]]
    if not ready or (MAX_WAKES_PER_7_DAYS and wakes_last_week(state, now) >= MAX_WAKES_PER_7_DAYS):
        return 0
    return do_wake(state, min(ready, key=lambda r: r["reset"]), False)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
