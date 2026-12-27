"""The hint for an account that has nearly used up one of its limits.

It is only shown: nothing is started or asked because of it.
"""

from collections.abc import Iterable, Mapping

from cerberus.models import Account, Label, Usage
from cerberus.policy import can_hand_off
from cerberus.usage_table import Hints, percent_used

NEARLY_OUT = 90  # percent used of the tightest limit
_SHORT = "nearly out"


def _tightest(usage: Usage | None) -> float | None:
    """The percent used of the tightest limit, if any limit is known."""
    return max(map(percent_used, usage.windows), default=None) if usage else None


def is_nearly_out(usage: Usage | None) -> bool:
    used = _tightest(usage)
    return used is not None and used >= NEARLY_OUT


def _most_room(
    source: Account, accounts: Iterable[Account], usages: Mapping[str, Usage | None]
) -> Account | None:
    """Of those with the label of the source, unless they are nearly out too."""
    if source.label is Label.UNKNOWN:
        return None
    found = [
        (used, account)
        for account in accounts
        if account.label is source.label
        and can_hand_off(source, account)
        and (used := _tightest(usages.get(account.name))) is not None
        and used < NEARLY_OUT
    ]
    return min(found, key=lambda each: each[0])[1] if found else None


def _command(source: Account, other: Account, implied: str | None) -> str:
    """Names the source too, unless it is the one that `handoff` takes anyway."""
    command = f"cerberus handoff {other.name}"
    return command if source.name == implied else f"{command} --from {source.name}"


def hints(
    accounts: Iterable[Account],
    usages: Mapping[str, Usage | None],
    implied: str | None,
) -> Hints:
    """By account name, only for those that are nearly out. The accounts must have
    the labels of who is signed in to them now.

    implied is the account that a command takes here if it names none.
    """
    accounts = list(accounts)
    found = {}
    for account in accounts:
        if not is_nearly_out(usages.get(account.name)):
            continue
        other = _most_room(account, accounts, usages)
        if other is None:
            found[account.name] = (_SHORT,)
            continue
        command = _command(account, other, implied)
        found[account.name] = (f"{_SHORT} — hand off with: {command}", _SHORT)
    return found
