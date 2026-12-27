import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fakes import (
    CODEX_LIMITS,
    SLEEPS_WITH_A_CHILD,
    assert_stops,
    codex_server,
    codex_sign_in,
    codex_starts,
    fake_tool,
    read_pids,
    sleeping_claude,
)

from cerberus.adapters import ADAPTERS
from cerberus.adapters.query import Children, UsageError, run_tool, signal_group
from cerberus.models import Account, Label, Tool, Usage, Window
from cerberus.usage import (
    cached,
    gather,
    parse_agy,
    parse_claude,
    parse_codex,
    table,
)

CLAUDE = """Current session: 88% used · resets 3pm (America/Los_Angeles)
Current week (all models): 31% used · day 7 of 7 · resets Dec 26, 10pm (America/Los_Angeles)
Last 24h · 2775 requests
  91%  Start fresh"""
LIMITS = {
    "primary": None,
    "secondary": None,
    "credits": {"hasCredits": True, "unlimited": False, "balance": "406.27"},
}
AGY = {
    "command": {
        "data": {
            "groups": [
                {
                    "name": "Gemini",
                    "buckets": [
                        {
                            "name": "Weekly Limit",
                            "window": "weekly",
                            "remaining_fraction": 0.94,
                            "reset_time": "2099-12-30T10:00:00Z",
                        }
                    ],
                }
            ]
        }
    }
}


def _claude_says(result=CLAUDE, is_error=False):
    answer = json.dumps({"result": result, "is_error": is_error})
    return f"print({answer!r})"


@pytest.fixture
def path(home, monkeypatch, system):
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")


def _account(home, store, tool=Tool.CLAUDE, name=None, identity="id-1"):
    name = name or f"{tool.value}-work"
    folder = home / f".{name}"
    folder.mkdir(exist_ok=True)
    account = Account(name, tool, Label.WORK, folder)
    if tool is Tool.CLAUDE:
        _sign_in(account, identity)
    store.save_account(account)
    return account


def _sign_in(account, identity):
    state = {"oauthAccount": {"accountUuid": identity}}
    (account.home / ".claude.json").write_text(json.dumps(state))


def _width(line):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line)


def test_parse_claude():
    assert parse_claude(CLAUDE) == (
        Window("session", 12, "3pm (America/Los_Angeles)"),
        Window("week (all models)", 69, "Dec 26, 10pm (America/Los_Angeles)"),
    )


def test_parse_claude_model_lines_decimals_and_clamping():
    text = (
        "Current week (Fable): 26.5% used · resets Dec 26, 10pm\n"
        "Current week (all models): 130% used\n"
        "Current session: lots% used · resets 3pm"
    )

    assert parse_claude(text) == (
        Window("week (Fable)", 73.5, "Dec 26, 10pm"),
        Window("week (all models)", 0, None),
    )


def test_parse_codex_credits():
    usage = parse_codex(LIMITS)

    assert (usage.credits, usage.windows, usage.error) == (406.27, (), None)


@pytest.mark.parametrize(
    ("credits", "expected"),
    [
        ({"hasCredits": True, "unlimited": True, "balance": "0"}, float("inf")),
        ({"hasCredits": False, "unlimited": False, "balance": "0"}, None),
    ],
)
def test_parse_codex_unlimited_and_no_credits(credits, expected):
    window = {"usedPercent": 1, "windowDurationMins": 300}

    assert parse_codex({"primary": window, "credits": credits}).credits == expected


def test_parse_codex_windows():
    usage = parse_codex(
        {
            "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 0},
            "secondary": {"usedPercent": 1, "windowDurationMins": 10080},
        }
    )

    assert [(w.name, w.percent_left) for w in usage.windows] == [
        ("5h", 60),
        ("week", 99),
    ]
    assert usage.windows[0].resets is not None
    assert usage.windows[1].resets is None


@pytest.mark.parametrize(("minutes", "name"), [(120, "2h"), (4320, "3d")])
def test_parse_codex_window_names(minutes, name):
    window = {"usedPercent": 5, "windowDurationMins": minutes}

    assert parse_codex({"primary": window}).windows[0].name == name


@pytest.mark.parametrize("used", [None, "40", True, float("nan")])
def test_codex_without_a_usable_window_is_an_error(used):
    usage = parse_codex({"primary": {"usedPercent": used, "windowDurationMins": 300}})

    assert usage.windows == ()
    assert usage.error


def test_parse_codex_spending_limit():
    (window,) = parse_codex(CODEX_LIMITS).windows

    assert (window.name, window.percent_left) == ("spending", 23)
    assert window.resets_at == 4_100_000_000 and window.resets


