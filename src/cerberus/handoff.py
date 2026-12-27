"""The steps of a handoff, up to the brief that another tool starts from.

Only local files are read here. Whether and how the tool is started is decided
by launch.start.
"""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from cerberus.account_commands import (
    CommandError,
    find_account,
    recognise,
    resolve_account,
)
from cerberus.adapters import adapter_for
from cerberus.brief import BUDGET, Brief, basic_brief
from cerberus.brief_store import Stored, fits, keep, made_safe, prompt, replace_text
from cerberus.brief_writer import NotWritten, write_brief
from cerberus.conversation import NoConversation, read_conversation
from cerberus.labels import label_advice, sign_in_command
from cerberus.launch import as_signed_in, find_program, login_key, read_login
from cerberus.models import Account, Label, Session, Tool
from cerberus.policy import Decision, decide_handoff, decide_resume
from cerberus.repo_state import repo_state
from cerberus.sessions import SessionIndex
from cerberus.sessions_command import cannot_list
from cerberus.store import Store, StoreError

_SUPPORTED = (Tool.CLAUDE, Tool.CODEX)
_LEAST_BUDGET = 2_000  # characters
_LEAST_START = 8  # characters of a session's ID
_SEE_DOCTOR = "To see what is wrong: cerberus doctor"


@dataclass(frozen=True)
class Route:
    """Both accounts as whoever is signed in to them."""

    source: Account
    destination: Account


@dataclass(frozen=True)
class Found:
    session: Session
    content: Label  # of every listed session with its ID


@dataclass(frozen=True)
class Draft:
    """A brief that is stored, and what to say about it."""

    stored: Stored
    hidden: int  # how many secrets and addresses were replaced
    shortened: bool
    turns_left_out: bool
    origin: str = "basic"  # who wrote it, or why nobody did

    @property
    def prompt(self) -> str:
        """All that the destination is given."""
        return prompt(self.stored)

    @property
    def fits(self) -> bool:
        return fits(self.prompt)


def can_hand_off(source: Account, destination: Account) -> bool:
    tools = (source.tool, destination.tool)
    return source.name != destination.name and all(t in _SUPPORTED for t in tools)


def _check_route(source: Account, destination: Account) -> None:
    if destination.tool not in _SUPPORTED:
        raise CommandError(f"A handoff to {destination.tool} is not supported yet.")
    if source.name == destination.name:
        raise CommandError(
            f"The session would come from {source.name} too. To name another "
            f"account: cerberus handoff {destination.name} --from SOURCE"
        )
    if source.tool not in _SUPPORTED:
        raise CommandError(f"{source.tool}'s sessions cannot be read yet.")


def _signed_in(account: Account, store: Store) -> tuple[Account, bool]:
    """The account as signed in, and whether that is the recorded login."""
    recorded, seen = recognise(account, store, needed=True)
    current = as_signed_in(recorded, store, seen)
    if current.identity is None:
        raise CommandError(
            f"{account.name} is not signed in. To sign in: {sign_in_command(account)}"
        )
    if current.identity == "":
        raise CommandError(
            f"The login of {account.name} could not be read. {_SEE_DOCTOR}"
        )
    return current, current.identity == recorded.identity


def find_route(
    destination_name: str, source_name: str | None, store: Store, cwd: Path
) -> Route:
    """Raises CommandError unless both accounts can take part."""
    destination = find_account(store, destination_name)
    source, _ = resolve_account(store, source_name, cwd)
    _check_route(source, destination)
    find_program(adapter_for(destination.tool).binary, os.environ)
    if source.tool is Tool.CODEX:  # which is asked who is signed in
        find_program(adapter_for(source.tool).binary, os.environ)
    source, is_recorded = _signed_in(source, store)
    if not is_recorded:
        raise CommandError(
            f"The login in {source.name} is not the recorded one, so its sessions "
            "are not handed off."
        )
    return Route(source, _signed_in(destination, store)[0])


def pick(listed: Sequence[Session], wanted: str) -> Session:
    """The newest file of the session with that ID, or whose ID starts with it."""
    exact = [session for session in listed if session.id == wanted]
    if exact:
        return exact[0]
    alike = [session for session in listed if session.id.startswith(wanted)]
    if not wanted or not alike:
        raise CommandError(f"No session {wanted!r} is listed for this folder.")
    if len(wanted) < _LEAST_START:
        raise CommandError(
            f"To name a session by the start of its ID, give at least {_LEAST_START} "
            "characters."
        )
    if len({session.id for session in alike}) > 1:
        raise CommandError(f"The ID of more than one session starts with {wanted}.")
    return alike[0]


def find_session(source: Account, wanted: str | None, store: Store, cwd: Path) -> Found:
    """The wanted session or else the newest, labelled as `continue` does."""
    index = SessionIndex(store)
    try:
        listed = index.list(source, cwd)
    except OSError as error:
        raise cannot_list(source, error) from error
    if not listed:
        raise CommandError(f"No session of {source.name} in this folder.")
    session = listed[0] if wanted is None else pick(listed, wanted)
    content = index.label_with_copies(session, listed, source)
    index.save()  # what the label read of the sessions they came from
    return Found(session, content)


