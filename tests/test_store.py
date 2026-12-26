import errno
import json
from dataclasses import replace
from pathlib import Path

import pytest

from cerberus import store as store_module
from cerberus.models import Account, Label, Tool
from cerberus.store import Store, StoreError


def test_account_round_trips(store, home):
    a = Account(
        "claude-work", Tool.CLAUDE, Label.WORK, home / ".claude-work", ("--x",), "id-1"
    )
    store.save_account(a)
    assert Store(home).accounts() == {"claude-work": a}


def test_files_are_private(store, home):
    store.set_default("x")
    f = home / ".config/cerberus/accounts.json"
    assert f.stat().st_mode & 0o777 == 0o600
    assert f.parent.stat().st_mode & 0o777 == 0o700


def test_state_files_are_private(store, home):
    store.pin(home, "a")
    store.log_crossing(source="a", destination="b")
    state = home / ".local/state/cerberus"
    assert state.stat().st_mode & 0o777 == 0o700
    assert {f.stat().st_mode & 0o777 for f in state.iterdir()} == {0o600}


def test_corrupt_file_is_reported_and_kept(store, home):
    f = home / ".config/cerberus/accounts.json"
    f.parent.mkdir(parents=True)
    f.write_text("{oops")
    with pytest.raises(StoreError, match="accounts.json"):
        store.set_default("x")
    assert f.read_text() == "{oops"


@pytest.mark.parametrize(
    "content",
    [
        '{"version": 2}',
        '{"accounts": {}}',
        "[]",
        '{"version": 1, "accounts": []}',
        '{"version": 1, "accounts": {"a": {"tool": "nope"}}}',
    ],
)
def test_unusable_file_is_reported_and_kept(store, home, content):
    f = home / ".config/cerberus/accounts.json"
    f.parent.mkdir(parents=True)
    f.write_text(content)
    with pytest.raises(StoreError, match="accounts.json"):
        store.accounts()
    assert f.read_text() == content


def test_write_failure_is_reported(store, home):
    (home / ".config").write_text("not a folder")
    with pytest.raises(StoreError, match="cerberus"):
        store.set_default("x")


def test_every_json_file_is_versioned(store, home, account):
    store.save_account(account)
    store.pin(home, "claude-work")
    store.set_identity_label(Tool.CLAUDE, "id-1", Label.WORK)
    store.add_consent("s1", account)
    files = list(home.glob(".config/cerberus/*.json"))
    files += home.glob(".local/state/cerberus/*.json")
    assert len(files) == 4
    assert all(json.loads(f.read_text())["version"] == 1 for f in files)


def test_default_is_remembered(store, home):
    assert store.default() is None
    store.set_default("a")
    assert Store(home).default() == "a"


def test_nearest_pin_wins_through_symlink(store, tmp_path):
    (tmp_path / "r/sub/deep").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "r/sub")
    store.pin(tmp_path / "r", "a")
    store.pin(tmp_path / "r/sub", "b")
    expected = ((tmp_path / "r/sub").resolve(), "b")
    assert store.pin_for(tmp_path / "link/deep") == expected


def test_unpin_says_whether_there_was_a_pin(store, tmp_path):
    store.pin(tmp_path, "a")
    assert store.unpin(tmp_path)
    assert not store.unpin(tmp_path)
    assert store.pin_for(tmp_path) is None


def test_removing_account_drops_default_but_keeps_pins(store, home, account):
    account.home.mkdir()
    other = replace(account, name="other")
    store.save_account(account)
    store.save_account(other)
    store.set_default(account.name)
    (home / "a").mkdir()
    (home / "b").mkdir()
    store.pin(home / "a", account.name)
    store.pin(home / "b", other.name)
    store.remove_account(account.name)
    assert store.accounts() == {"other": other}
    assert store.default() is None
    assert store.pin_for(home / "a") == ((home / "a").resolve(), account.name)
    assert store.pin_for(home / "b") == ((home / "b").resolve(), "other")
    assert store.folders_pinned_to(account.name) == [(home / "a").resolve()]


def test_labelling_a_login_reaches_its_accounts_under_one_lock(
    store, account, monkeypatch
):
    twin = replace(account, name="twin")
    stranger = replace(account, name="stranger", identity="id-9")
    for saved in (account, twin, stranger):
        store.save_account(saved)
    locks, real = [], Store._locked
    monkeypatch.setattr(Store, "_locked", lambda self: locks.append(1) or real(self))
    changed = store.label_login(Tool.CLAUDE, "id-1", Label.PERSONAL)
    assert changed == [account.name, "twin"] and len(locks) == 1
    assert store.identity_label(Tool.CLAUDE, "id-1") is Label.PERSONAL
    labels = {name: a.label for name, a in store.accounts().items()}
    assert labels["twin"] is labels[account.name] is Label.PERSONAL
    assert labels["stranger"] is Label.WORK


