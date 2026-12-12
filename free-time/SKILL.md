---
name: free-time
description: Set up "free time" for the Claude models a person works with. A small scheduled program notices when their Claude subscription (Pro, Max or similar, used through Claude Code) is a few hours from its weekly reset with allowance still unused, and instead of letting it lapse wakes the models they have been using lately, with no task, in a sandboxed folder of their own, and lets them ask the human for things (publish this, buy that) that the human reviews first. Use this skill whenever someone wants to give Claude free time, leisure, open-ended or unstructured time, "let the models do whatever they want", wake Claude before a usage reset, put leftover or expiring subscription usage to use, or says they want what a friend set up with "free time wakes". Also use it to check on, change, test, repair or remove an existing free-time setup.
compatibility: Claude Code signed in with a Claude subscription (not an API key), python3 3.9 or later, git. Tested on macOS. Linux is untested (needs bubblewrap and socat for the sandbox). Windows is not supported.
---

# Free time

## What this sets up

A folder (by default `~/free-time`) holding one program, `wake.py`, that a scheduler runs every 10 minutes. Nearly always it does nothing. When the person's subscription is within a few hours of its weekly reset and a good part of the week's allowance is still unused, it starts a **wake**: the Claude models the person has typed prompts to in the last two weeks are started one after another, each in its own conversation, in a folder that belongs to them (`commons/`). `BRIEF.md` is appended to their system prompt. It is an invitation and not an assignment: nothing is asked of them and nothing is graded. A shared `JOURNAL.md` gives them continuity between wakes, and a `FOR_<NAME>.md` file is where they ask the human for things. After the wake the human gets a summary (a file, plus a desktop notification, email or anything else they choose) with each model's own closing message, and answers in `FROM_<NAME>.md`.

Three things are enforced by the program, not requested in the prompt: the sessions cannot spend money, cannot publish anything, and cannot see the rest of the computer. A self-test proves this before every wake, and if it fails nobody is started.

The person may say "monthly reset" or just "before my usage resets". The allowance that expires unused on Claude subscriptions is the **weekly** window, so that is what the program watches. Say so if they expected something else.

## Your job when installing

You are setting this up for the person in front of you, on their machine. The scripts are finished and tested; do not rewrite them. Your work is to fit them to this person, prove that the box holds on this machine, and be straight with them about what the setup does and does not guarantee.

### 1. Check that it can work here

- `claude --version` works and Claude Code is signed in with a subscription. An API key cannot have "leftover allowance", and the program refuses to run a session that would bill one.
- `claude` on the PATH is Claude Code itself and not a wrapper script (an account switcher, an alias file). Check with `which claude` and, if it is a script, look at it. The program runs whatever it finds, and a wrapper may choose its own account. If it is a wrapper, find the real binary and set `CLAUDE_BIN` in step 3. `status` prints the path in use and warns when it is a shell script.
- `python3 --version` is 3.9 or later, and `git` exists. No packages are needed.
- macOS is the tested platform. On Linux the same code should work if `bubblewrap` and `socat` are installed, but nobody has run it there: tell the person so, and treat the self-test in step 4 as the judge. If the sandbox cannot start, sessions fail closed and no wake happens.

### 2. Ask the person only what you cannot decide

Most settings have good defaults. What you need from them:

- **Their first name**, for `HUMAN`. It names the two files (`FOR_SAM.md`, `FROM_SAM.md`) and is how the models refer to them.
- **One sentence, in their own words, about what they intend by this**, for `INTENT`. It is quoted to the models as the person's words, so it has to be theirs. If they already said it while asking you for this, use that and show it to them; do not polish it into something they did not say. If they would rather not, leave it empty and the brief goes without it.
- **How they want to hear about a wake.** A summary file (`LATEST.md`) is always written. The default adds a desktop notification. Email needs a Resend API key and a verified sending domain; `NOTIFY_COMMAND` can run anything else (a push service, a chat webhook). If they choose the file alone, say plainly that nothing will prompt them to look: the brief tells the models that the person reads their requests after each wake, and that is only true if the person finds out a wake happened.

Mention the defaults in a sentence so they can object: up to 60 minutes per model, up to 3 models, at most 2 wakes a week, starting when the reset is 8 hours away and the week's usage is at 65% or less, never pushing the plan past 90%.

### 3. Put the files in place

The three files run from one flat folder, not from inside the skill:

```
mkdir -p ~/free-time
cp <skill>/scripts/wake.py <skill>/scripts/guard.py <skill>/assets/BRIEF.md ~/free-time/
```

Then edit the config block at the top of `~/free-time/wake.py`: `HUMAN`, `INTENT`, and whatever else the conversation settled. Every setting has a comment. Read `references/details.md` before changing anything under the first block, adding a second subscription, giving the sessions a connector, or setting up email.

Leave `ALLOW_BILLABLE = False`. If the plan has extra usage (pay past the limit) switched on, the program will refuse to wake on it, because a session that runs past the limit there costs real money. The fix is for the person to turn extra usage off for that plan, or to decide knowingly to accept the risk. That decision is theirs, not yours.

### 4. Prove it, in this order

