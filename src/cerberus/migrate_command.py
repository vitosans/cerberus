"""The `cerberus migrate claude` command: what it shows and what it asks."""

import argparse
import shutil
import signal
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from cerberus import migrate
from cerberus.account_commands import CommandError
from cerberus.confirm import can_ask, confirm
from cerberus.migrate import Manifest, MigrationError, Plan, make_plan
from cerberus.migrate_archive import archive_folder, waiting
from cerberus.migrate_checks import refuse_while_claude_runs
from cerberus.migrate_plan import companion, file_count, find_accounts, tree_size
from cerberus.models import Account, Session
from cerberus.output import one_line, say, warn
from cerberus.sessions import SessionIndex
from cerberus.store import Store, StoreError

_INTERRUPTED = 130
_REDRAW_SECONDS = 0.1
_COMMAND = "cerberus migrate claude"


def _size(count: float) -> str:
    for unit in ("bytes", "KB", "MB"):
        if count < 1000:
            return f"{count:.0f} {unit}"
        count /= 1000
    return f"{count:.1f} GB"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


class _Progress:
    """One line that counts files. Ctrl-C stops before the next file.

    Where nothing is counted, such as among the renames, Ctrl-C waits.
    """

    def __init__(self) -> None:
        self._stage, self._files, self._drawn = "", 0, 0.0
        self._stop = False

    def __enter__(self) -> Callable[[str], None]:
        self._before = signal.signal(signal.SIGINT, self._interrupt)
        return self._tick

    def __exit__(self, *error: object) -> None:
        signal.signal(signal.SIGINT, self._before)
        if self._drawn:
            print("\r\x1b[K", end="", flush=True)

    def _interrupt(self, *signal_and_frame: object) -> None:
        self._stop = True

    def _tick(self, stage: str) -> None:
        if self._stop:
            raise KeyboardInterrupt
        self._files = self._files + 1 if stage == self._stage else 1
        self._stage = stage
        now = time.monotonic()
        if sys.stdout.isatty() and now - self._drawn >= _REDRAW_SECONDS:
            self._drawn = now
            text = f"{stage}: {_count(self._files, 'file')}"
            print(f"\r\x1b[K{text}", end="", flush=True)


def _when(updated: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(updated))


def _session_size(plan: Plan, session: Session) -> int:
    return sum(tree_size(plan.trees[p]) for p in (session.path, companion(session)))


def _describe(plan: Plan, session: Session) -> str:
    """One line: when, how big, where and what."""
    size = _size(_session_size(plan, session))
    folder = one_line(session.cwd or session.path.parent.name)
    return f"{_when(session.updated)}  {size:>9}  {folder}  {one_line(session.title)}"


def _print_sessions(plan: Plan, heading: str, sessions: Sequence[Session]) -> None:
    size = _size(sum(_session_size(plan, session) for session in sessions))
    print(f"\n{heading}: {_count(len(sessions), 'session')}, {size}")
    for session in sessions:
        print(f"  {_describe(plan, session)}")


def _memory_line(plan: Plan, memory: Path) -> str:
    return f"{one_line(memory)} ({_count(file_count(plan.trees[memory]), 'file')})"


def _print_plan(plan: Plan, personal: Account, work: Account) -> None:
    print("Plan: give the work Claude account its own history and plugins.")
    print("Copies are made. The originals stay where they are.")
    print(f"  from {personal.name}: {one_line(personal.home)}")
    print(f"  to {work.name}: {one_line(work.home)}")
    _print_sessions(plan, "Work, copied", plan.copy)
    _print_sessions(plan, "Mixed evidence, asked one by one", plan.ask)
    _print_sessions(plan, "Unknown, left on personal unless you choose", plan.unknown)
    print(f"\nProject memory, asked if a session there is copied: {len(plan.memory)}")
    for memory in plan.memory:
        print(f"  {_memory_line(plan, memory)}")
    plugins = plan.trees[personal.home / "plugins"]
    files = _count(file_count(plugins), "file")
    print(f"\nPlugins, copied: {files}, {_size(tree_size(plugins))}")
    free = _size(shutil.disk_usage(work.home).free)
    print(f"Space needed: {_size(plan.bytes_needed)} or more. Space free: {free}.")
    for note in plan.notes:
        print(f"Note: {one_line(note)}")
    for problem in plan.problems:
        print(f"Problem: {one_line(problem)}")
    if plan.problems:
        print("These problems must be solved before anything is copied.")
    print(flush=True)