def check_label(source: Account, found: Found, store: Store, cwd: Path) -> None:
    """Raises CommandError if the session would be labelled otherwise by now."""
    if find_session(source, found.session.id, store, cwd).content is not found.content:
        raise CommandError("The session's label changed meanwhile: try again")


def is_source_current(route: Route, store: Store) -> bool:
    """Whether the source and its login are still as they were."""
    try:
        account = find_account(store, route.source.name)
    except CommandError:
        return False
    logins = {login_key(account): read_login(account, quiet=True)}
    return as_signed_in(account, store, logins) == route.source


def is_content_current(route: Route, found: Found, store: Store, cwd: Path) -> bool:
    """Whether the session's label is still as it was."""
    try:
        check_label(route.source, found, store, cwd)
    except CommandError:
        return False
    return True


def can_open(account: Account, session: Session, store: Store, cwd: Path) -> bool:
    """Whether the account has this very session itself."""
    if account.tool is not session.tool:
        return False
    try:
        listed = SessionIndex(store).list(account, cwd)
    except OSError:
        return False  # then it cannot be opened there
    real = os.path.realpath(session.path)
    return any(
        each.id == session.id and os.path.realpath(each.path) == real for each in listed
    )


def crosses(route: Route, content: Label, store: Store) -> bool:
    """Whether it has to be asked about. Raises CommandError if refused."""
    source, destination = route.source, route.destination
    decision = decide_handoff(content, source.label, destination.label)
    if decision is not Decision.REFUSE:
        return decision is Decision.ASK
    unknown = source if source.label is Label.UNKNOWN else destination
    advice = label_advice(find_account(store, unknown.name), unknown.identity, store)
    raise CommandError(
        f"Refused: Cerberus cannot tell whether {unknown.name} is work or personal. "
        f"{advice}. {_SEE_DOCTOR}"
    )


def _fits_as_prompt(brief: Brief, label: Label) -> bool:
    """Raises StoreError if the brief cannot be stored."""
    # As it will be, but for its ID: only a brief that is used gets one.
    trial = Stored("0" * 16, Path(), label, brief.kind, made_safe(brief.text)[0])
    return fits(prompt(trial))


def _that_fits(make: Callable[[int], Brief], label: Label) -> Brief:
    """The longest brief of which the prompt can be given to a tool."""
    budget = BUDGET
    while budget >= _LEAST_BUDGET:
        brief = make(budget)
        if _fits_as_prompt(brief, label):
            return brief
        budget //= 2
    raise CommandError("The brief is too long to start a tool with.")


def _stored(brief: Brief, found: Found, store: Store, origin: str) -> Draft:
    """Raises StoreError."""
    stored, hidden = keep(store, brief, found.content, found.session)
    hidden += brief.hidden
    return Draft(stored, hidden, brief.shortened, brief.turns_left_out, origin)


def _why_not_shown(route: Route, found: Found, store: Store, cwd: Path) -> str | None:
    """Why the source's own model may not see the session or the folder, if so."""
    source, content = route.source, found.content
    if decide_resume(content, source.label, consented=False) is not Decision.ALLOW:
        return f"this session is labelled {content}, {source.name} is {source.label}"
    pin = store.pin_for(cwd)
    if pin is None or pin[1] == source.name:
        return None
    pinned = store.accounts().get(pin[1])
    # Both its own label and that of who is signed in to it.
    if pinned is not None and pinned.label is source.label:
        logins = {login_key(pinned): read_login(pinned)}
        if as_signed_in(pinned, store, logins).label is source.label:
            return None
    return f"this folder is pinned to {pin[1]}, which is not known to be {source.label}"


def make_drafts(
    route: Route, found: Found, store: Store, cwd: Path, *, only_basic: bool = False
) -> tuple[Draft, ...]:
    """Read the session and the repository, and store the briefs of them: the one
    that the source writes, if it can and may, and always the basic one."""
    session, content = found.session, found.content
    try:
        conversation = read_conversation(session)
    except NoConversation as error:
        raise CommandError(str(error)) from error
    except OSError as error:
        raise CommandError(f"cannot read the session: {error}") from error
    # What was read can be newer than what was labelled.
    check_label(route.source, found, store, cwd)
    repo = repo_state(cwd)
    brief = _that_fits(
        lambda budget: basic_brief(conversation, repo, content, budget), content
    )
    basic = _stored(brief, found, store, "basic")
    if only_basic:
        return (basic,)
    source = route.source
    try:
        if reason := _why_not_shown(route, found, store, cwd):
            raise NotWritten(reason)
        written = write_brief(
            source,
            conversation,
            repo,
            content,
            store,
            lambda: (
                is_source_current(route, store)
                and _why_not_shown(route, found, store, cwd) is None
                and is_content_current(route, found, store, cwd)
            ),
        )
        if not _fits_as_prompt(written, content):
            raise NotWritten("the written one is too long to start a tool with")
        return _stored(written, found, store, f"written by {source.name}"), basic
    except NotWritten as error:
        reason = str(error)
    except StoreError:
        reason = "the written one cannot be stored"
    return (replace(basic, origin=f"basic · {reason}"),)


def with_text(draft: Draft, text: str, store: Store) -> Draft:
    """The draft as the user edited it, made safe again."""
    stored, hidden = replace_text(store, draft.stored, text)
    return replace(draft, stored=stored, hidden=draft.hidden + hidden)