def test_parse_codex_accepts_window_minutes():
    window = {"usedPercent": 5, "windowMinutes": 300}

    assert parse_codex({"primary": window}).windows[0].name == "5h"


@pytest.mark.parametrize("key", ["secondary", "individualLimit"])
def test_an_unreadable_codex_limit_is_never_left_out(key):
    window = {"usedPercent": 5, "windowDurationMins": 300}

    usage = parse_codex({"primary": window, key: {"remainingPercent": "1"}})

    assert (usage.windows, bool(usage.error)) == ((), True)


def test_parse_agy():
    (window,) = parse_agy(AGY)

    assert (window.name, window.percent_left) == ("Gemini weekly", 94.0)
    assert window.resets


@pytest.mark.parametrize("payload", [{}, {"command": []}, {"command": {"data": 1}}])
def test_parse_agy_not_understood_is_empty(payload):
    assert parse_agy(payload) == ()


def test_claude_query(home, store, path, monkeypatch):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invented")

    usage = gather([account], store, timeout=5)[account.name]

    call = json.loads((home / "claude.json").read_text())
    folder = home / ".local" / "state" / "cerberus" / "usage-cwd"
    assert usage.error is None
    assert usage.windows == parse_claude(CLAUDE)
    assert time.time() - usage.measured_at < 5
    assert call["args"] == [
        "-p",
        "/usage",
        "--output-format",
        "json",
        "--no-session-persistence",
    ]
    assert call["cwd"] == str(folder)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert "ANTHROPIC_API_KEY" not in call["env"]
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(account.home)


def test_agy_query(home, store, path):
    account = _account(home, store, Tool.AGY)
    fake_tool(home, "agy", f"print({json.dumps(AGY)!r})")

    usage = gather([account], store, timeout=5)[account.name]

    assert usage.windows == parse_agy(AGY)
    assert json.loads((home / "agy.json").read_text())["args"] == ["usage", "--json"]


