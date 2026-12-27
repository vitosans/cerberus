"""What to say about a login whose label is missing or not the account's.

A label belongs to a login, so relabelling one reaches every account that uses
it. The usual reason for a mismatch is that the wrong login is signed in, and
then no label should change at all.
"""

import shlex

from cerberus.adapters import adapter_for
from cerberus.models import Account, Label, Tool
from cerberus.output import one_line
from cerberus.past_use import count_other
from cerberus.policy import account_label
from cerberus.store import Store

# Not work|personal, which a shell would take for a pipe and label as work.
LABEL_TO_CHOOSE = "LABEL, with work or personal for LABEL"
ID_SHOWN = 8  # characters, and the fewest that --identity accepts


def label_now(account: Account, store: Store) -> Label:
    """The label of whoever is signed in, unless only the tool can tell.

    Then it is the stored one: starting the account checks it.
    """
    adapter = adapter_for(account.tool)
    if adapter.slow_identity:
        return account.label
    return account_label(
        account,
        adapter.identity(account),
        lambda found: store.identity_label(account.tool, found),
    )


def sign_in_command(account: Account) -> str:
    """The tool by itself would sign in to whatever account is its default."""
    login = " ".join(adapter_for(account.tool).login_args())
    return f"cerberus run {account.name} -- {login}"


def _users(store: Store, tool: Tool, identity: str) -> list[Account]:
    """The accounts recorded with the login."""
    accounts = store.accounts().values()
    return [a for a in accounts if a.tool is tool and a.identity == identity]


def _what_is_known(known: Label, users: list[str]) -> str:
    if known is Label.UNKNOWN and not users:
        return ""
    text = "It has no label" if known is Label.UNKNOWN else f"It is labelled {known}"
    if users:
        verb = "uses" if len(users) == 1 else "use"
        text += f", and {' and '.join(users)} {verb} it"
    return f"{text}. "


def _before_adding(
    account: Account, identity: str, known: Label, users: list[str]
) -> str:
    """For an account that is not saved, so that no command can name it."""
    parts = ["cerberus", "account", "add", account.name, "--tool", account.tool]
    chosen = "LABEL" if known is Label.UNKNOWN else known
    parts += ["--label", chosen, "--home", str(account.home)]
    if account.extra_args:
        parts += ["--", *account.extra_args]
    shown = one_line(identity[:ID_SHOWN])
    login = shlex.quote(f"{account.tool}:{shown}")
    reach = f" That changes {' and '.join(users)} too." if users else ""
    as_label = (
        f"add it (with work or personal for LABEL): {shlex.join(parts)}"
        if known is Label.UNKNOWN
        else f"add it as {known}: {shlex.join(parts)}"
    )
    return (
        f"{_what_is_known(known, users)}If another login belongs in that folder, sign "
        f"out there first. If this is the right one, {as_label}. Only if its label is "
        f"wrong: cerberus account label --identity {login} {LABEL_TO_CHOOSE}.{reach}"
    )


def label_advice(account: Account, identity: str | None, store: Store) -> str:
    """How to label the account with the login found in it.

    The label is only filled in where it can be no surprise: the login is the
    recorded one, or the first, and has no other label. Otherwise signing in
    again comes first, and the label is left open.
    """
    command = f"cerberus account label {account.name}"
    if not identity:
        chosen = LABEL_TO_CHOOSE if account.label is Label.UNKNOWN else account.label
        return f"To label it: {command} {chosen}"
    known = store.identity_label(account.tool, identity)
    users = [a.name for a in _users(store, account.tool, identity)]
    others = [name for name in users if name != account.name]
    if account.name not in store.accounts():
        return _before_adding(account, identity, known, others)
    first = account.identity is None and known is Label.UNKNOWN
    recorded = identity == account.identity and known in (Label.UNKNOWN, account.label)
    if (first or recorded) and not others:
        chosen = LABEL_TO_CHOOSE if account.label is Label.UNKNOWN else account.label
        return f"To record and label it: {command} {chosen}"
    reach = " and ".join((account.name, *others))
    return (
        f"{_what_is_known(known, others)}To sign in again with the right login: "
        f"{sign_in_command(account)}. Only if this login is the right one: "
        f"{command} {LABEL_TO_CHOOSE}. That changes {reach}"
    )


def label_changes(
    store: Store, tool: Tool, identity: str, label: Label, account: Account | None
) -> tuple[str, ...]:
    """What labelling the login changes besides the account it was asked for.

    Empty if there is nothing to ask about. If not, the account's own change is
    in it too. That alone is asked about if the account had this login before.
    """
    known = store.identity_label(tool, identity)
    name = account.name if account else None
    own = account is not None and account.label is not label
    lines = []
    if known not in (Label.UNKNOWN, label):
        lines.append(f"login {one_line(identity[:ID_SHOWN])}: {known} becomes {label}")
    lines += [
        f"account {user.name}: {user.label} becomes {label}"
        for user in _users(store, tool, identity)
        if user.name != name and user.label is not label
    ]
    if tool is Tool.CLAUDE:
        past = count_other(store.past_uses(), identity, label)
        lines += [
            f"{count} past session{'' if count == 1 else 's'}: {found} becomes {label}"
            for found, count in past.items()
        ]
    if own and (lines or account.label is not Label.UNKNOWN):
        lines.append(f"account {name}: {account.label} becomes {label}")
    return tuple(lines)
