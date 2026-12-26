"""The `cerberus doctor` command: what is wrong, and with --fix, repairing it.

Without --fix nothing is changed. With it, every change is shown before the
first question, and nothing that exists in a client's folder is ever replaced.
"""

import argparse
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial

from cerberus import doctor_checks as checks
from cerberus import doctor_claude as claude
from cerberus import doctor_files as files
from cerberus.adapters import adapter_for, build_env
from cerberus.adapters.query import (
    Children,
    UsageError,
    killed_on_signals,
    run_tool,
    track_in,
)
from cerberus.confirm import can_ask, confirm
from cerberus.doctor_checks import Check, Login, reason
from cerberus.launch import find_program, login_key
from cerberus.models import Account, Tool
from cerberus.output import clean_advice, one_line, say, warn
from cerberus.sessions import SessionIndex
from cerberus.store import Store, StoreError

__all__ = ["Check", "doctor", "run"]

_TOOL_TIME = 8.0  # seconds that all the tools have together, as they run at once
_VERSION = re.compile(rb"\d+\.\d+[\w.+-]*")
_STATUSES = ("ok", "note", "warn", "fail")
_GROUPS = ("Cerberus", "Leftovers")


@dataclass(frozen=True)
class _Step:
    group: str
    name: str
    check: Callable[[], Check | list[Check]]


# Asking the tools


def _version(account: Account) -> str | None:
    """What the tool calls its version. Raises ToolMissing."""
    adapter = adapter_for(account.tool)
    env, _ = build_env(adapter, account, os.environ)
    program = find_program(adapter.binary, env)
    try:
        found = _VERSION.search(run_tool((program, "--version"), env, _TOOL_TIME))
    except UsageError:
        return None
    return found and found[0].decode("ascii", "replace")


def _login(account: Account) -> Login:
    """Raises ToolMissing."""
    adapter = adapter_for(account.tool)
    find_program(adapter.binary, build_env(adapter, account, os.environ)[0])
    identity = adapter.identity(account)
    if adapter.slow_identity and identity != "":  # the tool itself has said it
        return Login(identity is not None, identity)
    return Login(adapter.signed_in(account), identity)


class _Answers:
    """What the tools say, each asked in its own thread."""

    def __init__(self, jobs: dict[Hashable, Callable], children: Children):
        self._deadline = time.monotonic() + _TOOL_TIME
        self._futures = {key: self._start(job, children) for key, job in jobs.items()}

    @staticmethod
    def _start(job: Callable, children: Children) -> Future:
        """In a daemon thread, which never keeps the program from ending."""
        future = Future()

        def work() -> None:
            track_in(children)
            try:
                future.set_result(job())
            except Exception as error:  # noqa: BLE001
                future.set_exception(error)  # raised where the answer is used

        threading.Thread(target=work, daemon=True).start()
        return future

    def get(self, key: Hashable) -> object:
        """Raises what the job raised, or TimeoutError if it takes too long."""
        left = max(0.0, self._deadline - time.monotonic())
        return self._futures[key].result(timeout=left)


@contextmanager
def _asking(accounts: Sequence[Account], store: Store) -> Iterator[_Answers]:
    """Ask every tool at once. Those still running at the end are stopped."""
    jobs: dict[Hashable, Callable] = {}
    for account in accounts:
        jobs.setdefault(account.tool, lambda account=account: _version(account))
        jobs.setdefault(login_key(account), lambda account=account: _login(account))
    # The tools run in the first, which is made for them if it is missing.
    own = (store.state_folder / "usage-cwd", store.state_folder)
    missing = [folder for folder in own if not folder.exists()]
    children = Children()
    with killed_on_signals(children):
        try:
            yield _Answers(jobs, children)
        finally:
            children.kill_all()
            for folder in missing:
                with suppress(OSError):  # not made, or no longer empty
                    folder.rmdir()


# The checks


def _account_steps(
    account: Account, answers: _Answers, store: Store, index: SessionIndex
) -> list[_Step]:
    login = partial(answers.get, login_key(account))
    found = [
        ("tool", lambda: checks.tool(account, lambda: answers.get(account.tool))),
        ("login", lambda: checks.login(account, login)),
        ("identity", lambda: checks.identity(account, login, store)),
        ("label", lambda: checks.label(account, login, store)),
        ("login file", lambda: checks.login_file(account)),
        ("sessions", lambda: checks.sessions(account, index)),
    ]
    if account.tool is Tool.CODEX:
        found.append(("past logins", lambda: checks.past_logins(account, store)))
    if account.tool is Tool.CLAUDE:
        found += claude.steps(account, store)
    return [_Step(account.name, name, check) for name, check in found]


