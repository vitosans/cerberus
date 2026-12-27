"""The review of a handoff: what is shown, asked and edited before a start."""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from cerberus.account_commands import CommandError
from cerberus.confirm import can_ask, confirm
from cerberus.handoff import (
    Draft,
    Found,
    Route,
    can_open,
    check_label,
    crosses,
    find_route,
    find_session,
    make_draft,
    with_text,
)
from cerberus.launch import Handoff
from cerberus.marks import Look, look_for, tool_mark
from cerberus.models import Account, Label
from cerberus.output import clean, one_line, safe_print, say
from cerberus.session_list import session_age, title_text
from cerberus.store import Store
from cerberus.terminal import Terminal, TerminalGone

_KEYS = "[v]iew  [e]dit  [g]o  [q]uit"
_WAIT = 60.0  # seconds at a time for a key
_NO_EDITOR = "No usable editor is set. To set one: export EDITOR=nano"
_TOO_LONG = "The brief is too long to start a tool with. Edit it to make it shorter."


def _show(text: str) -> None:
    safe_print(text, flush=True)


# What is shown


def _size(draft: Draft) -> str:
    return f"{len(draft.stored.text.encode()) / 1000:.1f} KB"


def _hidden(draft: Draft) -> str:
    if not draft.hidden:
        return "no secrets found"
    return f"{draft.hidden} secret{'' if draft.hidden == 1 else 's'} hidden"


def _account(account: Account, look: Look) -> str:
    mark = f"{tool_mark(account.tool, look.color)} " if look.marks else ""
    return f"{mark}{account.name} ({account.label})"


def _screen(route: Route, found: Found, draft: Draft, look: Look) -> str:
    source, destination = (
        _account(route.source, look),
        _account(route.destination, look),
    )
    age = session_age(found.session, time.time())
    brief = [draft.stored.kind, _size(draft), _hidden(draft)]
    if draft.shortened:
        brief.append("earlier turns left out")
    return "\n".join(
        (
            "",
            f"Handoff  {source}  →  {destination}",
            f'Session  "{title_text(found.session)}", {age} ago',
            f"Brief    {' · '.join(brief)}",
            _KEYS,
        )
    )


def _crossing(route: Route, draft: Draft, cwd: Path) -> list[str]:
    content = draft.stored.label
    names = f"{route.source.name} ▸ {route.destination.name}"
    folder = clean(one_line(cwd.name or cwd))
    lines = [
        f"{content} → {route.destination.label}: {names}",
        f"Brief: {_size(draft)}, folder `{folder}`, {_hidden(draft)}.",
        "Hand this off?",
    ]
    if content is Label.UNKNOWN:
        lines.insert(0, "Could not tell whether this session is work or personal.")
    return lines


# Keys


def _key(terminal: Terminal) -> str:
    """The first of v, e, g and q that is pressed. Escape is q.

    Ctrl-C raises KeyboardInterrupt. What was typed before is dropped.
    """
    try:
        with terminal.opened():
            while not terminal.ended:
                for key in terminal.keys(_WAIT):
                    if key == "ctrl-c":
                        raise KeyboardInterrupt
                    if key == "escape":
                        return "q"
                    if key in ("v", "e", "g", "q"):
                        return key
    except TerminalGone:
        pass
    return "q"


# The user's own programs


@contextmanager
def _interrupts_ignored() -> Iterator[None]:
    """Ctrl-C is for the program in front. A handler, unlike SIG_IGN, is not
    passed on to it."""
    before = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, before)


def _command(*names: str) -> list[str] | None:
    """The first of these variables that is set, if it names a program."""
    value = next(filter(str.strip, (os.environ.get(name, "") for name in names)), "")
    try:
        words = shlex.split(value)
    except ValueError:
        return None
    return words if words and shutil.which(words[0]) else None


def _runs(command: Sequence[str], **given: object) -> bool:
    try:
        with _interrupts_ignored():
            return subprocess.run(command, check=False, **given).returncode == 0
    except OSError:
        return False


def _view(draft: Draft) -> None:
    pager = _command("PAGER")
    if pager is None or not _runs(pager, input=draft.prompt.encode()):
        _show(draft.prompt)


def _edit(draft: Draft, store: Store) -> Draft:
    """The draft with what the user made of it, or as it was."""
    editor = _command("VISUAL", "EDITOR")
    if editor is None:
        say(_NO_EDITOR)
        return draft
    old = draft.stored.text
    try:
        with tempfile.TemporaryDirectory(prefix="cerberus-brief-") as folder:
            copy = Path(folder) / "brief.md"
            copy.write_text(old, encoding="utf-8")
            if not _runs([*editor, str(copy)]):
                say("The editor failed. The brief is as it was.")
                return draft
            text = copy.read_bytes().decode("utf-8", "replace")
    except OSError as error:
        say(f"The edited brief cannot be read, so it is as it was: {error}")
        return draft
    if not text.strip():
        say("The edited brief was empty, so it is as it was.")
        return draft
    if text == old:
        say("Nothing was changed.")
        return draft
    return with_text(draft, text, store)


# The review


def _reviewed(route: Route, found: Found, draft: Draft, store: Store) -> Draft | None:
    """The draft to send, or None to quit."""
    look = look_for(sys.stdout)
    terminal = Terminal(sys.stdin.fileno(), sys.stdout.fileno(), sys.stdout.encoding)
    while True:
        _show(_screen(route, found, draft, look))
        key = _key(terminal)
        if key == "q":
            return None
        if key == "v":
            _view(draft)
        elif key == "e":
            draft = _edit(draft, store)
        elif draft.fits:
            return draft
        else:
            say(_TOO_LONG)


def _wants_brief(route: Route, found: Found, store: Store, cwd: Path) -> bool:
    name = route.destination.name
    if not can_open(route.destination, found.session, store, cwd):
        return True
    return confirm(
        (
            f"{name} can open this session itself: cerberus sessions {name}",
            "Make a brief anyway?",
        ),
        cancel=True,
    )


def review_handoff(
    destination: str, source: str | None, session: str | None, store: Store, cwd: Path
) -> Handoff | None:
    """What to start the destination with, or None if the user does not want to.

    Nothing was sent or logged by then. Raises CommandError if it is refused.
    """
    if not can_ask():
        raise CommandError("A handoff needs a terminal, to review the brief at.")
    route = find_route(destination, source, store, cwd)
    found = find_session(route.source, session, store, cwd)
    if not _wants_brief(route, found, store, cwd):
        return None
    must_ask = crosses(route, found.content, store)
    draft = make_draft(route, found, store, cwd)
    draft = _reviewed(route, found, draft, store)
    if draft is None:
        return None
    check_label(route.source, found, store, cwd)
    if must_ask and not confirm(_crossing(route, draft, cwd), cancel=True):
        return None
    return Handoff(
        prompt=draft.prompt,
        brief_id=draft.stored.id,
        content=found.content,
        source=route.source,
        destination=route.destination,
        agreed=must_ask,
    )
