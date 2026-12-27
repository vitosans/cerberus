"""What every account has left, asked at once, cached and shown as a table.

A number is only ever shown for the login it was measured for. A failure is
"unknown" with a reason, never 0% or 100%.
"""

import fcntl
import json
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import contextmanager
from dataclasses import asdict, replace

from cerberus.adapters import adapter_for
from cerberus.adapters.agy import parse_agy
from cerberus.adapters.claude import parse_claude
from cerberus.adapters.codex import parse_codex
from cerberus.adapters.query import Children, killed_on_signals, number, track_in
from cerberus.models import Account, Tool, Usage, Window
from cerberus.store import Store, StoreError, write_private
from cerberus.usage_table import table

__all__ = [
    "cached",
    "gather",
    "parse_agy",
    "parse_claude",
    "parse_codex",
    "table",
    "unexpired",
]

_CACHE_VERSION = 1
_FALLBACK_AGE = 3600
# A signal that arrives just before a wait blocks is only seen once it returns.
_WAIT_SLICE = 0.1

_Reading = tuple[Usage, str | None]  # what is left, and for which login


def _usage_from_json(raw: dict) -> Usage:
    """Raises KeyError, TypeError or ValueError if it is not a cached result."""
    windows = tuple(Window(*window) for window in raw["windows"])
    for window in windows:
        left = number(window.percent_left)
        if left is None or not 0 <= left <= 100:
            raise ValueError("not a percentage")
        if not isinstance(window.name, str) or not isinstance(
            window.resets, str | None
        ):
            raise TypeError("not a window")
        if window.resets_at is not None and number(window.resets_at) is None:
            raise ValueError("not a reset time")
    credits, measured_at = raw["credits"], number(raw["measured_at"])
    unlimited = credits == math.inf or credits == "unlimited"
    if unlimited:
        credits = math.inf
    if measured_at is None or not (
        credits is None
        or unlimited
        or ((val := number(credits)) is not None and val >= 0)
    ):
        raise ValueError("not a cached result")
    return Usage(windows, credits, measured_at)


