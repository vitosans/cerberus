"""Completion scripts for bash and zsh, written from the commands themselves.

A script holds a table of every command: its sub-commands, its options and what
goes in each place. Account names are not in it: the script asks for them with
`cerberus completion accounts`, which reads Cerberus's own records only.
"""

import argparse
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from cerberus.store import Store, StoreError, valid_name

# What an argument takes, set on it as `completes` where it is added.
ACCOUNT = "account"
FOLDER = "dir"
SHELLS = ("bash", "zsh")
NAMES = "accounts"


# All a script may hold outside quotes that end with it: bash expands the words
# it is given to choose from once more.
_WORD = re.compile(r"-{0,2}[A-Za-z0-9][A-Za-z0-9_-]*")


def _plain(word: object) -> str:
    if not isinstance(word, str) or not _WORD.fullmatch(word):
        raise ValueError(f"{word!r} cannot be completed safely")
    return word


def choices(values: Iterable[str]) -> str:
    return "choices:" + ",".join(_plain(value) for value in values)


@dataclass(frozen=True)
class _Command:
    path: str  # its words after "cerberus", one space between
    subs: tuple[tuple[str, str], ...]  # name, help
    flags: tuple[tuple[str, str], ...]  # option, help
    valued: tuple[tuple[str, str], ...]  # option, what its value is
    places: tuple[str, ...]  # what each argument without an option is


def _kind(action: argparse.Action) -> str:
    marked = getattr(action, "completes", None)
    if marked is not None:
        return marked
    return choices(action.choices) if action.choices else ""


def _places(arguments: list[argparse.Action]) -> tuple[str, ...]:
    """One that may be left out also offers what the next one takes."""
    places = []
    for index, action in enumerate(arguments):
        kinds = [_kind(action)]
        if action.nargs == "?" and index + 1 < len(arguments):
            kinds.append(_kind(arguments[index + 1]))
        places.append("+".join(kind for kind in kinds if kind))
    return tuple(places)


