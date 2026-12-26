"""What every account has left, asked at once, cached and shown as a table.

A number is only ever shown for the login it was measured for. A failure is
"unknown" with a reason, never 0% or 100%.
"""

import json
import math
import re
import time
import unicodedata
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, replace

from cerberus.adapters import adapter_for
from cerberus.adapters.agy import parse_agy
from cerberus.adapters.claude import parse_claude
from cerberus.adapters.codex import parse_codex
from cerberus.adapters.query import number
from cerberus.models import Account, Usage, Window
from cerberus.store import Store, StoreError, write_private

__all__ = ["cached", "gather", "parse_agy", "parse_claude", "parse_codex", "table"]

_CACHE_VERSION = 1
_SHOW_AGE_AFTER = 300
# Children are stopped this long before gather's deadline, so that none is
# still running if the caller replaces this process right after.
_KILL_MARGIN = 0.2
_EMAIL = re.compile(r"\S*@\S*")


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
    credits, measured_at = raw["credits"], number(raw["measured_at"])
    unlimited = credits == math.inf
    if not windows and credits is None:
        raise ValueError("no numbers")
    if measured_at is None or not (
        credits is None or unlimited or number(credits) is not None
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
    """The entry's result, if it was measured for this tool and login."""
    if identity == "" or not isinstance(entry, dict):
        return None
    try:
        if (entry["tool"], entry["identity"]) != (account.tool.value, identity):
            return None
        return _usage_from_json(entry["usage"])
    except (KeyError, TypeError, ValueError):
        return None


def _entry(account: Account, identity: str | None, usage: Usage) -> dict:
    windows = [[w.name, w.percent_left, w.resets] for w in usage.windows]
    result = {**asdict(usage), "windows": windows}
    return {"tool": account.tool.value, "identity": identity, "usage": result}


def _save(store: Store, fresh: dict[str, dict]) -> None:
    if not fresh:
        return
    entries = {**_load(store), **fresh}
    path = store.state_folder / "usage.json"
    try:
        write_private(path, {"version": _CACHE_VERSION, "entries": entries})
    except StoreError:
        # Only speed and the fallback are lost: the results are still shown.
        pass


def cached(store: Store) -> dict[str, Usage]:
    """The last results that still belong to each account's login. Asks no tool."""
    entries = _load(store)
    found = {}
    for name, account in store.accounts().items():
        if name in entries:
            identity = adapter_for(account.tool).identity(account)
            if usage := _match(entries[name], account, identity):
                found[name] = usage
    return found


def _ask(account: Account, identity: str | None, timeout: float) -> Usage:
    adapter = adapter_for(account.tool)
    try:
        usage = adapter.usage(account, timeout=timeout)
        if usage.error is None and adapter.identity(account) != identity:
            return Usage(error="the login changed while it was read")
    except Exception:  # noqa: BLE001
        # One account must not take the others down, and it is shown as unknown.
        return Usage(error="could not read usage")
    return usage


def _ask_all(
    pending: list[tuple[Account, str | None]], deadline: float
) -> dict[str, Usage]:
    """Ask at the same time, and leave behind whoever misses the deadline."""
    if not pending:
        return {}
    pool = ThreadPoolExecutor(max_workers=len(pending))
    try:
        left = max(0, deadline - time.monotonic())
        child = left - min(_KILL_MARGIN, left / 10)
        futures = {
            account.name: pool.submit(_ask, account, identity, child)
            for account, identity in pending
        }
        done, _ = wait(futures.values(), timeout=left)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    late = Usage(error="timed out")
    return {name: f.result() if f in done else late for name, f in futures.items()}


def gather(
    accounts: Iterable[Account],
    store: Store,
    *,
    max_age: float = 180,
    timeout: float = 30,
) -> dict[str, Usage]:
    """What each account has left, taking no longer than timeout.

    A result younger than max_age is not asked for again. A failed query
    gives the last numbers of the same login, with the reason in error.
    """
    deadline = time.monotonic() + timeout
    entries = _load(store)
    results, older, pending = {}, {}, []
    for account in accounts:
        identity = adapter_for(account.tool).identity(account)
        known = _match(entries.get(account.name), account, identity)
        if known and 0 <= time.time() - known.measured_at <= max_age:
            results[account.name] = known
            continue
        older[account.name] = known
        pending.append((account, identity))
    answers = _ask_all(pending, deadline)
    fresh = {}
    for account, identity in pending:
        usage, known = answers[account.name], older[account.name]
        if usage.error is None and identity != "":
            fresh[account.name] = _entry(account, identity, usage)
        elif usage.error is not None and known:
            usage = replace(known, error=usage.error)
        results[account.name] = usage
    _save(store, fresh)
    return results


def _clean(text: str) -> str:
    """Without addresses or control characters, which could redraw the screen."""
    safe = "".join(
        " " if unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" else char
        for char in text
    )
    return _EMAIL.sub("[hidden]", safe)


def _char_width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _width(text: str) -> int:
    return sum(map(_char_width, text))


def _cut(text: str, width: int) -> str:
    if _width(text) <= width:
        return text
    kept, used = [], 1  # for the "…"
    for char in text:
        used += _char_width(char)
        if used > width:
            break
        kept.append(char)
    return "".join(kept) + "…" if width > 0 else ""


def _age(seconds: float) -> str:
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 2 * 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _percent(left: float) -> str:
    """Rounded down, and never to 0% while something is left."""
    return "<1%" if 0 < left < 1 else f"{math.floor(round(left, 6))}%"


def _segments(usage: Usage, now: float, resets: bool) -> list[str]:
    """The parts of a line. The age comes before the numbers it belongs to."""
    parts = [] if usage.error is None else [f"unknown: {usage.error}"]
    numbers = []
    for window in usage.windows:
        text = f"{window.name} {_percent(window.percent_left)} left"
        if resets and window.resets:
            text += f", resets {window.resets}"
        numbers.append(text)
    if usage.credits is not None:
        amount = "unlimited" if usage.credits == math.inf else f"{usage.credits:.2f}"
        numbers.append(f"{amount} credits")
    age = now - usage.measured_at
    if numbers and (age > _SHOW_AGE_AFTER or usage.error is not None):
        parts.append(f"as of {_age(max(0, age))} ago")
    return [_clean(part) for part in (*parts, *numbers)]


def _join(head: str, parts: list[str], width: int) -> str:
    """As many whole parts as fit, so that no number is ever cut short."""
    line, separator = head, "  "
    for index, part in enumerate(parts):
        longer = f"{line}{separator}{part}"
        room = width if index == len(parts) - 1 else width - 2
        if _width(longer) > room:
            # A reason may be cut. An age or a number is left out whole.
            is_reason = part.startswith("unknown: ")
            return _cut(longer if is_reason else f"{line} …", width)
        line, separator = longer, " · "
    return _cut(line, width)


def _pad(text: str, width: int) -> str:
    return text + " " * (width - _width(text))


def table(
    accounts: Iterable[Account],
    usages: dict[str, Usage],
    now: float,
    width: int,
) -> str:
    """One line per account, no wider than width."""
    rows = [(_clean(a.name), _clean(a.label.value), a.name) for a in accounts]
    names = max((_width(row[0]) for row in rows), default=0)
    names = min(names, width // 4)
    labels = max((_width(row[1]) for row in rows), default=0)
    lines = []
    for name, label, key in rows:
        usage = usages.get(key, Usage(error="not checked"))
        head = f"{_pad(_cut(name, names), names)}  {_pad(label, labels)}"
        line = _join(head, _segments(usage, now, resets=False), width)
        full = "  ".join([head, " · ".join(_segments(usage, now, resets=True))])
        lines.append(full if _width(full) <= width else line)
    return "\n".join(lines)