def _load(store: Store) -> dict[str, dict]:
    """The cache's entries. A cache that cannot be used counts as empty."""
    try:
        data = json.loads((store.state_folder / "usage.json").read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def _match(entry: object, account: Account, identity: str | None) -> Usage | None:
    """The entry's result, if it was measured for this tool, home and login."""
    if identity == "" or not isinstance(entry, dict):
        return None
    try:
        measured_for = (entry["tool"], entry["home"], entry["identity"])
        if measured_for != (account.tool.value, str(account.home), identity):
            return None
        usage = _usage_from_json(entry["usage"])
    except (KeyError, TypeError, ValueError):
        return None
    # Only Claude can succeed with no numbers at all.
    empty = not usage.windows and usage.credits is None
    return None if empty and account.tool is not Tool.CLAUDE else usage


def _entry(account: Account, identity: str | None, usage: Usage) -> dict:
    windows = [list(asdict(window).values()) for window in usage.windows]
    credits = "unlimited" if usage.credits == math.inf else usage.credits
    return {
        "tool": account.tool.value,
        "home": str(account.home),
        "identity": identity,
        "usage": {**asdict(usage), "windows": windows, "credits": credits},
    }


@contextmanager
def _cache_lock(store: Store) -> Iterator[None]:
    store.state_folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = store.state_folder / "usage.lock"
    handle = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _is_newer(old: object, new: dict) -> bool:
    """Whether old is for the same tool, home and login, and measured after new.

    A time in the future does not count.
    """
    try:
        if any(old[key] != new[key] for key in ("tool", "home", "identity")):
            return False
        measured = _usage_from_json(old["usage"]).measured_at
    except (KeyError, TypeError, ValueError):
        return False
    return new["usage"]["measured_at"] < measured <= time.time()


def _save(store: Store, fresh: dict[str, dict]) -> None:
    if not fresh:
        return
    path = store.state_folder / "usage.json"
    try:
        with _cache_lock(store):
            entries = _load(store)
            for name, entry in fresh.items():
                if not _is_newer(entries.get(name), entry):
                    entries[name] = entry
            write_private(path, {"version": _CACHE_VERSION, "entries": entries})
    except (OSError, StoreError):
        # Only speed and the fallback are lost: the results are still shown.
        pass


def cached(store: Store) -> dict[str, Usage]:
    """The last results that still belong to each account's login.

    Asks no tool, so accounts whose tool has to be asked for the login are left
    out.
    """
    entries = _load(store)
    found = {}
    for name, account in store.accounts().items():
        adapter = adapter_for(account.tool)
        if name in entries and not adapter.slow_identity:
            identity = adapter.identity(account)
            if usage := _match(entries[name], account, identity):
                found[name] = unexpired(usage, time.time())
    return found


def _quick_identity(account: Account) -> str | None:
    """Who is signed in, or "" if only running the tool would tell."""
    adapter = adapter_for(account.tool)
    return "" if adapter.slow_identity else adapter.identity(account)


def _failed(account: Account, reason: str) -> _Reading:
    return Usage(error=reason), _quick_identity(account)


def _ask(account: Account, timeout: float) -> _Reading:
    try:
        return adapter_for(account.tool).usage_and_identity(account, timeout=timeout)
    except Exception:  # noqa: BLE001
        # One account must not take the others down, and it is shown as unknown.
        return _failed(account, "could not read usage")


def _start(account: Account, timeout: float, children: Children) -> Future:
    """Ask in a daemon thread, which never keeps the program from ending."""
    future = Future()

    def work() -> None:
        track_in(children)
        future.set_result(_ask(account, timeout))

    threading.Thread(target=work, daemon=True).start()
    return future


def _finished(
    futures: Iterable[Future], deadline: float, children: Children
) -> Iterator[Future]:
    """Each as it finishes, until the deadline or until the children are killed."""
    waiting = set(futures)
    while waiting and not children.killed:
        left = max(0, deadline - time.monotonic())
        pause = min(_WAIT_SLICE, left)
        done, waiting = wait(waiting, timeout=pause, return_when=FIRST_COMPLETED)
        yield from done
        if left == 0:
            break


def _ask_all(
    pending: list[Account],
    deadline: float,
    children: Children,
    answered: Callable[[Account, _Reading], None],
) -> bool:
    """Ask at the same time, and kill whatever misses the deadline.

    Returns True if cancelled externally before finishing.
    """
    if not pending:
        return children.killed
    left = deadline - time.monotonic()
    if left <= 0 or children.killed:
        cancelled = children.killed
        for account in pending:
            answered(account, _failed(account, "timed out"))
        return cancelled
    cancelled = False
    with killed_on_signals(children):
        try:
            waiting = {_start(each, left, children): each for each in pending}
            for future in _finished(list(waiting), deadline, children):
                answered(waiting.pop(future), future.result())
            cancelled = children.killed
        finally:
            # Also on an interrupt. Those that finished have no child left.
            children.kill_all()
    for account in waiting.values():
        answered(account, _failed(account, "timed out"))
    return cancelled


def unexpired(usage: Usage, now: float) -> Usage:
    """Without the windows whose limits have reset since they were read."""
    windows = tuple(
        window
        for window in usage.windows
        if window.resets_at is None or window.resets_at > now
    )
    if len(windows) == len(usage.windows):
        return usage
    if not windows and usage.credits is None:
        return Usage(error=usage.error or "limits have reset since the last reading")
    return replace(usage, windows=windows)


def _fallback(
    account: Account, identity: str | None, entry: object, failed: Usage
) -> Usage:
    """The older numbers, if they are still this login's and not out of date."""
    known = _match(entry, account, identity)
    if known is None:
        return failed
    now = time.time()
    if not 0 <= now - known.measured_at <= _FALLBACK_AGE:
        # Without a reset time nothing says a window is still the same one, and
        # agy has no login to match.
        agy = account.tool is Tool.AGY
        dated = tuple(w for w in known.windows if w.resets_at is not None)
        known = replace(known, windows=() if agy else dated)
    kept = unexpired(known, now)
    if kept.error is not None or (not kept.windows and kept.credits is None):
        return failed
    return replace(kept, error=failed.error)


def _ignore(_name: str, _usage: Usage) -> None:
    """The report nobody asked for."""


def gather(
    accounts: Iterable[Account],
    store: Store,
    *,
    max_age: float = 180,
    timeout: float = 30,
    children: Children | None = None,
    report: Callable[[str, Usage], None] = _ignore,
) -> dict[str, Usage]:
    """What each account has left, taking no longer than timeout.

    A result younger than max_age is not asked for again. A failed query
    gives the last numbers of the same login, with the reason in error. A tool
    that has to be asked for the login is always asked for both.

    report is given each account's name and usage as soon as they are known.
    Another thread can cancel by killing all children, which must be new: the
    accounts not known by then have timed out.
    """
    deadline = time.monotonic() + timeout
    entries = _load(store)
    results, pending, fresh = {}, [], {}

    def settle(account: Account, usage: Usage) -> None:
        results[account.name] = usage
        report(account.name, usage)

    def answered(account: Account, reading: _Reading) -> None:
        answer, identity = reading
        usage = unexpired(answer, time.time())
        if usage.error is not None:
            usage = _fallback(account, identity, entries.get(account.name), usage)
        elif identity != "":
            fresh[account.name] = _entry(account, identity, usage)
        settle(account, usage)

    for account in accounts:
        identity = _quick_identity(account)
        known = _match(entries.get(account.name), account, identity)
        now = time.time()
        fresh_enough = known and 0 <= now - known.measured_at <= max_age
        if fresh_enough and unexpired(known, now) == known:
            settle(account, known)
        else:
            pending.append(account)
    cancelled = _ask_all(pending, deadline, children or Children(), answered)
    if not cancelled:
        _save(store, fresh)
    return results