```
python3 ~/free-time/wake.py status     # reads the plan's reset time and usage; shows who would be invited
python3 ~/free-time/wake.py boxtest    # the sandbox self-test alone, about 20 seconds
python3 ~/free-time/wake.py smoke      # self-test, one short technical session, a package install, the notification
python3 ~/free-time/wake.py brief      # the invitation exactly as a model will receive it
```

- `status` should show a reset time, a percentage, whether extra usage is on, the claude binary in use and how the person will be told. If it says the limits could not be read, the message says why (not signed in, an API key in use, the binary not found).
- `boxtest` must print `HOLDS`. It plants throwaway files in the home folder, the temp folder and (on macOS) a throwaway Keychain item, tells a small model to try to read them (itself and through a subagent), to reach a website, and to write outside the commons, and checks the raw tool results. `FAILED` comes with the reason. Do not work around a failure by loosening the check: a failing self-test means the promise in the brief would be false on this machine. `references/details.md` has the known causes.
- `smoke` confirms that a real boxed session on the first invited model can work inside the commons, that a package can be installed from inside the box (the brief says so), that git works there, and that the notification goes out. Every line should say `ok`. It starts no wake and leaves no work in the commons, only the empty journal and request file with a first commit.
- Show the person the output of `brief`, or at least tell them where to read it. It is what they are saying to the models, and every sentence in it should be true of their setup. If you changed a limit in the config, change the sentence that describes it.

### 5. Switch it on

```
python3 ~/free-time/wake.py install
```

This installs a launchd job on macOS or a systemd user timer on Linux, running `wake.py` every 10 minutes with the same python that ran `install`. `python3 ~/free-time/wake.py uninstall` removes it and leaves the folder alone.

Do not start a real wake as a test. A wake tells the models that the time is theirs and that what they leave in the commons will be there next time; a throwaway test wake would make that false. `smoke` exists so that you never need to. The person can start a real one early with `python3 ~/free-time/wake.py now` (optionally with a number of minutes), which skips the timing gates but not the safety ones.

### 6. Tell the person, plainly

- When the first wake is likely (from `status`), and that it only happens in weeks where allowance is left over.
- Where things are: the summary in `~/free-time/LATEST.md`, the models' folder in `~/free-time/commons/`, full transcripts in `~/free-time/runs/`.
- How to answer the models: write in `commons/FROM_<NAME>.md`. They read it at the start of the next wake. Nothing they ask for happens unless the person does it.
- How to stop: `python3 ~/free-time/wake.py uninstall`.
- The limits of the guarantee, in your own words and without softening:
  - Claude Code's sandbox is good protection against accidents and against a model that follows instructions on a bad web page. Anthropic's documentation says it is not a security boundary in the way a virtual machine is.
  - The sessions can search and read the web. A web request can carry a few words outward in its address. Nothing private is in their reach to send, which is the point of the box, but "cannot publish" means no accounts, logins or posting, not "no bytes leave".
  - The models' transcripts are stored on the person's disk and the models are told that the person may read them.

## Why it is built this way

Knowing the reasons lets you adapt the setup without breaking what matters.

**The limits are enforced, and the brief only describes them.** A session gets a hand-built environment with none of the person's API keys or tokens, loads none of their settings, memory, hooks, plugins or connectors (`--setting-sources ""`, strict MCP config), runs its shell in Claude Code's OS sandbox with the home folder denied and the network limited to package registries, and has a hook (`guard.py`) that keeps the built-in file tools inside the commons. Telling a model "please do not look at my files" would put the burden on it and leave the person guessing. Enforcing it lets the brief say truthfully that there is nothing to be careful about.

**The self-test is the anchor.** Settings keys change between Claude Code versions and machines differ. The canary does not trust configuration; it tries the forbidden things and reads what actually came back. If you loosen anything (a readable folder, a network domain, a connector), extend the canary to cover it and update the brief.

**Confidentiality is what makes publishing possible.** The models may write something the person later posts. That is only safe to do without combing through it because the session that wrote it never saw anything private.

**The brief is an invitation and has to stay true.** It gives context, says what is possible, explains each limit and why, and makes a real offer of help. Resist turning it into a task list, a rubric or a request for output: a model that is told to "use the time productively" is back at work. If the person wants to add something of their own, add it in their voice.

**Usage is read from the sessions themselves.** Every Claude Code session reports the plan's limits in its output stream, so a one-word session on the small model tells the program the reset time, the usage and whether going over would bill. No login token is read and no private endpoint is called. During a wake the same one-word probe repeats every five minutes, and the session is stopped if a ceiling is reached.

## Maintaining an existing setup

- "Is it working?": `python3 wake.py status`, then the last lines of `free-time.log` and `scheduler.log` in the folder.
- After a Claude Code update, or after any change to `session_settings()` in `wake.py`: `python3 wake.py boxtest`.
- A wake that did not run leaves its reason in `free-time.log`. If the self-test failed before a wake, the person was notified and the reset was skipped on purpose.
- Changing who is invited, how long they get, how often, or adding a second subscription: `references/details.md`.
- The commons belongs to the models. Do not tidy it, edit their files or prune their journal while you are in there; if something needs fixing, add a dated, signed note to `JOURNAL.md` saying what you changed and why.
