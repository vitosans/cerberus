import json
import os
import stat
import time
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fakes import codex_meta, fake_tool, write_records

from cerberus.adapters import ADAPTERS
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
    "credits": {"has_credits": True, "unlimited": False, "balance": "406.27"},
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
                            "reset_time": "2026-12-30T10:00:00Z",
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
def path(home, monkeypatch):
    monkeypatch.setenv("PATH", f"{home / 'bin'}:/usr/bin:/bin")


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


def _limits_record(used, when, resets=1_800_000_000):
    window = {"used_percent": used, "window_minutes": 300, "resets_at": resets}
    limits = {"primary": window, "secondary": None, "credits": None}
    return {
        "timestamp": datetime.fromtimestamp(when, UTC).isoformat(),
        "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": limits},
    }


def _rollout(account, number, mtime, *records):
    folder = account.home / "sessions" / "2026" / "12" / "25"
    name = f"rollout-2026-12-25T10-00-{number:02d}-s{number}.jsonl"
    path = write_records(folder / name, *records)
    os.utime(path, (mtime, mtime))
    return path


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
        ({"has_credits": True, "unlimited": True, "balance": "0"}, float("inf")),
        ({"has_credits": False, "unlimited": False, "balance": "0"}, None),
    ],
)
def test_parse_codex_unlimited_and_no_credits(credits, expected):
    window = {"used_percent": 1, "window_minutes": 300}

    assert parse_codex({"primary": window, "credits": credits}).credits == expected


def test_parse_codex_windows():
    usage = parse_codex(
        {
            "primary": {"used_percent": 40, "window_minutes": 300, "resets_at": 0},
            "secondary": {"used_percent": 1, "window_minutes": 10080},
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
    window = {"used_percent": 5, "window_minutes": minutes}

    assert parse_codex({"primary": window}).windows[0].name == name


@pytest.mark.parametrize("used", [None, "40", True, float("nan")])
def test_codex_without_a_usable_window_is_an_error(used):
    usage = parse_codex({"primary": {"used_percent": used, "window_minutes": 300}})

    assert usage.windows == ()
    assert usage.error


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
    "script",
    [
        "print('secret-token', file=sys.stderr)\nsys.exit(1)",
        "print('not json')",
        "print('[1]')",
        _claude_says("You are not logged in"),
        _claude_says(is_error=True),
        "import time\ntime.sleep(20)",
    ],
)
def test_failure_is_unknown_not_zero(home, store, path, script):
    account = _account(home, store)
    fake_tool(home, "claude", script)

    usage = gather([account], store, timeout=0.5)[account.name]

    assert usage.error
    assert "secret-token" not in usage.error
    assert (usage.windows, usage.credits) == ((), None)
    line = table([account], {account.name: usage}, time.time(), 200)
    assert "unknown: " in line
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

    ADAPTERS[Tool.CLAUDE].usage(account, timeout=0.5)

    pid = int(pid_file.read_text())
    deadline = time.time() + 2
    while _is_running(pid) and time.time() < deadline:
        time.sleep(0.01)
    assert not _is_running(pid)


def _is_running(pid):
    try:
        with open(f"/proc/{pid}/stat") as file:
            return file.read().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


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


def test_children_are_stopped_before_gather_gives_up(home, store, monkeypatch):
    account = _account(home, store)
    given = []

    def usage(account, timeout):
        given.append(timeout)
        return Usage(error="timed out")

    monkeypatch.setattr(ADAPTERS[Tool.CLAUDE], "usage", usage)

    gather([account], store, timeout=10)

    assert 9 < given[0] <= 9.8


def test_an_adapter_that_breaks_is_unknown(home, store, monkeypatch):
    account = _account(home, store)

    def broken(account, timeout):
        raise RuntimeError("private detail")

    monkeypatch.setattr(ADAPTERS[Tool.CLAUDE], "usage", broken)

    assert gather([account], store)[account.name].error == "could not read usage"


def test_codex_reads_the_newest_session_of_the_login(home, store):
    account = _account(home, store, Tool.CODEX)
    now = time.time()
    # Created last, so it says who is signed in; it has no limits yet.
    _rollout(account, 9, now - 500, codex_meta(owner="acct-a"))
    _rollout(account, 1, now - 100, codex_meta(owner="acct-b"), _limits_record(1, now))
    _rollout(
        account,
        2,
        now - 200,
        codex_meta(owner="acct-a"),
        _limits_record(10, now - 7300),
        _limits_record(40, now - 7200),
    )
    _rollout(account, 3, now - 300, codex_meta(owner="acct-a"), _limits_record(5, now))

    usage = gather([account], store)[account.name]

    assert [w.percent_left for w in usage.windows] == [60]
    assert usage.measured_at == pytest.approx(now - 7200)


def test_codex_skips_a_session_holding_another_logins_content(home, store):
    account = _account(home, store, Tool.CODEX)
    now = time.time()
    _rollout(
        account,
        2,
        now,
        codex_meta(owner="acct-a"),
        codex_meta(owner="acct-b"),
        _limits_record(40, now),
    )

    usage = gather([account], store)[account.name]

    assert (usage.windows, usage.error) == ((), "no recent Codex session")


def test_codex_looks_at_twenty_files_at_most(home, store):
    account = _account(home, store, Tool.CODEX)
    now = time.time()
    _rollout(account, 0, now - 100, codex_meta(), _limits_record(40, now))
    for number in range(1, 21):
        _rollout(account, number, now, codex_meta())

    assert gather([account], store)[account.name].error == "no recent Codex session"


def test_codex_shows_age(home, store):
    account = _account(home, store, Tool.CODEX)
    now = time.time()
    _rollout(account, 1, now, codex_meta(), _limits_record(40, now - 7300))

    line = table([account], gather([account], store), now, 200)

    assert "as of 2h ago" in line
    assert "60% left" in line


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
    assert "12% left" in line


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
        (
            '{"version": 1, "entries": {"claude-work": {"tool": "claude",'
            ' "identity": "id-1", "usage": {"windows": [],'
            ' "credits": null, "measured_at": 1}}}}'
        ),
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
    assert "12% left" in lines[0]


def test_table_never_cuts_a_number_or_drops_its_age(home):
    usages = {"claude-work": Usage(parse_claude(CLAUDE), measured_at=0)}

    for width in range(10, 120):
        line = table([_row(home)], usages, 7200, width)
        assert line.count("%") == line.count("% left")
        if "%" in line:
            assert "as of 2h ago" in line
            assert "12% left" in line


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
    assert "<1% left" in c and "99% left" in c
    assert "unknown: not checked" in d
    assert "work" in d