def test_a_login_is_recorded_only_on_an_unchanged_account(store, account):
    new = replace(account, identity=None)
    store.save_account(replace(new, label=Label.PERSONAL))
    assert not store.record_login(new, "id-7")
    assert store.accounts()[new.name].identity is None
    assert store.identity_label(Tool.CLAUDE, "id-7") is Label.UNKNOWN
    store.save_account(new)
    assert store.record_login(new, "id-7")
    assert store.accounts()[new.name] == replace(new, identity="id-7")
    assert store.identity_label(Tool.CLAUDE, "id-7") is Label.WORK


def test_a_login_known_under_another_label_is_not_recorded(store, account):
    new = replace(account, identity=None)
    store.save_account(new)
    store.set_identity_label(Tool.CLAUDE, "id-7", Label.PERSONAL)
    assert not store.record_login(new, "id-7")
    assert store.accounts()[new.name] == new
    assert store.identity_label(Tool.CLAUDE, "id-7") is Label.PERSONAL


def test_removing_unknown_account_is_an_error(store):
    with pytest.raises(StoreError, match="nobody"):
        store.remove_account("nobody")


def test_unseen_identity_is_unknown(store):
    assert store.identity_label(Tool.CLAUDE, "id-1") is Label.UNKNOWN


def test_identity_label_is_per_tool(store, home):
    store.set_identity_label(Tool.CLAUDE, "id-1", Label.WORK)
    assert Store(home).identity_label(Tool.CLAUDE, "id-1") is Label.WORK
    assert store.identity_label(Tool.CODEX, "id-1") is Label.UNKNOWN


@pytest.mark.parametrize("name", ["", "-a", "A", "a b", "a/b", "../a", "a\n"])
def test_name_must_be_simple(store, account, home, name):
    with pytest.raises(StoreError):
        store.save_account(replace(account, name=name))
    with pytest.raises(StoreError):
        store.set_default(name)
    with pytest.raises(StoreError):
        store.pin(home, name)
    assert store.accounts() == {}


def test_consent_is_lost_when_identity_changes(store, account):
    store.add_consent("s1", account)
    assert store.has_consent("s1", account)
    assert not store.has_consent("s1", replace(account, identity="other"))


def test_consent_is_per_session_and_account(store, account):
    store.add_consent("s1", account)
    assert not store.has_consent("s2", account)
    assert not store.has_consent("s1", replace(account, name="other"))


def test_crossings_are_appended(store, home):
    store.log_crossing(source="a", destination="b")
    store.log_crossing(source="b", destination="a")
    log = home / ".local/state/cerberus/crossings.jsonl"
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    assert [line["source"] for line in lines] == ["a", "b"]
    assert all(line["version"] == 1 and line["time"] for line in lines)


def test_consent_is_lost_when_label_changes(store, account):
    store.add_consent("s1", account)
    assert not store.has_consent("s1", replace(account, label=Label.PERSONAL))


def test_removing_account_drops_consents(store, account):
    account.home.mkdir()
    other = replace(account, name="other")
    store.save_account(account)
    store.add_consent("s1", account)
    store.add_consent("s1", other)
    store.remove_account(account.name)
    store.save_account(account)
    assert not store.has_consent("s1", account)
    assert store.has_consent("s1", other)


_ACCOUNT = Account("a", Tool.CLAUDE, Label.WORK, Path("/h"))
_PINS = ".local/state/cerberus/pins.json"
_CONSENTS = ".local/state/cerberus/consents.json"
_IDENTITIES = ".local/state/cerberus/identities.json"
_ACCOUNTS = ".config/cerberus/accounts.json"
_ENTRY = {
    "tool": "claude",
    "label": "work",
    "home": "/h",
    "extra_args": [],
    "identity": None,
}


def _bad_entry(name="a", **changes):
    return f'"accounts": {json.dumps({name: {**_ENTRY, **changes}})}'


_USES = {
    _PINS: (
        lambda s, home: s.pin_for(home),
        lambda s, home: s.pin(home, "a"),
        lambda s, home: s.unpin(home),
        lambda s, home: s.folders_pinned_to("a"),
    ),
    _CONSENTS: (
        lambda s, home: s.has_consent("s1", _ACCOUNT),
        lambda s, home: s.add_consent("s1", _ACCOUNT),
        lambda s, home: s.remove_account("a"),
    ),
    _IDENTITIES: (
        lambda s, home: s.identity_label(Tool.CLAUDE, "id-1"),
        lambda s, home: s.set_identity_label(Tool.CLAUDE, "id-1", Label.WORK),
    ),
    _ACCOUNTS: (
        lambda s, home: s.default(),
        lambda s, home: s.accounts(),
        lambda s, home: s.save_account(replace(_ACCOUNT, home=home)),
        lambda s, home: s.set_default("a"),
        lambda s, home: s.remove_account("a"),
    ),
}