def _ask(*lines: str, default: bool = False) -> bool:
    return confirm(lines, default=default, cancel=True)


def _choose(plan: Plan, work: Account) -> tuple[list[Session], list[Path]]:
    """The mixed and unknown sessions and the memory folders to copy too."""
    chosen = [
        session
        for session in plan.ask
        if _ask(
            f"Mixed work and other evidence: {_describe(plan, session)}",
            f"Copy this session to {work.name}?",
        )
    ]
    count = len(plan.unknown)
    if count and not _ask(
        f"Nothing says whether {_count(count, 'session')} listed as unknown are work.",
        f"Leave all {count} on personal?",
        default=True,
    ):
        chosen += [
            session
            for session in plan.unknown
            if _ask(
                f"Unknown: {_describe(plan, session)}",
                f"Copy this session to {work.name}?",
            )
        ]
    projects = {session.path.parent for session in (*plan.copy, *chosen)}
    memory = [
        folder
        for folder in plan.memory
        if folder.parent in projects
        and _ask(
            f"Project memory: {_memory_line(plan, folder)}",
            f"Copy it to {work.name}? It is not sorted into work and personal.",
        )
    ]
    return chosen, memory


def _log_crossings(
    store: Store, index: SessionIndex, chosen: list[Session], accounts: tuple
) -> None:
    """Before the copy, so that no crossing can happen without its record."""
    personal, work = accounts
    for session in chosen:
        store.log_crossing(
            source=index.label(session, personal).value,
            destination=work.label.value,
            account=work.name,
            tool=work.tool.value,
            session=session.id,
        )
        store.add_consent(session.id, work)


def _say_done(manifest: Manifest) -> None:
    say(
        f"Done. Work now has its own history and plugins in {manifest.work}, with "
        f"{_count(len(manifest.sessions), 'session')} copied."
    )
    say(
        "The originals are still there and can be resumed with plain claude on the "
        f"personal account, until you archive them: {_COMMAND} --archive"
    )
    say(f"To go back, before new work is done there: {_COMMAND} --undo")
    say(
        "Claude still deletes sessions after 30 days in both places, unless "
        "cleanupPeriodDays in that account's settings.json says otherwise."
    )


def _finish(store: Store) -> int:
    say("A separation was interrupted while the copies were put in place.")
    if not _ask("Finish it now, with what was chosen then?"):
        say(_state(store.state_folder))
        return 0
    with _Progress() as tick:
        manifest = migrate.finish(store.state_folder, tick)
    _say_done(manifest)
    return 0


def _earlier(store: Store) -> int | None:
    """Deal with an earlier run. None if there is none, so a new one can start."""
    manifest = migrate.load(store.state_folder)
    if manifest is None:
        return None
    if manifest.undo:
        raise MigrationError("an undo was interrupted")
    if manifest.state != "staged":
        say(f"Already separated: work has its own history in {manifest.work}.")
        return 0
    if not migrate.started(manifest):
        return None
    if not can_ask():
        raise MigrationError("a separation was interrupted")
    return _finish(store)


def _separate(store: Store) -> int:
    code = _earlier(store)
    if code is not None:
        return code
    personal, work = accounts = find_accounts(store)
    if can_ask():
        refuse_while_claude_runs(*accounts)
    index = SessionIndex(store)
    plan = make_plan(index, *accounts)
    _print_plan(plan, *accounts)
    if not can_ask():
        say("Only the plan was made: going on needs a terminal.")
        _warn_if_running(accounts)
        return 0
    if plan.problems:
        raise MigrationError("the plan has problems, listed above")
    if not _ask("Go ahead? What is not plainly work is asked about next."):
        say("Nothing was changed.")
        return 0
    chosen, memory = _choose(plan, work)
    _log_crossings(store, index, chosen, accounts)
    with _Progress() as tick:
        manifest = migrate.apply(
            plan, chosen, memory, personal, work, store.state_folder, tick
        )
    _say_done(manifest)
    return 0


