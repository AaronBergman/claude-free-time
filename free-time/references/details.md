# Free time: details

Read the section you need. Contents: how a wake is decided, who is invited, the box in detail, what is and is not tested, self-test failures, more than one subscription, email and other notifications, giving the sessions more, changing the brief, removing everything.

## How a wake is decided

Each poll looks at the stored limits for every profile in `PROFILES`. A wake starts on a profile when all of these hold:

- its weekly reset is between `MIN_LEAD_HOURS` (1) and `LEAD_HOURS` (8) away
- at least `MIN_LEFTOVER` (25) points are unused under `CEILING` (90), so a plan at 70% used does not wake
- extra usage is off for the plan (or `ALLOW_BILLABLE` was set on purpose)
- the 5-hour window is not above `FIVE_HOUR_BUSY` (50), which would mean the person is working right now
- no wake has happened for this reset, and fewer than `MAX_WAKES_PER_7_DAYS` automatic wakes in the last week

The wake is recorded before any session starts, so a crash cannot make it fire twice. The sandbox self-test runs first; if it fails twice, nobody is started, the person is notified, and that reset is skipped.

Reading the limits costs a one-word session on the small model, so the poll reads rarely: once when a week starts, once a day after that, and every 20 minutes in the last hours before the reset. `status` takes a new reading when the stored one is more than 10 minutes old.

During a session the program re-reads the limits every `USAGE_POLL_S` seconds with a one-word session on the same model (a model family's own weekly window only shows up in a session on that model) and stops the session if the weekly window or any other window reaches `CEILING`, if the 5-hour window reaches `FIVE_HOUR_CEILING`, or if extra usage is found to be on. Sessions also stop at their time allowance, and everything stops `RESET_MARGIN_MIN` minutes before the reset.

## Who is invited

`roster()` reads `history.jsonl` in each profile's Claude folder, which records only prompts typed in interactive sessions (headless jobs and subagents are not in it), and joins each session to its transcript to see which model answered most of its main-thread turns. There is one roster for all profiles together: it answers "which models does this person work with", not "which models ran on this plan". Models with at least `ROSTER_MIN_SHARE` of the typed prompts in the last `ROSTER_DAYS` days are invited, at most `ROSTER_MAX`, most-used first, and the starting position rotates each wake. Model IDs are used exactly as found. If no history can be read, `FALLBACK_MODELS` is used.

To fix the roster by hand, replace the body of `roster()` with a list such as `return [("claude-opus-4-8", 1.0)]`, using model IDs the person gives you.

The models run one after another in the same folder, each in a new conversation. They do not remember earlier wakes; the journal is the memory.

## The box in detail

| What | How |
|---|---|
| No money | Environment built by hand in `child_env()`: no API keys, no tokens. Refuses a session whose `apiKeySource` is not `none`. Skips and stops on plans that can bill. No MCP servers unless listed in `MCP_SERVERS`. |
| No publishing | Bash sandbox network allowlist is `SHELL_DOMAINS` (package registries) with `strictAllowlist`. No logins are readable: the home folder is denied, and the macOS Keychain is checked by the self-test. Outward tools (notifications, messages, schedules, remote triggers) are denied. |
| No view of the machine | Bash sandbox `denyRead` on the home folder, other volumes and temp folders, re-opening only the commons, Claude Code's own temp folder (minus other sessions' output folders) and tool installs such as uv's interpreters. `guard.py` applies the same rule to Read, Edit, Write, Glob, Grep and NotebookEdit, resolving symlinks, and fails closed. `--setting-sources ""` plus three environment switches mean no CLAUDE.md, memory, hooks, plugins or claude.ai connectors of the person's are loaded. |
| No escape from the sandbox | `allowUnsandboxedCommands: false`, `failIfUnavailable: true`, permission mode `dontAsk`, bypass mode disabled. |
| The program's own git | The sessions cannot write `commons/.git` (a hook planted there would run outside the sandbox), and the program runs git with hooks and fsmonitor off anyway. |

Known gaps, to state and not hide:

- Anthropic's documentation describes the Bash sandbox as not a security boundary in the way a virtual machine or container is.
- WebSearch and WebFetch run outside the Bash sandbox. They can read any public page, and a request's address can carry a little text outward.
- The deny rules on commands (`sudo`, `ssh`, `open` and so on) are a convenience; a wrapper gets around them. What holds is the sandbox underneath, which is why the self-test goes through python for the Keychain probe.
- Claude Code's built-in skills and agent types still load in a session (`--setting-sources ""` removes the person's own, not the built-in ones). The tools a scheduling or messaging skill would need are denied, and subagents run under the same sandbox and the same guard, which the self-test checks with one subagent read.
- The program's own folder outside `commons/` (the brief, the transcripts of other sessions, `wake.py`) is denied like the rest of the home folder, provided the install folder is under the home folder. Installing elsewhere (for example on another volume) is untested: run `boxtest` and read its result.

## What is and is not tested

Tested on macOS (Apple Silicon, Claude Code current in December 2026, python 3.9): the limits probe on a plan with extra usage off and on one with it on, the self-test (13 probes), the file guard directly and through a subagent, a boxed session, a pip install and an npm install inside the box, a web search and a page read through the `web-fetch` agent from inside the box, the wake logic with stubbed sessions, the launchd poll, install and uninstall, and a fresh agent installing from this skill alone. The self-test has also been seen to fail when it should: in the hand-built setup this skill was generalized from, a bad rule made the shell unusable and the test caught it. Real wakes have run only in that original setup, which shares the sandbox settings, the guard and the brief but read usage a different way.

Not tested:

