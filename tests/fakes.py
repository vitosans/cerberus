"""Stand-ins for the real tools: an adapter and an executable."""

import json
import sys
from pathlib import Path

from cerberus.models import Tool


class FakeAdapter:
    """Enough of an adapter for launching. identities maps account name to login."""

    tool = Tool.CLAUDE
    binary = "claude"
    scrub = ("ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR")

    def __init__(self, identities=None):
        self.identities = {} if identities is None else identities

    def env(self, account):
        return {"CLAUDE_CONFIG_DIR": str(account.home)}

    def identity(self, account):
        return self.identities.get(account.name, account.identity)

    def resume_args(self, session_id):
        return ("--resume", session_id)


def fake_tool(home: Path, name: str, script: str = "") -> Path:
    """Write home/bin/name, which logs its arguments and environment as JSON.

    The log is home/name.json. script is Python run after logging. The caller
    puts home/bin on PATH.
    """
    executable = home / "bin" / name
    executable.parent.mkdir(exist_ok=True)
    log = str(home / f"{name}.json")
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "record = {'args': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd()}\n"
        f"with open({json.dumps(log)}, 'w') as file:\n"
        "    json.dump(record, file)\n"
        f"{script}\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return executable
