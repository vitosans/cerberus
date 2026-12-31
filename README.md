<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="branding/readme-dark.png">
    <img src="branding/readme-light.png" alt="Cerberus. Many agents. One guardian." width="720">
  </picture>
</p>

Cerberus is one command for your AI coding accounts: Claude Code, Codex and
Antigravity (`agy`). You label each account **work** or **personal**. Cerberus
opens the official tools on the account you choose, shows what each one has
used, and asks before a session crosses from work to personal or back.

It opens the tools as they are. It does not proxy them, share logins between
them, or switch accounts by itself.

> **Early software.** It is tested on Linux only. Read
> [Separating a shared Claude history](#separating-a-shared-claude-history)
> before you run `cerberus migrate`.

## What it does

- **One list of accounts.** `cerberus` opens a picker with every account, its
  label and how much of its limits is used.
- **Limits at a glance.** `cerberus usage` shows a bar for every limit that
  Claude, Codex and agy report.
- **A work/personal check.** Resuming a work session on a personal account, or
  the reverse, asks first. The answer defaults to no. A yes is remembered for
  that session on that account.
- **Sessions you can pick from.** `cerberus sessions` lists a folder's
  sessions and resumes the one you choose, with the same check.
- **Handing work off.** `cerberus handoff NAME` starts another account, or
  another tool, from a brief of where a session left off. You read the brief
  first.
- **Pins.** A folder can be pinned to an account, so a plain `cerberus
  continue` there always uses it.
- **A doctor.** `cerberus doctor` finds problems in the setup and prints the
  command that puts each one right. It changes nothing unless you pass `--fix`,
  and then it asks first.

## Install

You need Python 3.11 or later, and whichever of `claude`, `codex` and `agy`
you use. Cerberus has no other dependencies.

```sh
uv tool install git+https://github.com/vitosans/cerberus
```

or, with pipx:

```sh
pipx install git+https://github.com/vitosans/cerberus
```

### Tab completion

Cerberus prints its own completion script for bash and zsh. It completes the
commands, their options and your account names.

For zsh, in `~/.zshrc`, after `compinit`:

```sh
source <(cerberus completion zsh)
```

For bash, in `~/.bashrc`:

```sh
source <(cerberus completion bash)
```

To avoid starting Cerberus with every new shell, save the script instead: for
zsh as `_cerberus` in a folder of your `fpath`, for bash as a file your
`~/.bashrc` sources. Save it again after an update that adds commands.

What follows `--` goes to the tool, so there the shell offers files as usual.

## Set up your accounts

Each account is a tool, a label and the folder the tool keeps its login in.
Add every account before you first resume a session, as Cerberus can only
recognise work content once it knows your work accounts.

```sh
cerberus account add claude-personal --tool claude --label personal
cerberus account add claude-work --tool claude --label work --home ~/.claude-work
cerberus account add codex --tool codex --label personal
cerberus account add agy --tool agy --label personal
cerberus account list
```

Without `--home`, the tool's own default folder is used. If an account is not
signed in yet, the tool's own sign-in opens. The first personal account
becomes the default. A work account never becomes the default unless you say
so with `cerberus account default NAME`.

## Everyday use

```sh
cerberus                    # pick an account from a list
cerberus continue           # resume this folder's latest session, or start one
cerberus continue NAME      # the same, on the account you name
cerberus sessions           # choose any session in this folder
cerberus handoff NAME       # carry on with a session's work on another account
cerberus run NAME           # start a new session on an account
cerberus usage              # limits for every account
cerberus pin NAME           # always use this account in this folder
cerberus doctor             # check the setup
```

`cerberus usage` in a terminal:

```
✻  claude-personal  personal
  week (all models)   ━━━━━━━━────────────   40% used  resets Dec 26, 10pm
  session             ━━──────────────────   12% used  resets 3pm
>_ codex            personal
  week                ━━━━━━━━━━━━━━━━────   80% used  resets Jan 2 10:21
  5h                  ━━━━────────────────   20% used  resets 20:42
```

When the output is piped it prints plain lines, and `--json` gives JSON, so
both are safe to use in scripts.

An account that has used 90% or more of a limit is marked `nearly out`. If
another account with the same label has room, the mark gives the command to hand
off to it, with `--from` where that is needed. An account with the other label is
never suggested. Piped output has no such marks; the JSON has `nearly_out`.

### The shell an agent uses

Agents mostly write Bash, and their commands fail more often when a tool runs
them in zsh. An account can name the shell its agent runs commands in:

```sh
cerberus account shell claude-work bash      # bash or zsh
cerberus account shell claude-work           # show what is set
cerberus account shell claude-work default   # leave the choice to the tool again
```

This works for Claude accounts only. Each start gives Claude the full path of
the shell in `CLAUDE_CODE_SHELL`, a setting of Claude's own. If the shell is no
longer on your `PATH`, Cerberus refuses to start and says how to clear the
setting. Codex follows your login shell and nothing can change that, and agy has
no setting that Cerberus knows, so a shell is refused for those accounts.

With bash, Claude reads `~/.bashrc` and not `~/.zshrc`, so aliases and functions
that you defined only for zsh are missing for the agent. Your login shell, your
`SHELL` and your rc files are never changed. While an account has no shell set,
Cerberus adds nothing, and a `CLAUDE_CODE_SHELL` that you set yourself stays as
it is.

## Handing work off

When an account runs out, or another tool suits the next step better, you can
carry the work over:

```sh
cerberus handoff codex                        # the newest session here, to codex
cerberus handoff agy --from claude-personal   # say whose session it is
cerberus handoff codex --session 1a2b3c4d     # a session by the start of its ID
```

Or press `h` on a session in `cerberus sessions` and choose the account. The
accounts with the label of the session come first there, and no other one is
selected for you.

A handoff needs a terminal. Both accounts must have a label, and the one you leave
must be signed in with the login that Cerberus recorded. Without `--from`, the
session is one of the account that is pinned or the default here. If the other
account has that very session too, Cerberus first prints the command that shows it
there, `cerberus sessions NAME`, and asks if it should make a brief anyway.

Cerberus writes a brief of the session and of the state of the repository, and
shows you what it is about to do:

```
Handoff  ✻ claude-personal (personal)  →  >_ codex (personal)
Session  "Fix the parser", 3h ago
Brief    written by claude-personal · 4.2 KB · 1 secret or address hidden
[v]iew  [e]dit  [b]asic  [g]o  [q]uit
```

`v` shows exactly what will be sent, and `e` opens it in your editor. Nothing
goes to the other account before you press `g`. Cerberus then asks if the session
is work and the account personal, or the reverse, if it cannot tell what the
session is, and if the folder is pinned to an account with another label. The
answer defaults to no. The new session keeps the label of the one it came from.

There are two kinds of brief:

- **Basic.** Cerberus puts it together itself from the session and from git. No
  model is involved.
- **Written.** The account you are leaving writes it with its own model, which
  uses a little of its limits. The model is sent the basic brief, with the secrets
  that were found taken out and with more of the conversation in it. That happens as
  soon as the handoff starts, before you see the review. It happens only if the
  account has 10% or more of its limits left, as far as that is known, if the
  session has the same label as the account, and if the folder is not pinned to an
  account with another label. Codex is not asked to write one for now. A section
  that the model left out says `(not given)`, and the review names it.

The basic brief is always made. It is used when there is no written one, `b`
switches between the two, and `--basic` leaves the model out.

What to know before you use it:

- **Read the brief.** Secrets are found by pattern, so one can be missed.
- **Others on the machine can see it.** The brief is passed as the tool's first
  prompt, so it is in the process list, where other users of the machine can
  read it while the tool runs.
- **agy can only receive.** Its sessions cannot be read for a brief yet.
- **Open pull requests are not in the brief.** Cerberus would have to ask the
  network for them. It lists the branch, the changed files and the last commits.
- **Some repositories are not described**: those whose `.git` leads to files or
  objects elsewhere, such as a clone made with `--shared`. Worktrees and submodules
  are fine.
- **Briefs are kept for 30 days** in `~/.local/state/cerberus`, readable only by
  you, with a record of each one. That is so even if you quit at the review. Older
  ones are deleted on the next handoff, or by `cerberus doctor --fix`. Of the
  record, only the brief's ID and label stay.
- **Arguments after `--` go to the tool unchecked.** `cerberus handoff codex --
  resume --last`, for example, puts the brief into an old session, which keeps the
  label it had.

The sections of the brief follow [hatswap](https://github.com/orvi2014/hatswap)
(MIT).

## How work and personal are told apart

Cerberus works out the label of a session's content each time, from what the
tools themselves record:

- which login a session was made or continued with
- which account's prompt history names it
- which session it was started from, through every generation

Any sign of work makes a session **work**. It is **personal** only if
everything says personal. Anything else is **unknown**, and Cerberus asks
about it instead of guessing.

A label belongs to a login, not to a folder. If another login signs in to an
account's folder, sessions from before keep the label they had.

Questions are asked at the terminal, default to no, and are refused where
there is no terminal to ask at. Every crossing you agree to is written to a
log in `~/.local/state/cerberus`.

### What the check does not cover

- **Arguments after `--`** go straight to the tool. `cerberus run NAME --
  --resume ID` skips the check. Use `cerberus sessions` to pick a session.
- **Starting the tools yourself.** Running `claude` or `codex` directly does
  not go through Cerberus.
- **A new session.** Starting a fresh session in a folder does not ask,
  unless the folder is pinned to an account with the other label. The agent
  can still read the files in that folder.
- **agy** does not say who is signed in, so its label is the one you give its
  folder. Only one agy account is supported.

## Separating a shared Claude history

If you run two Claude accounts with `CLAUDE_CONFIG_DIR` and linked the second
one's `projects` and `plugins` folders to the first, both accounts share one
history. `cerberus migrate claude` gives the work account its own.

It changes files that belong to Claude, so:

- Back up `~/.claude` first.
- Close every Claude session. It refuses to run while one is open.
- Read the plan it prints. It names every change, and asks about each part
  separately. The answer defaults to no.

It copies the work sessions and leaves the originals where they are.
`cerberus migrate claude --undo` shares the folders again, as long as the
work account has no new sessions. `cerberus migrate claude --archive` is a
separate step that moves the copied originals out of the personal history.

## What it reads and writes

- It reads the session and settings files of the tools, and asks the tools
  themselves who is signed in and what is left.
- It never opens the files that hold a login, and it never prints an email
  address or a full account ID.
- It writes its own records to `~/.config/cerberus` and
  `~/.local/state/cerberus`, readable only by you.
- It changes a tool's files only in `cerberus migrate` and `cerberus doctor
  --fix`, after showing what will change and asking.
- It sends nothing anywhere itself. The only network traffic is what the tools
  do when asked for their limits, or to write a brief for a handoff.

## Known limits

- Tested on Linux. The macOS paths are written but untried.
- opencode and Grok are not supported yet.
- Checking Codex's login and limits starts its app server for a moment, which
  takes a second or two.

## Development

```sh
git clone https://github.com/vitosans/cerberus
cd cerberus
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests use temporary home folders and stand-in tools. They never start the
real ones.

## License

[MIT](LICENSE)
