"""The review of a handoff: what is shown, asked and edited before a start."""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from cerberus.account_commands import CommandError
from cerberus.brief_store import LinesChanged, NotSafe, edit_copy, is_blank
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
    is_content_current,
    is_source_current,
    make_drafts,
    with_text,
)
from cerberus.launch import Handoff
from cerberus.marks import Look, look_for, tool_mark
from cerberus.models import Account, Label
from cerberus.output import clean, one_line, safe_print, say
from cerberus.picker_command import can_draw
from cerberus.session_list import session_age, title_text
from cerberus.store import Store, StoreError
from cerberus.terminal import Terminal, TerminalGone

_KEYS = "[v]iew  [e]dit  {}[g]o  [q]uit"
# What b does, by the kind of brief that is shown, if there is another.
_OTHER = {"written": "[b]asic  ", "basic": "[b]ack to written  "}
_ASK_FOR_KEY = "A key, then Enter: "  # where keys cannot be read one by one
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
    what = "secret or address" if draft.hidden == 1 else "secrets or addresses"
    return f"{draft.hidden} {what} hidden"


def _account(account: Account, look: Look) -> str:
    mark = f"{tool_mark(account.tool, look.color)} " if look.marks else ""
    return f"{mark}{account.name} ({account.label})"


def _screen(
    route: Route, found: Found, draft: Draft, look: Look, has_other: bool
) -> str:
    source, destination = (
        _account(route.source, look),
        _account(route.destination, look),
    )
    age = session_age(found.session, time.time())
    brief = [draft.origin, _size(draft), _hidden(draft)]
    if draft.turns_left_out:
        brief.append("earlier turns left out")
    elif draft.shortened:
        brief.append("shortened")
    return "\n".join(
        (
            "",
            f"Handoff  {source}  →  {destination}",
            f'Session  "{title_text(found.session)}", {age} ago',
            f"Brief    {clean(one_line(' · '.join(brief)))}",
            _KEYS.format(_OTHER[draft.stored.kind] if has_other else ""),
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


def _key(terminal: Terminal, screen: str, usable: str) -> str:
    """Show the screen, and give the first of the usable keys that is pressed.
    Escape is q.

    Ctrl-C raises KeyboardInterrupt. What was typed before it is shown is dropped.
    """
    if not can_draw():
        return _key_on_a_line(terminal, screen, usable)
    try:
        with terminal.opened():
            _show(screen)  # not before, or a key could be dropped that answers it
            while not terminal.ended:
                for key in terminal.keys(_WAIT):
                    if key == "ctrl-c":
                        raise KeyboardInterrupt
                    if key == "escape":
                        return "q"
                    if key in tuple(usable):
                        return key
    except TerminalGone:
        pass
    return "q"


def _key_on_a_line(terminal: Terminal, screen: str, usable: str) -> str:
    """The same for a terminal that takes no codes, such as TERM=dumb. The end of
    the input is q."""
    _show(screen)
    while True:
        terminal.discard_input()
        print(_ASK_FOR_KEY, end="", flush=True)
        try:
            line = sys.stdin.readline()
        except (OSError, UnicodeDecodeError):
            line = ""
        if not line:
            _show("")
            return "q"
        key = line.strip().lower()
        if key in tuple(usable):
            return key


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
    """What the first of these variables that names a program says to run."""
    for name in names:
        try:
            words = shlex.split(os.environ.get(name, ""))
        except ValueError:
            continue
        if words and shutil.which(words[0]):
            return words
    return None


@contextmanager
def _modes_kept() -> Iterator[None]:
    """A program that is killed leaves the terminal as it had set it."""
    try:
        modes = termios.tcgetattr(sys.stdin)
    except (OSError, ValueError, termios.error):  # no terminal
        yield
        return
    try:
        yield
    finally:
        with suppress(OSError, ValueError, termios.error):  # it is gone
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, modes)


def _runs(command: Sequence[str], **given: object) -> bool:
    try:
        with _interrupts_ignored(), _modes_kept():
            return subprocess.run(command, check=False, **given).returncode == 0
    except OSError:
        return False


def _view(draft: Draft) -> None:
    pager = _command("PAGER")
    if pager is None or not _runs(pager, input=draft.prompt.encode()):
        _show(draft.prompt)


def _edited_text(editor: Sequence[str], copy: Path, old: str) -> str | None:
    """What the user made of the copy, or None after saying why it is not used.

    Raises CommandError if its headings would change, and keeps the copy then.
    """
    if not _runs([*editor, str(copy)]):
        say("The editor failed. The brief is as it was.")
        return None
    try:
        text = copy.read_bytes().decode("utf-8", "replace")
    except OSError as error:
        say(f"The edited brief cannot be read, so it is as it was: {error}")
        return None
    try:
        if is_blank(text):
            say("The edited brief was empty, so it is as it was.")
            return None
    except LinesChanged as error:
        raise CommandError(
            "Refused: hiding what is secret in the edited brief would change its "
            f"headings. What you wrote is kept in {copy}"
        ) from error
    except NotSafe:
        say("The edited brief could not be made safe, so it is as it was.")
        return None
    if text == old:
        say("Nothing was changed.")
        return None
    return text


def _edit(draft: Draft, store: Store) -> Draft:
    """The draft with what the user made of it, or as it was.

    Raises CommandError if the edit cannot be stored. Then its copy is kept.
    """
    editor = _command("VISUAL", "EDITOR")
    if editor is None:
        say(_NO_EDITOR)
        return draft
    try:
        copy = edit_copy(store, draft.stored)
    except StoreError as error:
        say(f"The brief cannot be edited, so it is as it was: {error}")
        return draft
    text = _edited_text(editor, copy, draft.stored.text)
    try:
        edited = draft if text is None else with_text(draft, text, store)
    except StoreError as error:
        raise CommandError(f"{error}. What you wrote is kept in {copy}") from error
    shutil.rmtree(copy.parent, ignore_errors=True)
    return edited


# The review


def _reviewed(
    route: Route, found: Found, drafts: Sequence[Draft], store: Store
) -> Draft | None:
    """The draft to send, or None to quit. The first is shown first."""
    draft, *others = drafts
    look = look_for(sys.stdout)
    terminal = Terminal(sys.stdin.fileno(), sys.stdout.fileno(), sys.stdout.encoding)
    while True:
        screen = _screen(route, found, draft, look, bool(others))
        key = _key(terminal, screen, "vebgq" if others else "vegq")
        if key == "q":
            return None
        if key == "v":
            _view(draft)
        elif key == "e":
            draft = _edit(draft, store)
        elif key == "b":
            others.append(draft)
            draft = others.pop(0)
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
    destination: str,
    source: str | None,
    session: str | None,
    store: Store,
    cwd: Path,
    *,
    only_basic: bool = False,
) -> Handoff | None:
    """What to start the destination with, or None if the user does not want to.

    Nothing was sent to it or logged by then. Unless only_basic, the source can
    have been asked to write the brief. Raises CommandError if it is refused.
    """
    if not can_ask():
        raise CommandError("A handoff needs a terminal, to review the brief at.")
    route = find_route(destination, source, store, cwd)
    found = find_session(route.source, session, store, cwd)
    if not _wants_brief(route, found, store, cwd):
        return None
    must_ask = crosses(route, found.content, store)
    drafts = make_drafts(route, found, store, cwd, only_basic=only_basic)
    draft = _reviewed(route, found, drafts, store)
    if draft is None:
        return None
    check_label(route.source, found, store, cwd)
    if must_ask:
        if not confirm(_crossing(route, draft, cwd), cancel=True):
            return None
        # The yes covers the label that it was asked about, and no other.
        check_label(route.source, found, store, cwd)
    return Handoff(
        prompt=draft.prompt,
        brief_id=draft.stored.id,
        content=found.content,
        source=route.source,
        destination=route.destination,
        is_source_current=lambda: is_source_current(route, store),
        is_content_current=lambda: is_content_current(route, found, store, cwd),
        agreed=must_ask,
    )
