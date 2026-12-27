"""When work and personal content may mix.

Pure rules with no I/O. Whatever cannot be told apart is never allowed
silently: it is asked about, or refused.
"""

from collections.abc import Callable, Iterable
from enum import StrEnum

from cerberus.models import Account, Label, Tool

SOURCES = (Tool.CLAUDE, Tool.CODEX)  # whose sessions can be read for a brief


class Decision(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    REFUSE = "refuse"


def content_label(evidence: Iterable[Label]) -> Label:
    """Work if anything says work; personal only if everything says personal."""
    found = set(evidence)
    if Label.WORK in found:
        return Label.WORK
    if found == {Label.PERSONAL}:
        return Label.PERSONAL
    return Label.UNKNOWN


def account_label(
    account: Account,
    current_identity: str | None,
    known: Callable[[str], Label],
) -> Label:
    """Label of whoever is logged in to the account now.

    current_identity is "" when there should be one but it cannot be read, which
    never matches anything. It is None when there is none to read. That matches
    a recorded identity only for accounts that never had one.
    """
    if current_identity == "":
        return Label.UNKNOWN
    if current_identity == account.identity:
        return account.label
    if current_identity is None:
        return Label.UNKNOWN
    found = known(current_identity)
    if account.identity is None and found is Label.UNKNOWN:
        return account.label
    return found


def decide_resume(content: Label, account: Label, consented: bool) -> Decision:
    """Whether a session may be resumed on an account."""
    # An earlier yes cannot cover an account whose label cannot be told.
    if account is Label.UNKNOWN:
        return Decision.ASK
    if consented or content is account:
        return Decision.ALLOW
    return Decision.ASK


def decide_handoff(content: Label, source: Label, destination: Label) -> Decision:
    """Whether a brief may be handed from one account to another."""
    if Label.UNKNOWN in (source, destination):
        return Decision.REFUSE
    return Decision.ALLOW if content is destination else Decision.ASK


def can_hand_off(source: Account, destination: Account) -> bool:
    """Whether there is a way to, whatever their labels say about it."""
    return source.tool in SOURCES and source.name != destination.name


def decide_start(account: Label, pinned: Label | None) -> Decision:
    """Whether an account may start in a folder pinned to another label.

    pinned is None when the folder is not pinned.
    """
    if pinned is None:
        return Decision.ALLOW
    if account is pinned and account is not Label.UNKNOWN:
        return Decision.ALLOW
    return Decision.ASK