def test_child_stdin_is_closed(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", "assert sys.stdin.read() == ''\n" + _claude_says())

    assert gather([account], store, timeout=5)[account.name].error is None


@pytest.mark.parametrize(
    ("script", "reason", "timeout"),
    [
        (
            "print('secret-token', file=sys.stderr)\nsys.exit(1)",
            "claude exited with status 1",
            5,
        ),
        ("print('not json')", "could not read claude's answer", 5),
        ("print('[1]')", "could not read claude's answer", 5),
        (_claude_says("You are not logged in"), "no limits in claude's answer", 5),
        (_claude_says(is_error=True), "claude reported an error", 5),
        ("import time\ntime.sleep(20)", "timed out", 0.5),
    ],
)
def test_failure_is_unknown_not_zero(home, store, path, script, reason, timeout):
    account = _account(home, store)
    fake_tool(home, "claude", script)

    usage = gather([account], store, timeout=timeout)[account.name]

    assert usage.error == reason
    assert (usage.windows, usage.credits) == ((), None)
    line = table([account], {account.name: usage}, time.time(), 200)
    assert f"unknown: {reason}" in line
    assert "%" not in line


def test_missing_program_is_unknown(home, store, monkeypatch):
    account = _account(home, store)
    monkeypatch.setenv("PATH", str(home / "bin"))

    assert "not installed" in gather([account], store)[account.name].error


def test_timeout_kills_the_whole_group(home, store, path):
    account = _account(home, store)
    pid_file = home / "grandchild"
    fake_tool(
        home,
        "claude",
        "import subprocess, time\n"
        "child = subprocess.Popen(['sleep', '20'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(20)",
    )

    query = threading.Thread(
        target=ADAPTERS[Tool.CLAUDE].usage, args=(account,), kwargs={"timeout": 1}
    )
    query.start()
    (pid,) = read_pids(pid_file)
    query.join()

    assert_stops(pid)


def test_one_slow_account_does_not_block_others(home, store, path, monkeypatch):
    claude = _account(home, store)
    agy = _account(home, store, Tool.AGY)
    fake_tool(home, "claude", _claude_says())
    # Ignores the timeout it is given, so only gather's own limit can help.
    monkeypatch.setattr(
        ADAPTERS[Tool.AGY], "usage", lambda account, timeout: time.sleep(2)
    )
    started = time.monotonic()

    usages = gather([agy, claude], store, timeout=0.5)

    assert time.monotonic() - started < 1.5
    assert usages[claude.name].error is None
    assert usages[agy.name].error == "timed out"


def test_gather_kills_children_at_its_deadline(home, store, path, monkeypatch):
    account = _account(home, store)
    pids = sleeping_claude(home)
    env = dict(os.environ)
    # Gives the child far longer than gather has.
    monkeypatch.setattr(
        ADAPTERS[Tool.CLAUDE],
        "usage",
        lambda account, timeout: run_tool(("claude",), env, 20),
    )

    usage = gather([account], store, timeout=0.6)[account.name]

    assert usage.error == "timed out"
    assert_stops(*read_pids(pids))


def test_nothing_is_spawned_once_the_kill_has_begun():
    children = Children()
    children.kill_all()
    spawned = []

    with pytest.raises(UsageError):
        children.start(lambda: spawned.append(1))

    assert spawned == []


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
def test_a_group_that_already_ended_is_no_error(monkeypatch, error):
    def killpg(group, signum):
        raise error

    with subprocess.Popen([sys.executable, "-c", ""]) as process:
        monkeypatch.setattr(os, "killpg", killpg)

        signal_group(process)


GATHER = """
import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
from cerberus.adapters import ADAPTERS
from cerberus.models import Tool
from cerberus.store import Store
from cerberus.usage import gather

def slow_read(account, timeout):
    Path.home().joinpath("pids").write_text(" ")
    time.sleep(20)

if sys.argv[1] == "slow-read":
    ADAPTERS[Tool.CLAUDE].usage = slow_read
store = Store(Path.home())
gather(store.accounts().values(), store)
"""


@pytest.mark.parametrize("mode", ["child", "slow-read"])
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_ends_gather_and_its_children(home, store, path, signum, mode):
    _account(home, store)
    pids = sleeping_claude(home)
    command = [sys.executable, "-c", GATHER, mode]
    with subprocess.Popen(command, stderr=subprocess.DEVNULL) as process:
        try:
            found = read_pids(pids)
            process.send_signal(signum)
            code = process.wait(timeout=2)
        finally:
            process.kill()

    assert code == -signum
    assert_stops(*found)


def test_gather_puts_signal_handlers_back(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = [signal.getsignal(signum) for signum in signals]

    gather([account], store, timeout=5)

    assert [signal.getsignal(signum) for signum in signals] == before


def test_gather_works_outside_the_main_thread(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    found = {}
    thread = threading.Thread(
        target=lambda: found.update(gather([account], store, timeout=5))
    )
    thread.start()
    thread.join()

    assert found[account.name].error is None


def test_gather_reports_each_account_as_it_finishes(home, store, path, monkeypatch):
    claude = _account(home, store)
    agy = _account(home, store, Tool.AGY)
    fake_tool(home, "claude", _claude_says())
    claude_reported = threading.Event()
    waited = []

    def after_claude(account, timeout):
        waited.append(claude_reported.wait(5))
        return Usage(error="no answer")

    monkeypatch.setattr(ADAPTERS[Tool.AGY], "usage", after_claude)
    reports = []

    def report(name, usage):
        reports.append((name, usage))
        if name == claude.name:
            claude_reported.set()

    usages = gather([agy, claude], store, timeout=8, report=report)

    assert waited == [True]
    assert reports == [(claude.name, usages[claude.name]), (agy.name, usages[agy.name])]


def test_gather_reports_a_result_it_need_not_ask_for(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    first = gather([account], store)
    reports = []

    gather([account], store, report=lambda *report: reports.append(report))

    assert reports == [(account.name, first[account.name])]


@pytest.mark.parametrize("stuck", [False, True])
def test_a_caller_can_cancel_gather(home, store, path, monkeypatch, stuck):
    account = _account(home, store)
    agy = _account(home, store, Tool.AGY)
    pids = sleeping_claude(home)
    release = threading.Event()
    if stuck:  # in a read that killing the children does not end
        monkeypatch.setattr(
            ADAPTERS[Tool.AGY], "usage", lambda account, timeout: release.wait(15)
        )
    children = Children()
    query = threading.Thread(
        target=gather,
        args=([account, agy], store),
        kwargs={"children": children},
        daemon=True,
    )
    query.start()
    found = read_pids(pids)

    children.kill_all()
    query.join(3)

    release.set()
    assert not query.is_alive()
    assert_stops(*found)


def test_an_adapter_that_breaks_is_unknown(home, store, monkeypatch):
    account = _account(home, store)

    def broken(account, timeout):
        raise RuntimeError("private detail")

    monkeypatch.setattr(ADAPTERS[Tool.CLAUDE], "usage", broken)

    assert gather([account], store)[account.name].error == "could not read usage"


@pytest.fixture
def codex(home, store, path):
    """An account on a fake codex that is signed in as acct-a."""
    fake_tool(home, "codex", codex_server(home))
    account = _account(home, store, Tool.CODEX)
    codex_sign_in(account.home, "acct-a")
    return account


def test_codex_usage_is_current_and_takes_one_server(home, store, codex):
    usage = gather([codex], store, timeout=5)[codex.name]

    assert [(w.name, w.percent_left) for w in usage.windows] == [("spending", 23)]
    assert (usage.credits, usage.error) == (342.29, None)
    assert 0 <= time.time() - usage.measured_at < 5
    assert codex_starts(home) == [str(codex.home)]


def test_codex_signed_out_is_an_error(home, store, codex):
    (codex.home / "fake-login.json").unlink()

    usage = gather([codex], store, timeout=5)[codex.name]

    assert usage == Usage(error="not signed in")


@pytest.mark.parametrize("identity", ["acct-a", "acct-b"])
def test_codex_falls_back_only_to_numbers_of_the_same_login(store, codex, identity):
    gather([codex], store, timeout=5)
    codex_sign_in(codex.home, identity, {"primary": "damaged"})

    usage = gather([codex], store, timeout=5)[codex.name]

    assert usage.error == "could not read Codex's limits"
    assert bool(usage.windows) is (identity == "acct-a")


def test_codex_without_a_known_login_keeps_no_numbers(home, store, codex):
    gather([codex], store, timeout=5)
    fake_tool(home, "codex", "sys.exit(1)")

    usage = gather([codex], store, timeout=5)[codex.name]

    assert usage == Usage(error="codex ended without an answer")


def test_codex_without_an_account_id_is_not_cached(store, codex):
    codex_sign_in(codex.home, None)

    assert gather([codex], store, timeout=5)[codex.name].credits == 342.29
    assert not (store.state_folder / "usage.json").exists()


def test_slow_codex_times_out_with_gather_and_is_killed(home, store, codex):
    pids = home / "pids"
    wait = f"open({str(pids)!r}, 'w').write(str(os.getpid())); time.sleep(20)"
    codex_sign_in(codex.home, "acct-a", on={"account/read": wait})

    usage = gather([codex], store, timeout=0.5)[codex.name]

    assert usage == Usage(error="timed out")
    assert_stops(*read_pids(pids))


def test_cached_never_asks_a_slow_tool(home, store, codex):
    gather([codex], store, timeout=5)

    assert cached(store) == {}
    assert len(codex_starts(home)) == 1


def test_fresh_result_is_cached_privately(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    first = gather([account], store, timeout=5)
    (home / "claude.json").unlink()

    second = gather([account], store, timeout=5)

    cache = store.state_folder / "usage.json"
    assert second == first == cached(store)
    assert not (home / "claude.json").exists()
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600


def test_failure_keeps_older_numbers_and_says_why(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    first = gather([account], store, timeout=5)[account.name]
    fake_tool(home, "claude", "sys.exit(1)")

    usage = gather([account], store, max_age=0, timeout=5)[account.name]

    assert usage == replace(first, error="claude exited with status 1")
    assert cached(store)[account.name] == first
    line = table([account], {account.name: usage}, first.measured_at + 7300, 200)
    assert "as of 2h ago" in line
    assert "unknown: claude exited with status 1" in line
    assert "88% used" in line


@pytest.mark.parametrize("identity", ["id-2", ""])
def test_another_login_gets_no_cached_numbers(home, store, path, identity):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says())
    gather([account], store, timeout=5)
    _sign_in(account, identity)
    fake_tool(home, "claude", "sys.exit(1)")

    assert cached(store) == {}
    assert gather([account], store, timeout=5)[account.name].windows == ()


def test_unreadable_identity_is_not_cached(home, store, path):
    account = _account(home, store, identity="")
    fake_tool(home, "claude", _claude_says())

    assert gather([account], store, timeout=5)[account.name].error is None
    assert cached(store) == {}


def test_login_changed_while_read_is_not_trusted(home, store, path):
    account = _account(home, store)
    state = str(account.home / ".claude.json")
    change = json.dumps({"oauthAccount": {"accountUuid": "id-2"}})
    fake_tool(
        home, "claude", f"open({state!r}, 'w').write({change!r})\n" + _claude_says()
    )

    usage = gather([account], store, timeout=5)[account.name]

    assert (usage.windows, bool(usage.error)) == ((), True)
    assert cached(store) == {}


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"version": 1, "entries": []}',
        (
            '{"version": 1, "entries": {"claude-work": {"tool": "claude",'
            ' "identity": "id-1", "usage": {"windows": [["a", 500, null]],'
            ' "credits": null, "measured_at": 1}}}}'
        ),
    ],
)
def test_corrupt_cache_is_ignored(home, store, path, content):
    account = _account(home, store)
    store.state_folder.mkdir(parents=True, exist_ok=True)
    (store.state_folder / "usage.json").write_text(content)
    fake_tool(home, "claude", _claude_says())

    assert cached(store) == {}
    assert gather([account], store, timeout=5)[account.name].error is None


def _row(home, name="claude-work"):
    return Account(name, Tool.CLAUDE, Label.WORK, home)


def test_table_fits_width(home):
    windows = parse_claude(CLAUDE) + (Window("週" * 30, 50, "x" * 80),)
    usages = {
        "claude-work": Usage(windows, measured_at=0),
        "other": Usage(error="a very long reason " * 9),
        "n" * 90: Usage(windows),
    }
    accounts = [_row(home, name) for name in usages]

    lines = table(accounts, usages, 10_000, 60).split("\n")

    assert len(lines) == 3
    assert all(_width(line) <= 60 for line in lines)
    assert "88% used" in lines[0]


def test_table_never_cuts_a_number_or_drops_its_age(home):
    usages = {"claude-work": Usage(parse_claude(CLAUDE), measured_at=0)}

    for width in range(10, 120):
        line = table([_row(home)], usages, 7200, width)
        assert line.count("%") == line.count("% used")
        if "%" in line:
            assert "as of 2h ago" in line
            assert "88% used" in line


def test_table_cleans_control_characters_and_addresses(home):
    usage = Usage(
        (Window("a\x1b[2J\n\u202e\u2028\u2029", 50, "me@example.com"),), measured_at=1
    )

    line = table([_row(home)], {"claude-work": usage}, 2, 200)

    assert "\x1b" not in line and "\n" not in line and "\u202e" not in line
    assert len(line.splitlines()) == 1
    assert "@" not in line


def test_table_credits_small_numbers_and_missing(home):
    usages = {
        "a": Usage(credits=float("inf")),
        "b": Usage(credits=406.27),
        "c": Usage((Window("5h", 0.4, None), Window("week", 99.6, None))),
    }
    accounts = [_row(home, name) for name in [*usages, "d"]]

    a, b, c, d = table(accounts, usages, 0, 100).split("\n")

    assert "unlimited credits" in a
    assert "406.27 credits" in b
    assert "<1% used" in c and "99% used" in c
    assert "unknown: not checked" in d
    assert "work" in d


ENTERPRISE = """You are currently using your subscription to power your Claude Code usage

What's contributing to your usage?
  91%  Start fresh"""


def _seed(store, account, *windows, age=0, identity="id-1", credits=None):
    usage = {"windows": list(windows), "credits": credits}
    usage["measured_at"] = time.time() - age
    entry = {"tool": account.tool.value, "identity": identity, "usage": usage}
    entry["home"] = str(account.home)
    data = {"version": 1, "entries": {account.name: entry}}
    store.state_folder.mkdir(parents=True, exist_ok=True)
    (store.state_folder / "usage.json").write_text(json.dumps(data))


def _future():
    return time.time() + 10**6


RESET = "limits have reset since the last reading"


@pytest.mark.parametrize("ending", ["sys.exit(1)", _claude_says()])
def test_no_numbers_of_the_login_before_the_change(home, store, path, ending):
    account = _account(home, store)
    _seed(store, account, ["old", 50, None, None], age=600)
    state = str(account.home / ".claude.json")
    change = json.dumps({"oauthAccount": {"accountUuid": "id-2"}})
    fake_tool(home, "claude", f"open({state!r}, 'w').write({change!r})\n{ending}")

    usage = gather([account], store, timeout=5)[account.name]

    assert (usage.windows, bool(usage.error)) == ((), True)


def test_codex_and_agy_say_when_a_window_resets():
    window = {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": 123}

    assert parse_codex({"primary": window}).windows[0].resets_at == 123
    assert (
        parse_agy(AGY)[0].resets_at
        == datetime(2099, 12, 30, 10, tzinfo=UTC).timestamp()
    )


def test_expired_windows_are_dropped_from_a_fresh_reading(store, codex):
    window = {"usedPercent": 40, "windowDurationMins": 300}
    window["resetsAt"] = time.time() - 1
    codex_sign_in(codex.home, "acct-a", {"primary": window})

    usage = gather([codex], store, timeout=5)[codex.name]

    assert (usage.windows, usage.error) == ((), RESET)
    assert not (store.state_folder / "usage.json").exists()


def test_expired_windows_are_dropped_from_the_cache(home, store, path):
    account = _account(home, store)
    past = ["gone", 3, None, time.time() - 1]
    _seed(store, account, past, ["kept", 50, None, _future()])

    assert [w.name for w in cached(store)[account.name].windows] == ["kept"]
    fake_tool(home, "claude", "sys.exit(1)")
    usage = gather([account], store, timeout=5)[account.name]
    assert [w.name for w in usage.windows] == ["kept"]
    assert usage.error == "claude exited with status 1"


def test_only_expired_windows_is_an_error_unless_there_are_credits(home, store):
    account = _account(home, store)
    past = ["gone", 3, None, time.time() - 1]
    _seed(store, account, past)
    assert cached(store)[account.name] == Usage(error=RESET)

    _seed(store, account, past, credits=4.5)
    usage = cached(store)[account.name]
    assert (usage.windows, usage.credits, usage.error) == ((), 4.5, None)


@pytest.mark.parametrize(
    ("tool", "resets_at", "age", "used"),
    [
        (Tool.CLAUDE, None, 3500, True),
        (Tool.CLAUDE, None, 3700, False),
        (Tool.AGY, _future(), 3500, True),
        (Tool.AGY, _future(), 3700, False),
    ],
)
def test_how_old_a_fallback_may_be(home, store, path, tool, resets_at, age, used):
    identity = "id-1" if tool is Tool.CLAUDE else None
    account = _account(home, store, tool)
    _seed(store, account, ["w", 50, None, resets_at], age=age, identity=identity)
    fake_tool(home, tool.value, "sys.exit(1)")

    usage = gather([account], store, timeout=5)[account.name]

    assert bool(usage.windows) is used
    assert usage.error == f"{tool.value} exited with status 1"


def test_enterprise_account_lists_no_limits(home, store, path):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says(ENTERPRISE))

    usage = gather([account], store, timeout=5)[account.name]

    assert (usage.windows, usage.error) == ((), None)
    assert cached(store)[account.name] == usage
    line = table([account], {account.name: usage}, time.time(), 80)
    assert "no limits reported" in line
    assert "%" not in line


@pytest.mark.parametrize(
    "text",
    [
        ENTERPRISE + "\n  Current plan 5% used",
        "You are currently using your subscription to power your Claude Code usage",
        "What's contributing to your usage?",
    ],
)
def test_other_text_without_limits_is_an_error(home, store, path, text):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says(text))

    usage = gather([account], store, timeout=5)[account.name]

    assert usage.error == "no limits in claude's answer"


def test_cache_of_another_home_is_not_used(home, store, path):
    account = _account(home, store)
    _seed(store, account, ["w", 50, None, None])
    moved = replace(account, home=home / ".elsewhere")
    moved.home.mkdir()
    _sign_in(moved, "id-1")
    store.save_account(moved)

    assert cached(store) == {}


@pytest.mark.parametrize(
    "window",
    [["w", 10**400, None, None], ["w", 50, None, 10**400]],
)
def test_a_huge_number_in_the_cache_is_corrupt(home, store, window):
    account = _account(home, store)
    _seed(store, account, window)

    assert cached(store) == {}


@pytest.mark.parametrize("field", ["credits", "measured_at"])
def test_a_huge_number_elsewhere_in_the_cache_is_corrupt(home, store, field):
    account = _account(home, store)
    _seed(store, account, ["w", 50, None, None])
    path = store.state_folder / "usage.json"
    data = json.loads(path.read_text())
    data["entries"][account.name]["usage"][field] = 10**400
    path.write_text(json.dumps(data))

    assert cached(store) == {}


def test_a_newer_cache_entry_is_not_replaced(home, store, path, monkeypatch):
    account = _account(home, store)

    def usage(account, timeout):
        _seed(store, account, ["newer", 50, None, None])  # another process
        return Usage((Window("older", 10, None),), measured_at=time.time() - 100)

    monkeypatch.setattr(ADAPTERS[Tool.CLAUDE], "usage", usage)

    gather([account], store, timeout=5)

    assert [w.name for w in cached(store)[account.name].windows] == ["newer"]


THREE = (
    Window("session", 40, "3pm (America/Los_Angeles)"),
    Window("week (all models)", 69, "Dec 26, 10pm (America/Los_Angeles)"),
    Window("week (Fable)", 0, "Dec 27, 9am (America/Los_Angeles)"),
)
FOUR = (
    Window("Gemini Models weekly", 80, "x", 4_100_000_000),
    Window("Gemini Models 5h", 55, "x", 4_100_000_000),
    Window("Claude and GPT models weekly", 90, "x", 4_100_000_000),
    Window("Claude and GPT models 5h", 0, "x", 4_100_000_000),
)


@pytest.mark.parametrize("width", [60, 80, 100, 160])
@pytest.mark.parametrize("error", [None, "claude exited with status 1"])
@pytest.mark.parametrize(
    ("windows", "tightest"),
    [(THREE, "100% used"), (FOUR, "5h 100% used")],
)
def test_table_keeps_the_tightest_limit(home, width, error, windows, tightest):
    usages = {"claude-work": Usage(windows, measured_at=0, error=error)}

    line = table([_row(home)], usages, 7200, width)

    assert _width(line) <= width
    assert tightest in line
    assert "Fable" in line or windows is FOUR
    assert error is None or "unknown" in line
    assert "as of 2h ago" in line
    assert line.index("100% used") == line.index("% used") - 3


def _line(home, windows, width):
    usages = {"claude-work": Usage(windows, measured_at=1)}
    return table([_row(home)], usages, 2, width)


def test_table_shows_the_reset_of_the_tightest_window_only(home):
    line = _line(home, THREE, 160)

    assert line.count("resets") == 1
    assert "week (Fable) 100% used, resets Dec 27, 9am · session 60% used" in line
    assert "America" not in line


def test_table_writes_a_reset_time_in_local_words(home):
    when = datetime(2099, 12, 26, 22, 0).astimezone().timestamp()

    line = _line(home, (Window("5h", 50, "anything", when),), 100)

    assert "5h 50% used, resets Dec 26 22:00" in line


def test_table_drops_the_reset_then_shortens_then_omits(home):
    assert "week (all models)" in _line(home, THREE, 100)
    assert "resets" not in _line(home, THREE, 90)
    shortened = _line(home, THREE, 80)
    assert "week 31% used" in shortened and "…" not in shortened
    omitted = _line(home, THREE, 60)
    assert "session 60% used" in omitted and "31%" not in omitted
    assert omitted.endswith("…")


def test_table_shortens_agy_names(home):
    line = _line(home, FOUR, 120)

    for name in ("Claude/GPT 5h 100%", "Gemini 5h 45%", "Gemini week 20%"):
        assert name in line


def test_table_shortens_a_long_account_name_before_losing_the_tightest(home):
    account = Account("claude-personal-two", Tool.CLAUDE, Label.PERSONAL, home)
    usage = Usage(THREE, measured_at=0, error="claude exited with status 1")

    line = table([account], {account.name: usage}, 7200, 62)

    assert _width(line) <= 62
    assert "Fable 100% used" in line and "as of 2h ago" in line
    assert "unknown" in line and "personal" in line


@pytest.mark.parametrize(
    "bad",
    [
        "Current week (all models): lots% used",
        "Current session: unavailable",
        "Current month: 5% used",
        "  Current session: 5% used",
        "Current week (Fable): nan% used",
    ],
)
@pytest.mark.parametrize("good", ["Current session: 12% used\n", ""])
@pytest.mark.parametrize("before", ["", ENTERPRISE + "\n"])
def test_an_unreadable_limit_line_spoils_the_answer(
    home, store, path, bad, good, before
):
    account = _account(home, store)
    fake_tool(home, "claude", _claude_says(before + good + bad))

    usage = gather([account], store, timeout=5)[account.name]

    assert (usage.windows, usage.error) == ((), "could not read claude's limits")
    assert cached(store) == {}


@pytest.mark.parametrize(
    "other", [("tool", "codex"), ("home", "/elsewhere"), ("identity", "id-9")]
)
def test_a_newer_entry_of_another_login_or_home_is_replaced(
    home, store, path, monkeypatch, other
):
    account = _account(home, store)

    def usage(account, timeout):
        _seed(store, account, ["newer", 50, None, None])
        cache = store.state_folder / "usage.json"
        data = json.loads(cache.read_text())
        data["entries"][account.name][other[0]] = other[1]
        cache.write_text(json.dumps(data))
        return Usage((Window("older", 10, None),), measured_at=time.time() - 100)

    monkeypatch.setattr(ADAPTERS[Tool.CLAUDE], "usage", usage)

    gather([account], store, timeout=5)

    assert [w.name for w in cached(store)[account.name].windows] == ["older"]


def _agy_windows(tightest):
    return (
        Window("Gemini Models weekly", 99.9, None),
        Window("Gemini Models 5h", 99.5, None),
        Window("Claude and GPT models weekly", 99.7, None),
        Window("Claude and GPT models 5h", tightest, "x", 4_100_000_000),
    )


def _claude_windows(tightest):
    return (
        Window("session", 99.5, "3pm (America/Los_Angeles)"),
        Window("week (all models)", 99.9, None),
        Window("week (Fable)", tightest, "Dec 27, 9am (America/Los_Angeles)"),
    )


@pytest.mark.parametrize("width", [60, 61, 64, 70, 80])
@pytest.mark.parametrize("label", list(Label))
@pytest.mark.parametrize("name", ["agy", "agy-work", "agy-personal-12", "a" * 20])
@pytest.mark.parametrize("error", [None, "claude exited with status 1"])
@pytest.mark.parametrize("age", [10, 7200, 400 * 86400])
@pytest.mark.parametrize(
    ("windows", "short"),
    [(_agy_windows, "Claude/GPT 5h"), (_claude_windows, "Fable")],
)
@pytest.mark.parametrize("left", [0, 99])
def test_table_never_loses_the_tightest_limit(
    home, width, label, name, error, age, windows, short, left
):
    account = Account(name, Tool.AGY, label, home)
    usage = Usage(windows(left), measured_at=1000, error=error)

    line = table([account], {name: usage}, 1000 + age, width)

    assert _width(line) <= width
    assert f" {100 - left}% used" in line
    # An extreme age may cost the window name its end.
    assert short in line or age > 7200
    shown = "unla" if label is Label.UNKNOWN else label.value[:4]
    assert name[:7] in line and shown in line
    if error or age > 300:
        assert "as of " in line
    assert error is None or "unknown" in line
    if line.count("% used") < len(usage.windows):
        assert line.endswith("…")


@pytest.mark.parametrize("width", range(1, 60))
def test_table_never_exceeds_a_narrow_width(home, width):
    usage = Usage(_agy_windows(0), measured_at=0, error="timed out")

    line = table([_row(home, "a" * 20)], {"a" * 20: usage}, 7200, width)

    assert _width(line) <= width


def _print_and_wait(home, amount):
    """A program that prints so much, and a child of it that stays."""
    script = SLEEPS_WITH_A_CHILD.format(
        part=str(home / "part"), pids=str(home / "pids")
    )
    script = script.replace("time.sleep(20)", f"print('x' * {amount}, flush=True)")
    fake_tool(home, "talker", f"{script}\ntime.sleep(20)")


def test_run_tool_stops_a_program_that_prints_too_much(home, path):
    _print_and_wait(home, 5_000_000)
    start = time.monotonic()

    with pytest.raises(UsageError, match="printed too much"):
        run_tool(("talker",), dict(os.environ), 10, most_output=1_000_000)

    assert time.monotonic() - start < 3
    assert_stops(*read_pids(home / "pids"))


def test_run_tool_reads_no_more_after_the_limit(home, path):
    """Not even from a child that left the group and goes on printing."""
    child = (
        "import sys, time\n"
        "end = time.time() + 5\n"
        "while time.time() < end:\n"
        "    sys.stdout.write('x' * 1_000_000)\n"
        "    time.sleep(0.01)\n"
    )
    script = (
        "import subprocess, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)\n"
        "time.sleep(20)"
    )
    fake_tool(home, "talker", script)

    tracemalloc.start()
    with pytest.raises(UsageError, match="printed too much"):
        run_tool(("talker",), dict(os.environ), 10, most_output=1_000_000)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    assert peak < 5_000_000


def test_run_tool_with_a_limit_still_times_out(home, path):
    _print_and_wait(home, 5)

    with pytest.raises(UsageError, match="timed out"):
        run_tool(("talker",), dict(os.environ), 0.5, most_output=1_000_000)

    assert_stops(*read_pids(home / "pids"))


@pytest.mark.parametrize("limit", [None, 300_000])
def test_run_tool_gives_all_that_is_within_the_limit(home, path, limit):
    fake_tool(home, "talker", "print('x' * 299_999)")

    output = run_tool(("talker",), dict(os.environ), 10, most_output=limit)

    assert output == b"x" * 299_999 + b"\n"


def test_run_tool_with_a_limit_reports_a_failure(home, path):
    fake_tool(home, "talker", "sys.exit(3)")

    with pytest.raises(UsageError, match="exited with status 3"):
        run_tool(("talker",), dict(os.environ), 10, most_output=10)