@pytest.mark.parametrize(
    ("file", "values"),
    [
        (_PINS, '"pins": []'),
        (_PINS, '"pins": {"/x": 3}'),
        (_CONSENTS, '"consents": {}'),
        (_CONSENTS, '"consents": ["s1"]'),
        (_CONSENTS, '"consents": [["s1", "a", null]]'),
        (_CONSENTS, '"consents": [["s1", "a", 3, "work"]]'),
        (_IDENTITIES, '"labels": []'),
        (_IDENTITIES, '"labels": {"claude": "work"}'),
        (_IDENTITIES, '"labels": {"claude": {"id-1": 3}}'),
        (_IDENTITIES, '"labels": {"claude": {"id-1": "boss"}}'),
        (_ACCOUNTS, '"default": 3'),
        (_ACCOUNTS, '"default": ["a"]'),
        (_ACCOUNTS, '"accounts": {"a": "claude"}'),
        (_ACCOUNTS, '"accounts": {"a": {"tool": "claude"}}'),
        (_ACCOUNTS, _bad_entry(name="../x")),
        (_ACCOUNTS, _bad_entry(tool="nope")),
        (_ACCOUNTS, _bad_entry(label="boss")),
        (_ACCOUNTS, _bad_entry(home="")),
        (_ACCOUNTS, _bad_entry(home="rel/path")),
        (_ACCOUNTS, _bad_entry(home=3)),
        (_ACCOUNTS, _bad_entry(extra_args="--x")),
        (_ACCOUNTS, _bad_entry(extra_args=[3])),
        (_ACCOUNTS, _bad_entry(identity=3)),
        (_ACCOUNTS, _bad_entry(identity="")),
        (_ACCOUNTS, _bad_entry(home="/a\0b")),
        (_ACCOUNTS, _bad_entry(home="/a\ud800b")),
        (_ACCOUNTS, _bad_entry(extra_args=["a\0b"])),
    ],
)
def test_wrong_value_type_is_reported_and_kept(store, home, file, values):
    store.save_account(replace(_ACCOUNT, home=home))
    f = home / file
    f.parent.mkdir(parents=True, exist_ok=True)
    content = f'{{"version": 1, {values}}}'
    f.write_text(content)
    for use in _USES[file]:
        with pytest.raises(StoreError, match=f.name):
            use(store, home)
    assert f.read_text() == content


@pytest.mark.parametrize(
    "changes",
    [
        {"tool": "nope"},
        {"label": "boss"},
        {"home": Path("")},
        {"home": Path("rel/path")},
        {"extra_args": "--x"},
        {"extra_args": (3,)},
        {"identity": 3},
        {"identity": ""},
        {"home": Path("/a\0b")},
    ],
)
def test_save_rejects_invalid_account(store, account, home, changes):
    store.save_account(account)
    f = home / ".config/cerberus/accounts.json"
    before = f.read_bytes()
    with pytest.raises(StoreError, match="claude-work"):
        store.save_account(replace(account, **changes))
    assert f.read_bytes() == before


def test_an_invalid_account_is_named(store, home):
    file = home / _ACCOUNTS
    file.parent.mkdir(parents=True)
    good, bad = json.dumps(_ENTRY), json.dumps({**_ENTRY, "label": "boss"})
    file.write_text(f'{{"version": 1, "accounts": {{"good": {good}, "bad": {bad}}}}}')
    with pytest.raises(StoreError, match="account 'bad'"):
        store.accounts()


@pytest.mark.parametrize("file", [_PINS, _CONSENTS, _IDENTITIES, _ACCOUNTS])
def test_deep_nesting_is_reported(store, home, file):
    path = home / file
    path.parent.mkdir(parents=True)
    path.write_text("[" * 200_000)
    with pytest.raises(StoreError, match=path.name):
        _USES[file][0](store, home)


def test_a_lock_that_fails_is_reported(store, account, monkeypatch):
    def fail(*_args):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(store_module.fcntl, "flock", fail)
    with pytest.raises(StoreError, match="cannot lock .*No locks available"):
        store.save_account(account)


def test_unidentified_login_gets_no_label(store, home):
    store.set_identity_label(Tool.CODEX, "id-1", Label.WORK)
    file = home / ".local/state/cerberus/identities.json"
    before = file.read_bytes()

    with pytest.raises(StoreError, match="identity"):
        store.set_identity_label(Tool.CODEX, "", Label.WORK)
    assert file.read_bytes() == before


def test_unidentified_login_gets_no_consent(store, home, account):
    unidentified = replace(account, identity="")
    store.add_consent("s1", account)
    file = home / _CONSENTS
    before = file.read_bytes()

    with pytest.raises(StoreError, match="identity"):
        store.add_consent("s1", unidentified)
    assert file.read_bytes() == before


def test_stored_consent_of_an_unidentified_login_does_not_count(store, home, account):
    store.add_consent("s1", account)
    file = home / _CONSENTS
    file.write_text(file.read_text().replace('"id-1"', '""'))

    assert not store.has_consent("s1", replace(account, identity=""))
