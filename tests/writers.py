"""Stand-ins for the tools that can also be asked to write a brief."""

import json

from fakes import CODEX_LIMITS, codex_server, fake_tool

SECTIONS = (
    "Goal",
    "Done",
    "In flight",
    "Decisions and constraints",
    "Tried and rejected",
    "Open questions",
    "Next step",
)
STARTED = "\nprint('STARTED')\n"


def answer(**changed):
    """A good answer. Sections are named by their first word, in lower case."""
    return "\n".join(
        f"## {name}\n{changed.get(name.split()[0].lower(), f'About {name}.')}\n"
        for name in SECTIONS
    )


_CALLED = """
def called():
    call = dict(record, stdin=sys.stdin.read(), files=os.listdir())
    with open({calls!r}, 'a') as file:
        file.write(json.dumps(call) + chr(10))
    with open({answer!r}) as file:
        return file.read()
"""


def _called(home, name):
    calls, text = str(home / f"{name}.calls"), str(home / f"{name}.answer")
    return _CALLED.format(calls=calls, answer=text)


def set_answer(home, name, text):
    (home / f"{name}.answer").write_text(text)


def writing_claude(home, text=None, left=80, before="", after="", usage=None):
    """before and after are Python run around the answer to a request for a brief."""
    set_answer(home, "claude", answer() if text is None else text)
    limits = f"Current session: {100 - left}% used" if usage is None else usage
    told = json.dumps({"is_error": False, "result": limits})
    script = (
        f"{_called(home, 'claude')}\n"
        "if '/usage' in sys.argv:\n"
        f"    open({str(home / 'claude.asked')!r}, 'a').write('x')\n"
        f"    print({told!r})\n"
        "elif '--tools' in sys.argv:\n"
        "    text = called()\n"
        f"{_indented(before)}"
        "    print(json.dumps({'type': 'result', 'is_error': False, 'result': text}),"
        " flush=True)\n"
        f"{_indented(after)}"
        f"else:\n    {STARTED.strip()}\n"
    )
    fake_tool(home, "claude", script)


def writing_codex(home, text=None, before="", after=""):
    set_answer(home, "codex", answer() if text is None else text)
    script = (
        f"{codex_server(home)}    sys.exit()\n"
        f"{_called(home, 'codex')}\n"
        "if sys.argv[1:2] == ['exec']:\n"
        "    text = called()\n"
        f"{_indented(before)}"
        "    with open(sys.argv[sys.argv.index('-o') + 1], 'w') as file:\n"
        "        file.write(text)\n"
        "    print('some progress', flush=True)\n"
        f"{_indented(after)}"
        f"else:\n    {STARTED.strip()}\n"
    )
    fake_tool(home, "codex", script)


def _indented(script):
    return "".join(f"    {line}\n" for line in script.splitlines())


def calls(home, name):
    """The requests for a brief that the tool was given."""
    log = home / f"{name}.calls"
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def codex_limits(windows=(), balance=None):
    """Limits with so much left, as codex tells them."""
    names = ("primary", "secondary")
    given = {
        name: {"usedPercent": 100 - left, "windowDurationMins": 300}
        for name, left in zip(names, windows, strict=False)
    }
    credits = None
    if balance is not None:
        credits = {"hasCredits": True, "unlimited": False, "balance": balance}
    return {**CODEX_LIMITS, "individualLimit": None, "credits": credits, **given}