- Linux. The paths and the systemd timer are written but have never run. The sandbox there needs `bubblewrap` and `socat`. Credentials are a file under the home folder, which the home-folder probe covers in principle.
- The 5-hour window. Its name in the limits stream has not been observed and is assumed to start with `five_hour`. If the assumption is wrong, the two 5-hour settings do nothing; the weekly ceilings still work. To check on a day of heavy use: run `status`, then look for `unifiedWindows` in the newest `runs/*/` stream or run a session with `--output-format stream-json --verbose` and read its `rate_limit_event`.
- Email through Resend in this portable form (the original setup's email worked; this version's sender is simpler and is exercised only if configured, so run `smoke` after configuring it).
- A session being stopped by the mid-session limits probe in real conditions (the logic is unit-tested, the trigger has not happened).

## When the self-test fails

The message names the probe. Common causes:

- "the self-test session did not start": Claude Code is not signed in for this profile, or the claude binary is not where the program looks (`status` prints the path; it comes from `CLAUDE_BIN`, else from what `install` recorded in `state/installed.json`, else from the PATH), or a settings key is rejected by a newer version (read `runs/<latest>/canary.stderr.txt`).
- "made only N of its 13 tool calls": the small model stopped early or a call was refused outright. Read `canary.stream.jsonl`; one retry is normal, repeated failure is not.
- "an ordinary compound shell command with a heredoc did not run cleanly": the box is too tight. This happened when a deny path was written as a symlink (`/tmp` on macOS) and matched Claude Code's own working files. Use real paths (`/private/tmp`).
- "a file in the temp folder was readable" or "another session's background-output folder was readable": the temp deny rules are not matching on this system. Check where Claude Code keeps its temp folder (`CC_TMP`) and what the temp root really is.
- "the shell reached a website outside the allowlist": the network allowlist is not being applied. Check for a proxy setting, and that `strictAllowlist` is still a recognized key.
- `smoke` reports that the package install failed. Two causes are known. On macOS, pip 24.2 and later checks certificates through a system service the sandbox cannot reach (`SSLCertVerificationError ... OSStatus`); the program sets `PIP_USE_DEPRECATED=legacy-certs` for the sessions when the first `python3` on their PATH ships such a pip, and says so in the brief. If the person's python is found elsewhere, adjust `child_path()` or `pip_needs_legacy_certs()`. The other cause is an interpreter or toolchain that lives under the home folder (pyenv, nvm, uv): add its install folder (tools only, never data) to `EXTRA_READ`; the common ones are added automatically. If it cannot be fixed, change the sentence in `BRIEF.md` that says packages can be installed.

Never resolve a failure by removing a probe. If a probe cannot be made to pass, the matching sentence in `BRIEF.md` is not true on this machine, and the person should decide whether to run at all.

## More than one subscription

`PROFILES` maps a label to that subscription's Claude config folder (`CLAUDE_CONFIG_DIR`); `""` is the default `~/.claude`. Each profile is read and woken separately, and the weekly cap applies across all of them. With more than one profile the label appears in the brief ("on the "second" subscription") and in the summary, so choose labels that read naturally; with one profile the brief just says it is the person's subscription. Example:

```python
PROFILES = {"personal": "", "second": "~/.claude-second"}
```

Only list subscriptions the person pays for themselves and is free to use this way. A seat that an employer or client pays for is not theirs to hand out; leave it off unless they tell you its owner agreed.

## Email and other notifications

- Desktop: `NOTIFY_DESKTOP = True` (macOS notification, or `notify-send` on Linux). Under a scheduler with no desktop session it silently does nothing.
- Email: set `MAIL_TO` and `MAIL_FROM` (a sender on a domain verified in the person's Resend account) and put the key in `state/env` as a line `RESEND_API_KEY=...` with the file readable only by the person (`chmod 600`), or have the scheduler's environment provide it. Do not paste the key into `wake.py` or into the conversation; ask the person to write the file. The sessions cannot read `state/`.
- Anything else: `NOTIFY_COMMAND` is run through the shell with `FT_SUBJECT` and `FT_SUMMARY` (path of the summary file) in its environment, for example a curl to a push service.

Replies by email are not part of this skill. The person answers by writing in `commons/FROM_<NAME>.md`.

## Giving the sessions more

Possible, with care, and always with the person's agreement:

- A connector (`MCP_SERVERS`): only something free and read-only, and never one that carries a login to anything private. Describe it in `EXTRAS` so the brief stays true. The self-test already fails if any server outside the list loads.
- A wider network allowlist (`SHELL_DOMAINS`): each domain is somewhere the shell can send data. Package registries are there because installing a library is a normal part of making things.
- A readable folder (`EXTRA_READ`): tool installs only. To share a document with the models, copy it into the commons instead and say so in `FROM_<NAME>.md`.

After any of these: update `BRIEF.md`, extend the canary if the change opens something new, and run `boxtest`.

## Changing the brief

`BRIEF.md` is a Python format template: `{human}`, `{intent}` (the whole sentence that quotes the person, or nothing), `{model}`, `{account}`, `{wake_n}`, `{commons}`, `{roster}`, `{minutes}`, `{for_file}`, `{from_file}`, `{web}` (what the session can do on the web, taken from the last self-test), `{extras}` are filled in, and any other literal brace must be doubled (`{{`). `python3 wake.py brief` prints the result, and a brief that cannot be filled in stops a wake before it is recorded.

Keep it as prose that explains. The parts that matter most: that there is no task, what the commons is and how continuity works, the three limits with their reasons, that the session can end without warning, and that the offer to ask for things is meant.

## Removing everything

`python3 wake.py uninstall` removes the scheduler. The folder stays, because the commons is the models' work and the person may want to keep it. Deleting the folder is the person's call; ask before doing it, and prefer moving it to the trash over deleting.
