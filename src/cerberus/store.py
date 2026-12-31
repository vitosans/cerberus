"""Accounts, pins, identity labels, consents, issued briefs and the crossing log.

Every change is made under one lock and written by atomic replace, so readers
need no lock. A file that cannot be understood is reported and left alone.
"""

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from cerberus import past_use
from cerberus.adapters.claude import History, prompt_history
from cerberus.models import AGENT_SHELLS, Account, Label, Session, Tool
from cerberus.past_use import PastUse

_VERSION = 1
_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
BRIEF_ID = re.compile("[0-9a-f]{16}")
_BRIEF_KINDS = ("basic", "written")


class StoreError(Exception):
    """A stored file or a requested change cannot be used."""


class HistoryUnreadable(StoreError):
    """A prompt history that has to be kept cannot be read."""


class BriefIdTaken(StoreError):
    """Another brief was issued with this ID."""


def valid_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name))


def check_name(name: str) -> None:
    if not valid_name(name):
        raise StoreError(
            f"invalid account name {name!r}: use a-z, 0-9 and '-', "
            "starting with a letter or digit"
        )


def _check_identity(identity: str | None) -> None:
    """Refuse "", which stands for a login that could not be read."""
    if identity == "":
        raise StoreError("the login's identity could not be read, so nothing is saved")


def _private_folder(folder: Path) -> None:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)


def _can_be_passed_on(text: str) -> bool:
    """Whether it can be a path or an argument."""
    try:
        return b"\0" not in os.fsencode(text)
    except UnicodeEncodeError:
        return False


def _is_shell_or_none(value: object) -> bool:
    return value is None or (isinstance(value, str) and value in AGENT_SHELLS)


def _valid_entry(name: str, raw: object) -> bool:
    """Whether name and raw make an account, both on disk and before saving."""
    if not _NAME.fullmatch(name) or not isinstance(raw, dict):
        return False
    home, extra_args = raw.get("home"), raw.get("extra_args")
    return (
        raw.get("tool") in [tool.value for tool in Tool]
        and raw.get("label") in [label.value for label in Label]
        and isinstance(home, str)
        and Path(home).is_absolute()
        and _can_be_passed_on(home)
        and isinstance(extra_args, list)
        and all(isinstance(arg, str) and _can_be_passed_on(arg) for arg in extra_args)
        and "identity" in raw
        and isinstance(raw["identity"], str | None)
        and raw["identity"] != ""
        and _is_shell_or_none(raw.get("shell"))
    )


def _valid_accounts(data: dict) -> bool:
    """Raises StoreError for an account that is not valid, to name it."""
    accounts, default = data["accounts"], data["default"]
    if not isinstance(accounts, dict) or not isinstance(default, str | None):
        return False
    for name, raw in accounts.items():
        if not _valid_entry(name, raw):
            raise StoreError(f"account {name!r} is not valid")
    return True


def _valid_pins(data: dict) -> bool:
    pins = data["pins"]
    return isinstance(pins, dict) and all(isinstance(n, str) for n in pins.values())


def _valid_identities(data: dict) -> bool:
    labels = data["labels"]
    known = [label.value for label in Label]
    return isinstance(labels, dict) and all(
        isinstance(per_tool, dict) and all(v in known for v in per_tool.values())
        for per_tool in labels.values()
    )


def _valid_past_uses(data: dict) -> bool:
    uses = data["uses"]
    return isinstance(uses, list) and all(map(past_use.is_valid, uses))


def _is_consent(entry: object) -> bool:
    """Whether entry is [session, account name, identity or null, label]."""
    if not isinstance(entry, list) or len(entry) != 4:
        return False
    session_id, name, identity, label = entry
    return all(isinstance(v, str) for v in (session_id, name, label)) and (
        identity is None or isinstance(identity, str)
    )


def _valid_consents(data: dict) -> bool:
    consents = data["consents"]
    return isinstance(consents, list) and all(map(_is_consent, consents))


