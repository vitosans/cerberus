"""Accounts, pins, identity labels, consents and the crossing log.

Every change is made under one lock and written by atomic replace, so readers
need no lock. A file that cannot be understood is reported and left alone.
"""

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cerberus.models import Account, Label, Tool

_VERSION = 1
_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


class StoreError(Exception):
    """A stored file or a requested change cannot be used."""


def _check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise StoreError(
            f"invalid account name {name!r}: use a-z, 0-9 and '-', "
            "starting with a letter or digit"
        )


def _private_folder(folder: Path) -> None:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)


def _read(path: Path, defaults: dict) -> dict:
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
    for key, default in defaults.items():
        if default is not None and not isinstance(
            data.get(key, default), type(default)
        ):
            raise StoreError(f"cannot read {path}: unexpected {key!r}")
    return {**defaults, **data}


def _write(path: Path, data: dict) -> None:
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
    return {
        "tool": account.tool.value,
        "label": account.label.value,
        "home": str(account.home),
        "extra_args": list(account.extra_args),
        "identity": account.identity,
    }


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
    return [session_id, account.name, account.identity]


class Store:
    def __init__(self, home: Path):
        config = home / ".config" / "cerberus"
        self._state = home / ".local" / "state" / "cerberus"
        self._accounts_file = config / "accounts.json"
        self._pins_file = self._state / "pins.json"
        self._identities_file = self._state / "identities.json"
        self._consents_file = self._state / "consents.json"
        self._crossings_file = self._state / "crossings.jsonl"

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
        return _read(self._accounts_file, {"accounts": {}, "default": None})

    def _read_pins(self) -> dict:
        return _read(self._pins_file, {"pins": {}})

    def accounts(self) -> dict[str, Account]:
        raw = self._read_accounts()["accounts"]
        try:
            return {name: _account_from_json(name, raw[name]) for name in raw}
        except (KeyError, TypeError, ValueError) as error:
            raise StoreError(
                f"cannot read {self._accounts_file}: bad account ({error!r})"
            ) from error

    def save_account(self, account: Account) -> None:
        _check_name(account.name)
        with self._locked():
            data = self._read_accounts()
            entry = {account.name: _account_to_json(account)}
            accounts = {**data["accounts"], **entry}
            _write(self._accounts_file, {**data, "accounts": accounts})

    def remove_account(self, name: str) -> None:
        with self._locked():
            data = self._read_accounts()
            pins = self._read_pins()
            if name not in data["accounts"]:
                raise StoreError(f"no account named {name!r}")
            kept_pins = {f: n for f, n in pins["pins"].items() if n != name}
            accounts = {n: a for n, a in data["accounts"].items() if n != name}
            default = None if data["default"] == name else data["default"]
            # Pins first: if the second write fails, removal can be retried.
            _write(self._pins_file, {**pins, "pins": kept_pins})
            _write(
                self._accounts_file,
                {**data, "accounts": accounts, "default": default},
            )

    def default(self) -> str | None:
        return self._read_accounts()["default"]

    def set_default(self, name: str) -> None:
        _check_name(name)
        with self._locked():
            data = self._read_accounts()
            _write(self._accounts_file, {**data, "default": name})

    def pin(self, folder: Path, name: str) -> None:
        _check_name(name)
        with self._locked():
            data = self._read_pins()
            pins = {**data["pins"], str(folder.resolve()): name}
            _write(self._pins_file, {**data, "pins": pins})

    def unpin(self, folder: Path) -> bool:
        key = str(folder.resolve())
        with self._locked():
            data = self._read_pins()
            if key not in data["pins"]:
                return False
            pins = {f: n for f, n in data["pins"].items() if f != key}
            _write(self._pins_file, {**data, "pins": pins})
        return True

    def pin_for(self, folder: Path) -> tuple[Path, str] | None:
        pins = self._read_pins()["pins"]
        resolved = folder.resolve()
        for candidate in (resolved, *resolved.parents):
            if str(candidate) in pins:
                return candidate, pins[str(candidate)]
        return None

    def _read_identities(self) -> dict:
        return _read(self._identities_file, {"labels": {}})

    def _labels_for(self, data: dict, tool: Tool) -> dict:
        labels = data["labels"].get(tool.value, {})
        if not isinstance(labels, dict):
            raise StoreError(
                f"cannot read {self._identities_file}: unexpected {tool.value!r}"
            )
        return labels

    def identity_label(self, tool: Tool, identity: str) -> Label:
        labels = self._labels_for(self._read_identities(), tool)
        try:
            return Label(labels.get(identity, Label.UNKNOWN))
        except ValueError as error:
            raise StoreError(
                f"cannot read {self._identities_file}: bad label ({error})"
            ) from error

    def set_identity_label(self, tool: Tool, identity: str, label: Label) -> None:
        with self._locked():
            data = self._read_identities()
            known = self._labels_for(data, tool)
            labels = {**data["labels"], tool.value: {**known, identity: label.value}}
            _write(self._identities_file, {**data, "labels": labels})

    def _read_consents(self) -> dict:
        return _read(self._consents_file, {"consents": []})

    def has_consent(self, session_id: str, account: Account) -> bool:
        key = _consent_key(session_id, account)
        return key in self._read_consents()["consents"]

    def add_consent(self, session_id: str, account: Account) -> None:
        key = _consent_key(session_id, account)
        with self._locked():
            data = self._read_consents()
            if key in data["consents"]:
                return
            consents = [*data["consents"], key]
            _write(self._consents_file, {**data, "consents": consents})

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
