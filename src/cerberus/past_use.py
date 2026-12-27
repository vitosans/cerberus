"""Whose login an account's past sessions belong to, once that login has gone.

A prompt history does not say who was signed in. So when the login recorded for
a Claude account changes, or the account is removed, what its history names is
kept with the label it had. Only later prompts count for the login after that.
"""

import math
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace

from cerberus.adapters.claude import History
from cerberus.models import Account, Label, Tool

# When a session was prompted, in milliseconds. None for a line without a time.
_Times = Collection[float | None]


@dataclass(frozen=True)
class PastUse:
    """The sessions that one login was prompted in, in one folder."""

    folder: str  # as the account names it
    identity: str | None  # None if that login is not known
    label: Label
    until: int
    prompts: dict[str, float | None]  # when the last one in each session was


def now_ms() -> int:
    """As Claude writes it: rounded down."""
    return int(time.time() * 1000)


def to_json(use: PastUse) -> dict:
    return {
        "folder": use.folder,
        "identity": use.identity,
        "label": use.label.value,
        "until": use.until,
        "prompts": use.prompts,
    }


def _is_time(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def is_valid(raw: object) -> bool:
    if not isinstance(raw, dict):
        return False
    prompts = raw.get("prompts")
    return (
        isinstance(raw.get("folder"), str)
        and "identity" in raw
        and isinstance(raw["identity"], str | None)
        and raw.get("label") in [label.value for label in Label]
        and _is_time(raw.get("until"))
        and isinstance(prompts, dict)
        and all(when is None or _is_time(when) for when in prompts.values())
    )


def from_json(raw: dict) -> PastUse:
    """For what is_valid."""
    return PastUse(
        folder=raw["folder"],
        identity=raw["identity"],
        label=Label(raw["label"]),
        until=raw["until"],
        prompts=raw["prompts"],
    )


def _last(times: _Times) -> float | None:
    return max((when for when in times if when is not None), default=None)


def labels_in(
    folder: str, label: Label, session_id: str, times: _Times, uses: Iterable[PastUse]
) -> tuple[Label, ...]:
    """What the history in the folder says of a session that it names.

    label is the present one of the account, and only for prompts after the last
    one of a past use. That is per session: another one can have gone on longer in
    the folder that this one was copied from. A prompt that does not say when it
    was may be from either.
    """
    relevant = [
        use for use in uses if use.folder == folder and session_id in use.prompts
    ]
    ended = [
        # Not after the login went, which a clock that was ahead would say.
        use.until
        if use.prompts[session_id] is None
        else min(use.until, use.prompts[session_id])
        for use in relevant
        if use.prompts[session_id] in (None, *times)
    ]
    if not ended:
        return (label, Label.UNKNOWN) if relevant and None in times else (label,)
    later = any(when is not None and when > max(ended) for when in times)
    found = (label,) if later else ()
    return (*found, Label.UNKNOWN) if None in times else found


def leaving(
    account: Account, history: History, uses: Collection[PastUse], now: int
) -> list[PastUse]:
    """What to keep when the account's login goes. uses are those known so far."""
    folder = str(account.home)
    found: dict[Label, dict[str, float | None]] = {}
    for session_id, times in history.items():
        for label in labels_in(folder, account.label, session_id, times, uses):
            found.setdefault(label, {})[session_id] = _last(times)
    return [
        PastUse(
            folder,
            account.identity if label is account.label else None,
            label,
            now,
            prompts,
        )
        for label, prompts in found.items()
    ]


def _brought(use: PastUse, folder: str, history: History) -> PastUse:
    """The part of a past use whose very prompts are in this history too."""
    prompts = {
        session_id: last
        for session_id, last in use.prompts.items()
        if (last is None and session_id in history)
        or (last is not None and last in history.get(session_id, ()))
    }
    return replace(use, folder=folder, prompts=prompts)


def _doubtful(use: PastUse, folder: str, history: History) -> PastUse:
    """Sessions of a past use that this history names only from before its last
    prompt, which is all that is known of it. They can be from a copy, or not."""
    prompts = {}
    for session_id, last in use.prompts.items():
        newest = _last(history.get(session_id, ()))
        if None not in (last, newest) and newest < last:
            prompts[session_id] = newest
    return PastUse(folder, None, Label.UNKNOWN, use.until, prompts)


def _in_both(theirs: History, history: History) -> History:
    both = {
        name: times & history.get(name, frozenset()) for name, times in theirs.items()
    }
    return {name: times for name, times in both.items() if times}


def arriving(
    account: Account,
    history: History,
    uses: Collection[PastUse],
    others: Mapping[Account, History],
    linked: Collection[str],
    now: int,
) -> list[PastUse]:
    """What to keep when an account is added over a folder that was used before.

    The folder may have been moved or copied, so the prompts themselves tell
    whether they are from a past use, or are those of others, the accounts there
    are. What was prompted since a past use, while no account had the folder, is
    nobody's, even if the login is the same again: another can have been there.

    linked are the folders whose history is this very file. A past use there does
    not tell whose prompts it had, so those are nobody's too.
    """
    folder = str(account.home)
    copied = [
        _brought(use, folder, history)
        for other, theirs in others.items()
        for use in leaving(other, _in_both(theirs, history), uses, now)
    ]
    brought = [_brought(use, folder, history) for use in uses if use.folder != folder]
    brought += [
        replace(_brought(use, folder, history), identity=None, label=Label.UNKNOWN)
        for use in uses
        if use.folder in linked
    ]
    doubtful = [_doubtful(use, folder, history) for use in uses if use.folder != folder]
    found = [
        use for use in (*copied, *brought, *doubtful) if use.prompts and use not in uses
    ]
    if not any(use.folder == folder for use in uses) and not any(
        use.prompts for use in brought
    ):
        return found  # no login that has gone was ever here
    nobody = replace(account, identity=None, label=Label.UNKNOWN)
    return [*found, *leaving(nobody, history, [*uses, *found], now)]


def departs(old: Account, new: Account) -> bool:
    """Whether the past of old is not that of new.

    Another label for the same login corrects it, so that is for the past too.
    A first login takes over the past of an account that never had one, unless
    it changes the label.
    """
    if old.tool is not Tool.CLAUDE:
        return False
    if old.home != new.home:
        return True
    if old.identity == new.identity:
        return False
    first = old.identity is None
    return not first or old.label not in (new.label, Label.UNKNOWN)


def relabelled(uses: Iterable[PastUse], identity: str, label: Label) -> list[PastUse]:
    """The uses, with this label for those of the login."""
    return [
        replace(use, label=label) if use.identity == identity else use for use in uses
    ]


def count_other(
    uses: Iterable[PastUse], identity: str, label: Label
) -> dict[Label, int]:
    """How many past sessions of the login have another label, by that label."""
    names: dict[Label, set[str]] = {}
    for use in uses:
        if use.identity == identity and use.label is not label:
            names.setdefault(use.label, set()).update(use.prompts)
    return {found: len(sessions) for found, sessions in names.items()}