def _is_issued_brief(brief_id: str, raw: object) -> bool:
    """Whether they make an issued brief, both on disk and before saving. Of one
    that is deleted only the label is left."""
    if (
        BRIEF_ID.fullmatch(brief_id) is None
        or not isinstance(raw, dict)
        or raw.get("label") not in [label.value for label in Label]
    ):
        return False
    return raw.keys() == {"label"} or (
        raw.get("kind") in _BRIEF_KINDS
        and type(raw.get("made")) is int
        and raw.get("tool") in [tool.value for tool in Tool]
        and isinstance(raw.get("session"), str)
    )


def _valid_briefs(data: dict) -> bool:
    briefs = data["briefs"]
    return isinstance(briefs, dict) and all(
        _is_issued_brief(brief_id, raw) for brief_id, raw in briefs.items()
    )


def _read(path: Path, defaults: dict, is_valid: Callable[[dict], bool]) -> dict:
    """Return the file's content, with defaults for missing keys."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": _VERSION, **defaults}
    except (OSError, ValueError, RecursionError) as error:
        raise StoreError(f"cannot read {path}: {error}") from error
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, int):
        raise StoreError(f"cannot read {path}: not a Cerberus file")
    if version > _VERSION:
        raise StoreError(f"cannot read {path}: written by a newer Cerberus")
    merged = {**defaults, **data}
    try:
        valid = is_valid(merged)
    except StoreError as error:
        raise StoreError(f"cannot read {path}: {error}") from error
    if not valid:
        raise StoreError(f"cannot read {path}: it holds an invalid value")
    return merged


def write_private(path: Path, data: dict, *, compact: bool = False) -> None:
    """Replace the file in one step, readable only by its owner."""
    style = {"separators": (",", ":")} if compact else {"indent": 2}
    write_private_text(path, json.dumps(data, **style))


def write_private_text(path: Path, text: str) -> None:
    """Replace the file in one step, readable only by its owner."""
    temporary = None
    try:
        _private_folder(path.parent)
        handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except OSError as error:
        raise StoreError(f"cannot write {path}: {error}") from error
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _account_to_json(account: Account) -> dict:
    extra_args = account.extra_args
    entry = {
        "tool": str(account.tool),
        "label": str(account.label),
        "home": str(account.home),
        # Only a tuple is converted: list("--x") would pass as three arguments.
        "extra_args": list(extra_args) if isinstance(extra_args, tuple) else extra_args,
        "identity": account.identity,
    }
    # Left out while it is not set, so the file stays as older versions wrote it.
    return entry if account.shell is None else {**entry, "shell": account.shell}


def _checked_entry(account: Account) -> dict:
    """The account as it is stored. Raises StoreError if it is not a valid one."""
    check_name(account.name)
    entry = _account_to_json(account)
    if not _valid_entry(account.name, entry):
        raise StoreError(
            f"invalid account {account.name!r}: check its tool, label, "
            "home (an absolute path), extra arguments, identity and shell"
        )
    return entry


def _account_from_json(name: str, raw: dict) -> Account:
    return Account(
        name=name,
        tool=Tool(raw["tool"]),
        label=Label(raw["label"]),
        home=Path(raw["home"]),
        extra_args=tuple(raw["extra_args"]),
        identity=raw["identity"],
        shell=raw.get("shell"),
    )


def _history(account: Account) -> History:
    """Raises HistoryUnreadable."""
    try:
        return prompt_history(account)
    except OSError as error:
        raise HistoryUnreadable(
            f"cannot read the prompt history of {account.name}, which says whose "
            f"its past sessions are, so nothing was changed: {error}"
        ) from error


def _history_file(folder: Path | str) -> str:
    """The file itself, as two folders can lead to one."""
    return os.path.realpath(Path(folder) / "history.jsonl")


def _histories(accounts: Iterable[Account]) -> dict[Account, History]:
    """Of the Claude accounts. Those that cannot be read are left out."""
    found = {}
    for account in accounts:
        if account.tool is Tool.CLAUDE:
            with suppress(HistoryUnreadable):
                found[account] = _history(account)
    return found


def _consent_key(session_id: str, account: Account) -> list:
    return [session_id, account.name, account.identity, account.label.value]


class Store:
    def __init__(self, home: Path):
        config = home / ".config" / "cerberus"
        self._state = home / ".local" / "state" / "cerberus"
        self._accounts_file = config / "accounts.json"
        self._pins_file = self._state / "pins.json"
        self._identities_file = self._state / "identities.json"
        self._past_uses_file = self._state / "past-uses.json"
        self._cached_accounts: tuple[tuple, dict] | None = None
        self._cached_identities: tuple[tuple, dict] | None = None
        self._parsed_uses: tuple[tuple, list[PastUse]] | None = None
        self._briefs_file = self._state / "briefs.json"
        self._cached_briefs: tuple[tuple, dict] | None = None
        self._consents_file = self._state / "consents.json"
        self._crossings_file = self._state / "crossings.jsonl"

    @property
    def state_folder(self) -> Path:
        return self._state

    @property
    def config_folder(self) -> Path:
        return self._accounts_file.parent

    def problems(self) -> list[str]:
        """What is wrong with each file that cannot be used."""
        found = []
        for read in (
            self._read_accounts,
            self._read_pins,
            self._read_identities,
            self._read_past_uses,
            self._read_consents,
            self._read_briefs,
        ):
            try:
                read()
            except StoreError as error:
                found.append(str(error))
        return found

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock = self._state / "lock"
        try:
            _private_folder(self._state)
            handle = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as error:
            raise StoreError(f"cannot lock {lock}: {error}") from error
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
            except OSError as error:
                raise StoreError(f"cannot lock {lock}: {error}") from error
            yield
        finally:
            os.close(handle)

    @staticmethod
    def _file_version(path: Path) -> tuple | None:
        try:
            info = path.stat()
            return (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    def _read_accounts(self) -> dict:
        version = self._file_version(self._accounts_file)
        if (
            version is not None
            and self._cached_accounts is not None
            and self._cached_accounts[0] == version
        ):
            return self._cached_accounts[1]
        defaults = {"accounts": {}, "default": None}
        data = _read(self._accounts_file, defaults, _valid_accounts)
        self._cached_accounts = None if version is None else (version, data)
        return data

    def _read_pins(self) -> dict:
        return _read(self._pins_file, {"pins": {}}, _valid_pins)

    def accounts(self) -> dict[str, Account]:
        raw = self._read_accounts()["accounts"]
        return {name: _account_from_json(name, raw[name]) for name in raw}

    def accounts_and_default(self) -> tuple[dict[str, Account], str | None]:
        """Both from one read of accounts.json."""
        data = self._read_accounts()
        raw = data["accounts"]
        accounts = {name: _account_from_json(name, raw[name]) for name in raw}
        return accounts, data["default"]

    def save_account(self, account: Account) -> None:
        entry = _checked_entry(account)
        with self._locked():
            self._keep_past([account])
            self._write_entries({account.name: entry})

    def _write_entries(self, entries: dict[str, dict], **others: str) -> None:
        """Under the lock: add or replace accounts, and set other keys."""
        data = self._read_accounts()
        accounts = {**data["accounts"], **entries}
        write_private(self._accounts_file, {**data, "accounts": accounts, **others})
        self._cached_accounts = None

    def add_account(self, account: Account, check: Callable[[], object]) -> bool:
        """Save a new account and label its login. True if it became the default,
        which only a personal one does by itself, and only if there is none.

        check runs under the lock and raises if the account may not be added.
        It may read the store, but not change it.
        """
        entry = _checked_entry(account)
        with self._locked():
            check()
            self._keep_past([account])
            no_default = self._read_accounts()["default"] is None
            chosen = no_default and account.label is Label.PERSONAL
            if account.identity is not None:
                self._write_identity(account.tool, account.identity, account.label)
            others = {"default": account.name} if chosen else {}
            self._write_entries({account.name: entry}, **others)
        return chosen

    def replace_account(self, old: Account, new: Account) -> bool:
        """Save new over old. False, changing nothing, if old is out of date."""
        entry = _checked_entry(new)
        with self._locked():
            if self.accounts().get(old.name) != old:
                return False
            self._keep_past([new])
            self._write_entries({old.name: entry})
        return True

    def record_login(self, account: Account, identity: str) -> bool:
        """Record an account's first login, labelling it if it has no label yet.

        False, changing nothing, if the account is out of date or the login is
        known under another label.
        """
        recorded = replace(account, identity=identity)
        entry = _checked_entry(recorded)
        with self._locked():
            known = self.identity_label(account.tool, identity)
            if known not in (Label.UNKNOWN, account.label):
                return False
            if self.accounts().get(account.name) != account:
                return False
            self._keep_past([recorded])
            if known is not account.label:
                self._write_identity(account.tool, identity, account.label)
            self._write_entries({account.name: entry})
        return True

    def label_login(
        self,
        tool: Tool,
        identity: str,
        label: Label,
        account: Account | None = None,
        check: Callable[[], object] = lambda: None,
    ) -> list[str]:
        """Label a login, every account recorded with it and its past sessions.
        Returns the names of the accounts.

        With an account, the login is recorded on it too, unless it is out of
        date, when nothing is changed.

        check runs under the lock and raises if the login may not be labelled.
        It may read the store, but not change it.
        """
        _check_identity(identity)
        with self._locked():
            check()
            accounts = self.accounts()
            if account and accounts.get(account.name) != account:
                raise StoreError(f"account {account.name} changed meanwhile: try again")
            owned = [
                replace(found, label=label, identity=identity)
                for found in accounts.values()
                if found == account
                or (found.tool is tool and found.identity == identity)
            ]
            corrected = (identity, label) if tool is Tool.CLAUDE else None
            self._keep_past(owned, corrected)
            self._write_identity(tool, identity, label)
            if not owned:
                return []
            try:
                self._write_entries({a.name: _checked_entry(a) for a in owned})
            except StoreError as error:
                raise StoreError(
                    f"the login is now labelled {label}, but no account was "
                    f"changed, so try again: {error}"
                ) from error
        return [found.name for found in owned]

    def _read_past_uses(self) -> dict:
        try:
            return _read(self._past_uses_file, {"uses": []}, _valid_past_uses)
        except StoreError as error:
            raise StoreError(
                f"{error}. It says whose past sessions are, where another login or "
                "none has taken over. Do not delete it: work sessions could then "
                "count as personal. Correct it, or put it back from a backup"
            ) from error

    def past_uses(self) -> Sequence[PastUse]:
        """What logins that have gone were prompted in. Parsed once per version."""
        version = self._file_version(self._past_uses_file)
        if (
            version is not None
            and self._parsed_uses is not None
            and self._parsed_uses[0] == version
        ):
            return self._parsed_uses[1]
        raw = self._read_past_uses()["uses"]
        parsed = [past_use.from_json(each) for each in raw]
        self._parsed_uses = None if version is None else (version, parsed)
        return parsed

    def _write_past_uses(self, uses: Iterable[PastUse]) -> None:
        """Under the lock."""
        raw = [past_use.to_json(use) for use in uses]
        write_private(self._past_uses_file, {**self._read_past_uses(), "uses": raw})
        self._parsed_uses = None

    def _keep_past(
        self, changed: Iterable[Account], corrected: tuple[str, Label] | None = None
    ) -> None:
        """Under the lock, before these accounts are saved: keep whose the past
        sessions are where another login takes over.

        corrected is a login and its new label, which is for its past too.
        Raises HistoryUnreadable, having changed nothing.
        """
        accounts, uses = self.accounts(), self.past_uses()
        now, found = past_use.now_ms(), []
        for account in changed:
            old = accounts.get(account.name)
            if old is None or old.home != account.home:
                found += self._arriving(account, accounts.values(), now)
            if old is not None and past_use.departs(old, account):
                found += past_use.leaving(old, _history(old), uses, now)
        kept = past_use.relabelled(uses, *corrected) if corrected else list(uses)
        if found or kept != uses:
            self._write_past_uses([*kept, *found])

    def _arriving(
        self, account: Account, accounts: Iterable[Account], now: int
    ) -> list[PastUse]:
        if account.tool is not Tool.CLAUDE or not os.path.isdir(account.home):
            return []
        history, uses = _history(account), self.past_uses()
        own = _history_file(account.home)
        others = _histories(
            other
            for other in accounts
            if other.name != account.name and _history_file(other.home) != own
        )
        folders = {use.folder for use in uses} - {str(account.home)}
        linked = {folder for folder in folders if _history_file(folder) == own}
        return past_use.arriving(account, history, uses, others, linked, now)

    def remove_account(
        self,
        name: str,
        *,
        without_history: bool = False,
        check: Callable[[Account], object] = lambda _account: None,
    ) -> None:
        """Its pins stay, so that no other account is used in those folders.

        So does the label of what a Claude account was prompted in. Raises
        HistoryUnreadable if that cannot be told, unless without_history.
        """
        with self._locked():
            data = self._read_accounts()
            consents = self._read_consents()
            if name not in data["accounts"]:
                raise StoreError(f"no account named {name!r}")
            account = _account_from_json(name, data["accounts"][name])
            check(account)
            if account.tool is Tool.CLAUDE and not without_history:
                now, uses = past_use.now_ms(), self.past_uses()
                found = past_use.leaving(account, _history(account), uses, now)
                if found:
                    self._write_past_uses([*uses, *found])
            kept_consents = [c for c in consents["consents"] if c[1] != name]
            accounts = {n: a for n, a in data["accounts"].items() if n != name}
            default = None if data["default"] == name else data["default"]
            # The account goes last: if a write fails, removal can be retried.
            write_private(self._consents_file, {**consents, "consents": kept_consents})
            write_private(
                self._accounts_file,
                {**data, "accounts": accounts, "default": default},
            )
            self._cached_accounts = None

    def default(self) -> str | None:
        return self._read_accounts()["default"]

    def set_default(
        self, name: str, check: Callable[[], object] = lambda: None
    ) -> None:
        check_name(name)
        with self._locked():
            check()
            data = self._read_accounts()
            write_private(self._accounts_file, {**data, "default": name})
            self._cached_accounts = None

    def pin(
        self, folder: Path, name: str, check: Callable[[], object] = lambda: None
    ) -> None:
        check_name(name)
        with self._locked():
            check()
            data = self._read_pins()
            pins = {**data["pins"], str(folder.resolve()): name}
            write_private(self._pins_file, {**data, "pins": pins})

    def unpin(self, folder: Path, check: Callable[[], object] = lambda: None) -> bool:
        key = str(folder.resolve())
        with self._locked():
            check()
            data = self._read_pins()
            if key not in data["pins"]:
                return False
            pins = {f: n for f, n in data["pins"].items() if f != key}
            write_private(self._pins_file, {**data, "pins": pins})
        return True

    def pin_for(self, folder: Path) -> tuple[Path, str] | None:
        pins = self._read_pins()["pins"]
        resolved = folder.resolve()
        for candidate in (resolved, *resolved.parents):
            if str(candidate) in pins:
                return candidate, pins[str(candidate)]
        return None

    def folders_pinned_to(self, name: str) -> list[Path]:
        pins = self._read_pins()["pins"]
        return sorted(Path(folder) for folder, pinned in pins.items() if pinned == name)

    def _read_identities(self) -> dict:
        version = self._file_version(self._identities_file)
        if (
            version is not None
            and self._cached_identities is not None
            and self._cached_identities[0] == version
        ):
            return self._cached_identities[1]
        data = _read(self._identities_file, {"labels": {}}, _valid_identities)
        self._cached_identities = None if version is None else (version, data)
        return data

    def identity_label(self, tool: Tool, identity: str) -> Label:
        labels = self._read_identities()["labels"].get(tool.value, {})
        return Label(labels.get(identity, Label.UNKNOWN))

    def identities(self, tool: Tool) -> frozenset[str]:
        """Every login of the tool that has been given a label."""
        return frozenset(self._read_identities()["labels"].get(tool.value, {}))

    def set_identity_label(self, tool: Tool, identity: str, label: Label) -> None:
        _check_identity(identity)
        with self._locked():
            self._write_identity(tool, identity, label)

    def _write_identity(self, tool: Tool, identity: str, label: Label) -> None:
        """Under the lock."""
        data = self._read_identities()
        known = data["labels"].get(tool.value, {})
        labels = {**data["labels"], tool.value: {**known, identity: label.value}}
        write_private(self._identities_file, {**data, "labels": labels})
        self._cached_identities = None

    def _read_consents(self) -> dict:
        return _read(self._consents_file, {"consents": []}, _valid_consents)

    def has_consent(self, session_id: str, account: Account) -> bool:
        if account.identity == "":
            return False
        key = _consent_key(session_id, account)
        return key in self._read_consents()["consents"]

    def add_consent(self, session_id: str, account: Account) -> None:
        _check_identity(account.identity)
        key = _consent_key(session_id, account)
        with self._locked():
            data = self._read_consents()
            if key in data["consents"]:
                return
            consents = [*data["consents"], key]
            write_private(self._consents_file, {**data, "consents": consents})

    def _read_briefs(self) -> dict:
        version = self._file_version(self._briefs_file)
        if (
            version is not None
            and self._cached_briefs is not None
            and self._cached_briefs[0] == version
        ):
            return self._cached_briefs[1]
        try:
            data = _read(self._briefs_file, {"briefs": {}}, _valid_briefs)
        except StoreError as error:
            raise StoreError(
                f"{error}. It says whether the sessions started from briefs are work "
                "or personal. Do not delete it: their labels depend on it. Correct "
                "it, or put it back from a backup"
            ) from error
        self._cached_briefs = None if version is None else (version, data)
        return data

    def issued_label(self, brief_id: str) -> Label | None:
        """The label that a brief was issued with. None if it never was."""
        issued = self._read_briefs()["briefs"].get(brief_id)
        return Label(issued["label"]) if issued else None

    def brief_count(self) -> int:
        """How many were ever issued. Raises StoreError if that cannot be told."""
        return len(self._read_briefs()["briefs"])

    def record_brief(
        self, brief_id: str, label: Label, kind: str, source: Session
    ) -> None:
        """The label for good, as the sessions started from it keep its marker.

        Raises BriefIdTaken if the ID was issued before.
        """
        entry = {
            "label": str(label),
            "kind": kind,
            "made": past_use.now_ms(),
            "tool": str(source.tool),
            "session": source.id,
        }
        if not _is_issued_brief(brief_id, entry):
            raise StoreError(f"invalid brief {brief_id!r}: nothing is saved")
        with self._locked():
            data = self._read_briefs()
            if brief_id in data["briefs"]:
                raise BriefIdTaken(f"a brief {brief_id} was already issued")
            briefs = {**data["briefs"], brief_id: entry}
            write_private(self._briefs_file, {**data, "briefs": briefs})
            self._cached_briefs = None

    def briefs_made(self) -> dict[str, float]:
        """When each brief was made, in epoch seconds, but for those of which only
        the label is left. Raises StoreError."""
        briefs = self._read_briefs()["briefs"]
        return {k: raw["made"] / 1000 for k, raw in briefs.items() if "made" in raw}

    def keep_only_labels(self, brief_ids: Iterable[str]) -> None:
        """Of briefs that are deleted. The sessions started from them still need it."""
        gone = set(brief_ids)
        if not gone:
            return
        with self._locked():
            data = self._read_briefs()
            briefs = {
                brief_id: {"label": raw["label"]} if brief_id in gone else raw
                for brief_id, raw in data["briefs"].items()
            }
            if briefs != data["briefs"]:
                write_private(self._briefs_file, {**data, "briefs": briefs})
                self._cached_briefs = None

    def log_crossing(self, **fields: str) -> None:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        line = json.dumps({"time": now, **fields, "version": _VERSION}) + "\n"
        with self._locked():
            try:
                handle = os.open(
                    self._crossings_file,
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT,
                    0o600,
                )
                with os.fdopen(handle, "a", encoding="utf-8") as file:
                    file.write(line)
                    file.flush()
                    os.fsync(file.fileno())
            except OSError as error:
                raise StoreError(
                    f"cannot write {self._crossings_file}: {error}"
                ) from error
