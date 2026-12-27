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
- It sends nothing anywhere. The only network traffic is what the tools do
  themselves when asked for their limits.

## Known limits

- Tested on Linux. The macOS paths are written but untried.
- Moving a session from one tool to another, with a brief of where you left
  off, is not built yet.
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
