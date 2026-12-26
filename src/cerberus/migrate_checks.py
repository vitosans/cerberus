"""Whether Claude is running, which nothing may be moved under."""

import os
import subprocess
import sys
from pathlib import Path

from cerberus.adapters.claude import running
from cerberus.migrate_files import MigrationError
from cerberus.models import Account

_PROC = Path("/proc")
_NAME = "claude"
_PS_TIMEOUT = 10


def _named_claude(folder: Path) -> bool:
    """Whether the process was started, or calls itself, claude."""
    if (folder / "comm").read_bytes().strip() == _NAME.encode():
        return True
    program = (folder / "cmdline").read_bytes().split(b"\0")[0]
    return os.path.basename(program) == _NAME.encode()


def _from_proc() -> list[int]:
    found = []
    for folder in _PROC.iterdir():
        if not folder.name.isdecimal():
            continue
        try:
            if folder.stat().st_uid == os.getuid() and _named_claude(folder):
                found.append(int(folder.name))
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended meanwhile
    return found


def _from_ps() -> list[int]:
    listing = subprocess.run(
        ["ps", "-U", str(os.getuid()), "-o", "pid=", "-o", "comm="],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=_PS_TIMEOUT,
        check=True,
    ).stdout
    rows = [line.split(None, 1) for line in listing.splitlines() if line.strip()]
    return [
        int(row[0])
        for row in rows
        if len(row) == 2 and os.path.basename(row[1].strip()) == _NAME
    ]


def claude_processes() -> list[int]:
    """This user's processes named claude, whatever account they are on."""
    try:
        linux = sys.platform.startswith("linux")
        return sorted(_from_proc() if linux else _from_ps())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise MigrationError(f"cannot tell whether Claude is running: {error}") from (
            error
        )


def refuse_while_claude_runs(*accounts: Account) -> None:
    found = set(claude_processes())
    for account in accounts:
        try:
            found |= set(running(account))
        except OSError as error:
            raise MigrationError(
                f"cannot tell whether Claude is running on {account.name}: {error}"
            ) from error
    if found:
        listed = ", ".join(map(str, sorted(found)))
        raise MigrationError(
            f"Claude is running (process IDs: {listed}). Close every Claude "
            "session, including the background service, and try again."
        )