def _warn_if_running(accounts: tuple[Account, Account]) -> None:
    try:
        refuse_while_claude_runs(*accounts)
    except MigrationError as error:
        warn(str(error))


def _undo(store: Store) -> int:
    if migrate.load(store.state_folder) is None:
        raise MigrationError("nothing to undo: the accounts were not separated")
    if not _ask(
        "Share the personal history and plugins with work again?",
        "The work copies are moved aside, not deleted.",
    ):
        return 0 if can_ask() else 1
    with _Progress() as tick:
        folders = migrate.undo(store.state_folder, tick)
    say("Undone. Both accounts share one history and one plugins folder again.")
    for folder in folders:
        say(f"The copies are kept in {folder}.")
    return 0


def _choose_archived(sessions: Sequence) -> list[str]:
    asked = {session.id for session in sessions if session.asked}
    plain = [session for session in sessions if session.id not in asked]
    chosen = []
    if plain:
        for session in plain:
            print(f"  {_when(session.updated)}  {one_line(session.title)}")
        if _ask(
            f"Move the originals of {_count(len(plain), 'work session')} to the "
            "archive? Plain claude can then no longer resume them."
        ):
            chosen += [session.id for session in plain]
    chosen += [
        session.id
        for session in sessions
        if session.id in asked
        and _ask(
            f"Not plainly work: {_when(session.updated)}  {one_line(session.title)}",
            "Move this original to the archive too?",
        )
    ]
    return chosen


def _archive(store: Store) -> int:
    sessions = waiting(store.state_folder)
    if not sessions:
        say("No originals are left to archive.")
        return 0
    if not can_ask():
        raise MigrationError("this needs a terminal, to ask what to move")
    chosen = _choose_archived(sessions)
    if not chosen:
        say("Nothing was moved.")
        return 0
    with _Progress() as tick:
        skipped = migrate.archive(store.state_folder, chosen, tick)
    moved = len(set(chosen) - set(skipped))
    folder = archive_folder(store.state_folder)
    say(f"Moved {_count(moved, 'session')} to {folder}.")
    if moved:
        say("The separation can no longer be undone with --undo.")
    if skipped:
        say(
            "Skipped, as the original or the copy changed or the archive has "
            f"another file of that name: {', '.join(skipped)}"
        )
    return 0


def _state(state_dir: Path) -> str:
    """What state things are in, and the command to run next."""
    manifest = migrate.load(state_dir)
    if manifest is None:
        return f"Nothing was changed: your Claude data is as it was. Next: {_COMMAND}"
    if manifest.undo:
        return f"An undo is half done. Finish it with: {_COMMAND} --undo"
    if manifest.state == "archived":
        return (
            "The accounts are separated and originals were moved to the archive. "
            f"To go on: {_COMMAND} --archive"
        )
    if manifest.state == "done":
        return "The accounts are separated, and nothing else was changed."
    if not migrate.started(manifest):
        return (
            "Nothing was put in place: your Claude data is as it was. "
            f"To start again: {_COMMAND}"
        )
    return (
        "The separation is half done, so do not start Claude on work yet. "
        f"To finish it: {_COMMAND}. To go back: {_COMMAND} --undo"
    )


def _say_state(state_dir: Path) -> None:
    try:
        warn(_state(state_dir))
    except MigrationError as error:
        warn(str(error))


def migrate_claude(args: argparse.Namespace, store: Store) -> int:
    action = _undo if args.undo else _archive if args.archive else _separate
    state_dir = store.state_folder
    try:
        with migrate.exclusive(state_dir):
            try:
                return action(store)
            except KeyboardInterrupt:
                warn("Interrupted.")
                _say_state(state_dir)
                return _INTERRUPTED
            except (MigrationError, OSError, StoreError) as error:
                warn(f"Stopped: {error}.")
                _say_state(state_dir)
                return 1
    except (MigrationError, OSError) as error:
        raise CommandError(str(error)) from error
