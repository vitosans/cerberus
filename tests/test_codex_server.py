import json
import os
import signal
import threading
import time
from dataclasses import replace

import pytest
from fakes import (
    CODEX_LIMITS,
    codex_meta,
    codex_server,
    codex_sign_in,
    codex_starts,
    fake_tool,
    write_records,
)

from cerberus.adapters import build_env
from cerberus.adapters.codex import CodexAdapter
from cerberus.adapters.codex_server import Answer, ServerError, ask
from cerberus.models import Account, Label, Tool

LAST = "account/rateLimits/read"
NOISE = (
    "say(method='account/updated', params={'accountId': 'wrong'});"
    "say(id=99, result={'account': None, 'accountId': 'wrong'});"
    "say(id=request.get('id'), method='ask/you', params={});"
    "say(id=True, result={'account': None, 'accountId': 'wrong'})"
)
STAYS = """
import signal, subprocess
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen(['/bin/sleep', '20'])
with open(os.path.join(folder, 'pids'), 'w') as file:
    file.write(f'{os.getpid()} {child.pid}')
"""


@pytest.fixture
def codex(home, monkeypatch):
    fake_tool(home, "codex", codex_server(home))
    monkeypatch.setenv("PATH", str(home / "bin"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    account = Account("codex", Tool.CODEX, Label.WORK, home / ".codex-work")
    codex_sign_in(account.home, "acct-a")
    return account


def _ask(account, timeout=5):
    env, _ = build_env(CodexAdapter(), account, os.environ)
    return ask(account, env, timeout)


def _runs(pid):
    try:
        with open(f"/proc/{pid}/stat") as file:
            return file.read().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def _assert_ended(account):
    pids = [int(pid) for pid in (account.home / "pids").read_text().split()]
    deadline = time.monotonic() + 2
    while any(map(_runs, pids)) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not any(map(_runs, pids))


def test_the_requests_are_exactly_these(home, codex):
    assert _ask(codex) == Answer(True, "acct-a", CODEX_LIMITS)

    lines = (home / "codex.requests").read_text().splitlines()
    client = {"clientInfo": {"name": "local-cli", "version": "0"}}
    assert [json.loads(line) for line in lines] == [
        {"id": 1, "method": "initialize", "params": client},
        {"method": "initialized"},
        {"id": 2, "method": "account/read", "params": {"refreshToken": False}},
        {"id": 3, "method": "account/rateLimits/read", "params": {}},
    ]


def test_runs_with_the_accounts_environment(home, codex, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "invented")

    assert CodexAdapter().identity(codex) == "acct-a"

    call = json.loads((home / "codex.json").read_text())
    assert call["args"] == ["app-server"]
    assert call["env"]["CODEX_HOME"] == str(codex.home)
    assert "OPENAI_API_KEY" not in call["env"]
    assert call["cwd"] == str(home / ".local/state/cerberus/usage-cwd")


def test_an_environment_of_another_account_is_refused(home, codex):
    other = replace(codex, home=home / ".codex")

    for account, env in ((codex, {}), (other, {"CODEX_HOME": str(codex.home)})):
        with pytest.raises(ServerError):
            ask(account, {**os.environ, **env})
    assert codex_starts(home) == []


def test_signed_out(codex):
    (codex.home / "fake-login.json").unlink()

    assert _ask(codex) == Answer(False, None, None)
    assert CodexAdapter().identity(codex) is None


def test_the_newest_session_does_not_say_who_is_signed_in(codex):
    folder = codex.home / "sessions" / "2026" / "12" / "25"
    name = "rollout-2026-12-25T10-00-00-c1.jsonl"
    write_records(folder / name, codex_meta(owner="acct-old"))
    assert CodexAdapter().identity(codex) == "acct-a"

    (codex.home / "fake-login.json").unlink()
    assert CodexAdapter().identity(codex) is None

    codex_sign_in(codex.home, "acct-a", on={"initialize": "sys.exit(1)"})
    assert CodexAdapter().identity(codex) == ""


@pytest.mark.parametrize("kind", ["apiKey", "somethingNew", None])
def test_other_kinds_of_login_name_nobody(codex, kind):
    codex_sign_in(codex.home, "acct-a", kind=kind)

    assert _ask(codex) == Answer(True, None, None)
    assert CodexAdapter().identity(codex) == ""


@pytest.mark.parametrize("identity", [None, "", 7])
def test_a_login_without_an_account_id_is_unreadable(codex, identity):
    codex_sign_in(codex.home, identity)

    assert CodexAdapter().identity(codex) == ""


def test_other_messages_are_ignored(codex):
    methods = ("initialize", "account/read", LAST)
    codex_sign_in(codex.home, "acct-a", on=dict.fromkeys(methods, NOISE))

    assert _ask(codex).account_id == "acct-a"


@pytest.mark.parametrize(
    ("method", "code", "reason"),
    [
        ("initialized", "sys.exit(3)", "codex ended without an answer"),
        ("account/read", "print('secret')", "could not read codex's answer"),
        ("account/read", "print('[1]')", "could not read codex's answer"),
        ("account/read", "results.pop(method)", "codex reported an error"),
        (LAST, "results.pop(method)", "codex reported an error"),
        ("account/read", "results[method] = {}", "could not read codex's answer"),
        ("account/read", "results[method] = 1", "could not read codex's answer"),
        (
            "account/read",
            "results[method] = {'account': False}",
            "could not read codex's answer",
        ),
        (
            "account/read",
            "while True: print(json.dumps({'a': 'x' * 9000}))",
            "codex's answer is too long",
        ),
        (
            "account/read",
            "while True: print('x' * 9000, end='')",
            "codex's answer is too long",
        ),
    ],
)
def test_failures_have_a_reason_and_name_nobody(codex, method, code, reason):
    codex_sign_in(codex.home, "acct-a", on={method: code})

    with pytest.raises(ServerError) as error:
        _ask(codex)

    assert str(error.value) == reason
    assert CodexAdapter().identity(codex) == ""


def test_an_answer_without_its_newline_times_out(codex):
    code = 'print(\'{"id":2,"result":{"account":null}}\', end=\'\', flush=True)'
    codex_sign_in(codex.home, "acct-a", on={"account/read": f"{code};time.sleep(20)"})
    began = time.monotonic()

    with pytest.raises(ServerError, match="^timed out$"):
        _ask(codex, timeout=0.3)

    assert time.monotonic() - began < 1.5


def test_missing_program(home, codex):
    (home / "bin" / "codex").unlink()

    with pytest.raises(ServerError, match="not installed"):
        _ask(codex)
    assert CodexAdapter().identity(codex) == ""


def test_a_server_that_ignores_stdin_closing_is_killed(codex):
    codex_sign_in(codex.home, "acct-a", on={LAST: STAYS}, closed="time.sleep(20)")

    assert _ask(codex).account_id == "acct-a"
    _assert_ended(codex)


def test_children_are_killed_when_the_server_itself_ends(codex):
    codex_sign_in(codex.home, "acct-a", on={LAST: STAYS})

    assert _ask(codex).account_id == "acct-a"
    _assert_ended(codex)


def test_a_server_that_ends_by_itself_is_not_killed(codex):
    done = str(codex.home / "done")
    codex_sign_in(codex.home, "acct-a", closed=f"open({done!r}, 'w').close()")

    _ask(codex)

    assert os.path.exists(done)


@pytest.fixture
def interruptible():
    """SIGINT is ignored in what a shell runs in the background, tests included."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


def test_ctrl_c_ends_the_server(codex, interruptible):
    on = {"account/read": f"{STAYS}\ntime.sleep(20)"}
    codex_sign_in(codex.home, "acct-a", on=on)
    pids = codex.home / "pids"

    def interrupt():
        while not (pids.exists() and len(pids.read_text().split()) == 2):
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGINT)

    thread = threading.Thread(target=interrupt, daemon=True)
    thread.start()
    with pytest.raises(KeyboardInterrupt):
        _ask(codex, timeout=60)  # so that a slow machine is no failure

    thread.join()
    _assert_ended(codex)
