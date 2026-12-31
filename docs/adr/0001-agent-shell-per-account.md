# ADR-0001: Choose the agent's shell per account, through each tool's own setting

**Date**: 2026-12-31
**Status**: accepted
**Deciders**: Vito Sansevero

## Context

Coding agents mostly write Bash. When a tool runs their commands in zsh, differences in
word splitting, globbing and expansion make some commands fail, and each failure costs
a retry and part of an account's limit. People want to keep their own interactive shell
and still give agents a predictable one.

Cerberus starts a tool; the tool, not Cerberus, runs the agent's commands. Cerberus can
therefore only use what each tool lets an outside program set. What the tools do, as
measured on Linux on 2026-12-31 by asking each agent to print the program behind `$$`:

| Tool | Shell it uses | Can Cerberus change it? | Evidence |
|------|---------------|-------------------------|----------|
| Claude Code 2.1 | `$SHELL`, bash or zsh only | Yes: `CLAUDE_CODE_SHELL`. A path that is not bash or zsh is ignored | measured |
| Grok CLI 2.0 | `$SHELL` | Only by changing `SHELL` for the whole tool | measured |
| Codex | the login shell in the user database, not `$SHELL` | No | its source (`shell_detect.rs`); not measured |
| Pi 1.6 | bash, or `shellPath` in its settings file | Only by editing its settings | its documentation; not measured |
| agy, OpenCode | unknown | unknown | not measured |

## Decision

An account can name the shell its agent should use: `bash`, `zsh`, or nothing, which
leaves the choice to the tool. Cerberus applies it only through a setting the tool
itself supports, in the environment it already builds for each start. For Claude that is
`CLAUDE_CODE_SHELL`. Where a tool has no such setting, Cerberus changes nothing and
`cerberus doctor` says so.

The order of precedence is: `--shell` on one start, then the account, then the tool's
own choice. `doctor` reports the requested shell and how it is applied, and never
describes a shell as verified unless it was measured.

## Alternatives Considered

### Set `SHELL` for the tool
- **Pros**: one mechanism; works for Claude and Grok.
- **Cons**: Codex ignores it. Every program the agent starts inherits it too, such as an
  editor or `tmux` opening the "user's shell".
- **Why not**: it changes more than the agent's shell, and still does not cover Codex.

### A shim that Cerberus points tools at
- **Pros**: could add clean start-up flags, and record proof that it was used.
- **Cons**: one more process for every command, a file that must be kept safe, and it
  has to be named `bash` for Claude to accept it.
- **Why not**: too much machinery for the gain. It remains an option if proof of use is
  needed later.

### Edit each tool's own settings file
- **Pros**: works where a tool only has a file setting, as Pi does.
- **Cons**: changes files that belong to the tool, for a choice made per start.
- **Why not**: Cerberus does not change a tool's files without showing what changes and
  asking, and this would do so on every start.

### Six configuration levels and execution modes (clean, login, custom arguments)
- **Pros**: very flexible.
- **Cons**: the tool builds the shell command, so modes cannot be applied from outside.
  Custom arguments are a way to inject commands. Six levels are hard to explain.
- **Why not**: most of it could not be made true. Folder-level choice can be added when
  someone needs it.

## Consequences

### Positive
- A zsh user can give Claude agents bash without touching the login shell or any rc file.
- Sign-in, session history and resume are unaffected: only one environment variable is added.
- Existing installations behave as before until a shell is set.

### Negative
- It works for Claude only today. Codex follows the login shell whatever is set.
- With bash, Claude reads `~/.bashrc` instead of `~/.zshrc`, so aliases and functions
  defined only for zsh are missing for the agent. `PATH` is inherited and unaffected.
- Hooks or skills written for agents that run zsh no longer fit those sessions.
- Fish, `sh` and custom executables are not offered, because Claude refuses them.

### Risks
- A tool may change how it picks its shell. Mitigation: the adapter owns the mechanism,
  `doctor` says "applied, not verified", and the measurement is easy to repeat.
- A shell that is set but missing would silently fall back. Mitigation: Cerberus resolves
  the name to an executable before each start and refuses to start if it is gone.
