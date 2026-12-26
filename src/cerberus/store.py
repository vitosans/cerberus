"""Accounts, pins, identity labels, consents and the crossing log.

Every change is made under one lock and written by atomic replace, so readers
need no lock. A file that cannot be understood is reported and left alone.
"""

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from cerberus.models import Account, Label, Tool

_VERSION = 1
_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


class StoreError(Exception):
    """A stored file or a requested change cannot be used."""


def check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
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
        and isinstance(extra_args, list)
        and all(isinstance(arg, str) for arg in extra_args)
        and "identity" in raw
        and isinstance(raw["identity"], str | None)
        and raw["identity"] != ""
    )


def _valid_accounts(data: dict) -> bool:
    accounts, default = data["accounts"], data["default"]
    return (
        isinstance(accounts, dict)
        and all(_valid_entry(name, raw) for name, raw in accounts.items())
        and isinstance(default, str | None)
    )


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


def _read(path: Path, defaults: dict, is_valid: Callable[[dict], bool]) -> dict:
    """Return the file's content, with defaults for missing keys."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": _VERSION, **defaults}
    except (OSError, ValueError) as error:
        raise StoreError(f"cannot read {path}: {error}") from error
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, int):
        raise StoreError(f"cannot read {path}: not a Cerberus file")
    if version > _VERSION:
        raise StoreError(f"cannot read {path}: written by a newer Cerberus")
    merged = {**defaults, **data}
    if not is_valid(merged):
        raise StoreError(f"cannot read {path}: it holds an invalid value")
    return merged


def write_private(path: Path, data: dict) -> None:
    """Replace the file in one step, readable only by its owner."""
    temporary = None
    try:
        _private_folder(path.parent)
        handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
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
    return {
        "tool": str(account.tool),
        "label": str(account.label),
        "home": str(account.home),
        # Only a tuple is converted: list("--x") would pass as three arguments.
        "extra_args": list(extra_args) if isinstance(extra_args, tuple) else extra_args,
        "identity": account.identity,
    }


def _checked_entry(account: Account) -> dict:
    """The account as it is stored. Raises StoreError if it is not a valid one."""
    check_name(account.name)
    entry = _account_to_json(account)
    if not _valid_entry(account.name, entry):
        raise StoreError(
            f"invalid account {account.name!r}: check its tool, label, "
            "home (an absolute path), extra arguments and identity"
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
    )


def _consent_key(session_id: str, account: Account) -> list:
    return [session_id, account.name, account.identity, account.label.value]


class Store:
    def __init__(self, home: Path):
        config = home / ".config" / "cerberus"
        self._state = home / ".local" / "state" / "cerberus"
        self._accounts_file = config / "accounts.json"
        self._pins_file = self._state / "pins.json"
        self._identities_file = self._state / "identities.json"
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
            self._read_consents,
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
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            os.close(handle)

    def _read_accounts(self) -> dict:
        defaults = {"accounts": {}, "default": None}
        return _read(self._accounts_file, defaults, _valid_accounts)

    def _read_pins(self) -> dict:
        return _read(self._pins_file, {"pins": {}}, _valid_pins)

    def accounts(self) -> dict[str, Account]:
        raw = self._read_accounts()["accounts"]
        return {name: _account_from_json(name, raw[name]) for name in raw}

    def save_account(self, account: Account) -> None:
        entry = _checked_entry(account)
        with self._locked():
            self._write_entries({account.name: entry})

    def _write_entries(self, entries: dict[str, dict], **others: str) -> None:
        """Under the lock: add or replace accounts, and set other keys."""
        data = self._read_accounts()
        accounts = {**data["accounts"], **entries}
        write_private(self._accounts_file, {**data, "accounts": accounts, **others})

    def add_account(self, account: Account, check: Callable[[], object]) -> bool:
        """Save a new account and label its login. True if it is the first one,
        which becomes the default.

        check runs under the lock and raises if the account may not be added.
        It may read the store, but not change it.
        """
        entry = _checked_entry(account)
        with self._locked():
            check()
            first = not self._read_accounts()["accounts"]
            if account.identity is not None:
                self._write_identity(account.tool, account.identity, account.label)
            others = {"default": account.name} if first else {}
            self._write_entries({account.name: entry}, **others)
        return first

    def replace_account(self, old: Account, new: Account) -> bool:
        """Save new over old. False, changing nothing, if old is out of date."""
        entry = _checked_entry(new)
        with self._locked():
            if self.accounts().get(old.name) != old:
                return False
            self._write_entries({old.name: entry})
        return True

    def record_login(self, account: Account, identity: str) -> bool:
        """Record an account's first login, labelling it if it has no label yet.

        False, changing nothing, if the account is out of date or the login is
        known under another label.
        """
        entry = _checked_entry(replace(account, identity=identity))
        with self._locked():
            known = self.identity_label(account.tool, identity)
            if known not in (Label.UNKNOWN, account.label):
                return False
            if self.accounts().get(account.name) != account:
                return False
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
        """Label a login and every account recorded with it. Returns their names.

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

    def remove_account(self, name: str) -> None:
        """Its pins stay, so that no other account is used in those folders."""
        with self._locked():
            data = self._read_accounts()
            consents = self._read_consents()
            if name not in data["accounts"]:
                raise StoreError(f"no account named {name!r}")
            kept_consents = [c for c in consents["consents"] if c[1] != name]
            accounts = {n: a for n, a in data["accounts"].items() if n != name}
            default = None if data["default"] == name else data["default"]
            # The account goes last: if a write fails, removal can be retried.
            write_private(self._consents_file, {**consents, "consents": kept_consents})
            write_private(
                self._accounts_file,
                {**data, "accounts": accounts, "default": default},
            )

    def default(self) -> str | None:
        return self._read_accounts()["default"]

    def set_default(self, name: str) -> None:
        check_name(name)
        with self._locked():
            data = self._read_accounts()
            write_private(self._accounts_file, {**data, "default": name})

    def pin(self, folder: Path, name: str) -> None:
        check_name(name)
        with self._locked():
            data = self._read_pins()
            pins = {**data["pins"], str(folder.resolve()): name}
            write_private(self._pins_file, {**data, "pins": pins})

    def unpin(self, folder: Path) -> bool:
        key = str(folder.resolve())
        with self._locked():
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
        return _read(self._identities_file, {"labels": {}}, _valid_identities)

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