def _commands(parser: argparse.ArgumentParser, path: str = "") -> Iterator[_Command]:
    subs, flags, valued, arguments, children = [], [], [], [], {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            children = action.choices
            subs = [
                (_plain(shown.dest), shown.help or "")
                for shown in action._choices_actions
            ]
            for name in children:
                _plain(name)
        elif action.option_strings:
            about = "" if action.help in (None, argparse.SUPPRESS) else action.help
            flags += [(_plain(option), about) for option in action.option_strings]
            if action.nargs != 0:
                valued += [(option, _kind(action)) for option in action.option_strings]
        else:
            arguments.append(action)
    yield _Command(path, tuple(subs), tuple(flags), tuple(valued), _places(arguments))
    for name, child in children.items():
        yield from _commands(child, f"{path} {name}".strip())


def _quoted(text: str) -> str:
    """One shell word in single quotes, in which nothing is expanded."""
    return "'" + text.replace("'", "'\\''") + "'"


def _described(pairs: tuple[tuple[str, str], ...]) -> str:
    """For zsh, which shows the help after the colon."""
    return " ".join(
        _quoted(f"{name}:{about.replace(':', ' ')}" if about else name)
        for name, about in pairs
    )


def _table(parser: argparse.ArgumentParser, describe: bool) -> str:
    lines = ["_cerberus_at() {", '  case "$1" in']
    for command in _commands(parser):
        if describe:
            subs, flags = _described(command.subs), _described(command.flags)
        else:
            subs = " ".join(_quoted(name) for name, _ in command.subs)
            flags = " ".join(_quoted(name) for name, _ in command.flags)
        valued = " ".join(_quoted(f"{name}={kind}") for name, kind in command.valued)
        places = " ".join(_quoted(place) for place in command.places)
        lines += [
            f"    {_quoted(command.path)})",
            f"      subs=({subs})",
            f"      flags=({flags})",
            f"      valued=({valued})",
            f"      places=({places}) ;;",
        ]
    lines += ["    *) subs=() flags=() valued=() places=() ;;", "  esac", "}"]
    return "\n".join(lines)


_BASH = """\
# bash completion for cerberus. To use it, put this in ~/.bashrc:
#   source <(cerberus completion bash)

%s

_cerberus_offer() {
  local part words=""
  for part in ${1//+/ }; do
    case "$part" in
      account) words+=" $(cerberus completion accounts 2>/dev/null)" ;;
      choices:*) part=${part#choices:}; words+=" ${part//,/ }" ;;
      dir)
        compopt -o filenames 2>/dev/null
        while IFS= read -r part; do
          COMPREPLY+=("$part")
        done < <(compgen -d -- "$cur")
        return ;;
    esac
  done
  COMPREPLY=($(compgen -W "$words" -- "$cur"))
}

_cerberus() {
  local cur=${COMP_WORDS[COMP_CWORD]} at="" word item kind="" i
  local given=0 value=0 found
  local -a subs flags valued places
  COMPREPLY=()
  _cerberus_at ""
  for ((i = 1; i < COMP_CWORD; i++)); do
    word=${COMP_WORDS[i]}
    if [[ $word == -- ]]; then
      # What follows goes to the tool: offer files, as for any command.
      compopt -o default 2>/dev/null
      return
    fi
    if [[ $word == : || $word == = ]]; then
      # bash cuts a word at these: this one and the next belong to the last.
      ((i++))
      if ((i >= COMP_CWORD)); then value=1; fi
      continue
    fi
    if [[ $word == -* ]]; then
      for item in ${valued[@]+"${valued[@]}"}; do
        if [[ ${item%%%%=*} == "$word" ]]; then
          ((i++))
          if [[ ${COMP_WORDS[i]-} == = ]]; then
            # --option=value, which bash cuts in three.
            if ((i == COMP_CWORD)); then cur=""; else ((i++)); fi
          fi
          if ((i == COMP_CWORD)); then value=1; kind=${item#*=}; fi
          break
        fi
      done
      continue
    fi
    found=0
    for item in ${subs[@]+"${subs[@]}"}; do
      [[ $item == "$word" ]] && found=1
    done
    if ((found)); then
      at="${at:+$at }$word"
      _cerberus_at "$at"
      given=0
    else
      ((given++))
    fi
  done
  if ((value)); then
    _cerberus_offer "$kind"
  elif [[ $cur == -* ]]; then
    COMPREPLY=($(compgen -W "${flags[*]}" -- "$cur"))
  elif ((${#subs[@]})); then
    COMPREPLY=($(compgen -W "${subs[*]}" -- "$cur"))
  else
    _cerberus_offer "${places[given]-}"
  fi
}

complete -F _cerberus cerberus
"""

_ZSH = """\
#compdef cerberus
# zsh completion for cerberus. To use it, either put this in ~/.zshrc, after
# compinit:
#   source <(cerberus completion zsh)
# or save it as _cerberus in a folder of your fpath.

%s

_cerberus_offer() {
  local part
  local -a names
  for part in ${(s:+:)1}; do
    case $part in
      account) names+=(${(f)"$(cerberus completion accounts 2>/dev/null)"}) ;;
      choices:*) names+=(${(s:,:)${part#choices:}}) ;;
      dir) _files -/; return ;;
    esac
  done
  (( $#names )) && compadd -a names
}

_cerberus() {
  local at="" word item kind=""
  local -i i given=0 value=0 found
  local -a subs flags valued places
  _cerberus_at ""
  for ((i = 2; i < CURRENT; i++)); do
    word=$words[i]
    if [[ $word == -- ]]; then
      # What follows goes to the tool: offer files, as for any command.
      _default
      return
    fi
    if [[ $word == -* ]]; then
      for item in $valued; do
        if [[ ${item%%%%=*} == $word ]]; then
          ((i++))
          if ((i == CURRENT)); then value=1; kind=${item#*=}; fi
          break
        fi
      done
      continue
    fi
    found=0
    for item in $subs; do
      [[ ${item%%%%:*} == $word ]] && found=1
    done
    if ((found)); then
      at="${at:+$at }$word"
      _cerberus_at "$at"
      given=0
    else
      ((given++))
    fi
  done
  if ((!value)) && [[ $PREFIX == -*=* ]]; then
    # --option=value, in one word.
    for item in $valued; do
      if [[ ${item%%%%=*} == ${PREFIX%%%%=*} ]]; then
        compset -P '*='
        _cerberus_offer "${item#*=}"
        return
      fi
    done
    return 1
  fi
  if ((value)); then
    _cerberus_offer "$kind"
  elif [[ $PREFIX == -* ]]; then
    _describe -t options option flags
  elif (( $#subs )); then
    _describe -t commands command subs
  else
    _cerberus_offer "$places[given+1]"
  fi
}

if [[ $funcstack[1] == _cerberus ]]; then
  _cerberus "$@"
else
  compdef _cerberus cerberus
fi
"""


def script(shell: str, parser: argparse.ArgumentParser) -> str:
    if shell == "bash":
        return _BASH % _table(parser, describe=False)
    if shell == "zsh":
        return _ZSH % _table(parser, describe=True)
    raise ValueError(f"no completion for {shell}")


def account_names(store: Store) -> list[str]:
    """The names the scripts offer. Nothing if the records cannot be read: a
    key press is no place for an error."""
    try:
        return sorted(name for name in store.accounts() if valid_name(name))
    except (StoreError, OSError):
        return []