def _own_steps(accounts: Sequence[Account], store: Store) -> list[_Step]:
    own, leftovers = _GROUPS
    homes = [a.home for a in accounts if a.tool is Tool.CLAUDE]
    return [
        _Step(own, "records", lambda: files.records(store)),
        _Step(own, "private files", lambda: files.private_files(store)),
        _Step(own, "caches", lambda: files.caches(store)),
        _Step(leftovers, "claude-accounts.sh", files.old_script),
        _Step(leftovers, "shell functions", lambda: files.old_functions(accounts)),
        _Step(leftovers, "leftover files", lambda: files.leftover_files(homes)),
    ]


def _result(step: _Step) -> list[Check]:
    """What the check found. One that breaks must not take the others down."""
    try:
        found = step.check()
    except Exception:  # noqa: BLE001
        # Without the error's text, which could quote what was being read.
        found = Check(step.name, "fail", "could not check")
    several = found if isinstance(found, list) else [found]
    return [replace(check, group=step.group) for check in several]


def _accounts(store: Store) -> list[Account]:
    try:
        return list(store.accounts().values())
    except StoreError:
        return []  # which the check of the records reports


def run(store: Store, index: SessionIndex) -> list[Check]:
    """Every check, in the order to show them. Changes nothing."""
    accounts = _accounts(store)
    with _asking(accounts, store) as answers:
        steps = [
            step
            for account in accounts
            for step in _account_steps(account, answers, store, index)
        ]
        steps += _own_steps(accounts, store)
        return [check for step in steps for check in _result(step)]


# Showing and repairing


def _heading(group: str, accounts: dict[str, Account]) -> str:
    if group in _GROUPS:
        return group
    account = accounts[group]
    return f"{account.name} ({account.tool}, {account.label})"


def _show(found: Sequence[Check], accounts: Sequence[Account]) -> None:
    by_name = {account.name: account for account in accounts}
    width = max(len(check.name) for check in found)
    group = None
    for check in found:
        if check.group != group:
            group = check.group
            print(_heading(group, by_name))
        detail = one_line(clean_advice(check.detail))
        print(f"  {check.status:<4}  {check.name:<{width}}  {detail}")
    counts = Counter(check.status for check in found)
    print(", ".join(f"{counts[status]} {status}" for status in _STATUSES))


def _repair(check: Check) -> bool:
    try:
        check.fix()
    except OSError as error:
        warn(f"Could not repair {check.name}: {reason(error)}.")
        return False
    say(f"Repaired: {check.name}.")
    return True


def _fix(found: Sequence[Check]) -> bool:
    """Whether everything that was agreed to could be done."""
    own = [check for check in found if check.fix and not check.of_claude]
    theirs = [check for check in found if check.fix and check.of_claude]
    if not own and not theirs:
        say("There is nothing here that --fix can repair.")
        return True
    own_lines = [f"  {line}" for check in own for line in check.change]
    if own:
        print("\n".join(["", "Cerberus's own files, asked together:", *own_lines]))
    if theirs:
        print("\nFiles that belong to Claude, asked one by one:")
        print("\n".join(f"  {line}" for check in theirs for line in check.change))
    if not can_ask():
        warn("--fix asks before it changes anything, so it needs a terminal.")
        warn("Nothing was changed.")
        return False
    agreed = []
    question = "Make these changes to Cerberus's own files?"
    if own and confirm(["", *own_lines, question], cancel=True):
        agreed += [_repair(check) for check in own]
    for check in theirs:
        if confirm(["", *check.change, "Make this link?"], cancel=True):
            agreed.append(_repair(check))
    if not agreed:
        say("Nothing was changed.")
    return all(agreed)


def doctor(args: argparse.Namespace, store: Store) -> int:
    found = run(store, SessionIndex(store))
    _show(found, _accounts(store))
    repaired = _fix(found) if args.fix else True
    failed = any(check.status == "fail" for check in found)
    return 1 if failed or not repaired else 0
